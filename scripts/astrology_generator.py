from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from typing import List, Literal, Optional

from google import genai
from pydantic import BaseModel, Field
from skyfield import almanac
from skyfield.api import Loader
from skyfield.framelib import ecliptic_frame

# Global zaman aşımı: herhangi bir ağ isteği 20 sn'de cevap vermezse bağlantı kopar.
socket.setdefaulttimeout(20)

TR_TZ = timezone(timedelta(hours=3))

# Mevcut hourly_summary.py ile uyumlu Gemini model yedekleme zinciri
MODEL_FALLBACK_CHAIN = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

TRANSIENT_MARKERS = ("503", "UNAVAILABLE")
TRANSIENT_RETRY_DELAYS = (10, 25)
QUOTA_MARKERS = ("429", "RESOURCE_EXHAUSTED")
RETRYABLE_MARKERS = QUOTA_MARKERS + ("503", "UNAVAILABLE", "404", "NOT_FOUND")

ZODIAC_SIGNS = [
    ("koc", "Koç"),
    ("boga", "Boğa"),
    ("ikizler", "İkizler"),
    ("yengec", "Yengeç"),
    ("aslan", "Aslan"),
    ("basak", "Başak"),
    ("terazi", "Terazi"),
    ("akrep", "Akrep"),
    ("yay", "Yay"),
    ("oglak", "Oğlak"),
    ("kova", "Kova"),
    ("balik", "Balık"),
]

VALID_SIGN_IDS = [s[0] for s in ZODIAC_SIGNS]
SIGN_ID_TO_NAME = dict(ZODIAC_SIGNS)

SignId = Literal[
    "koc", "boga", "ikizler", "yengec", "aslan", "basak",
    "terazi", "akrep", "yay", "oglak", "kova", "balik",
]

# DE421 efemeris anahtarları (dış gezegenler barycenter olarak okunur)
PLANETS = [
    ("sun", "Güneş", "sun", False),
    ("moon", "Ay", "moon", False),
    ("mercury", "Merkür", "mercury", True),
    ("venus", "Venüs", "venus", True),
    ("mars", "Mars", "mars", True),
    ("jupiter", "Jüpiter", "jupiter barycenter", True),
    ("saturn", "Satürn", "saturn barycenter", True),
    ("uranus", "Uranüs", "uranus barycenter", True),
    ("neptune", "Neptün", "neptune barycenter", True),
    ("pluto", "Plüton", "pluto barycenter", True),
]

ASPECT_DEFS = [
    (0, "Kavuşum", 2.0),
    (90, "Kare", 1.8),
    (120, "Üçgen", 1.8),
    (180, "Karşıt", 2.0),
]

TR_MONTHS = [
    "", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
]


class QuotaExhaustedError(Exception):
    """Zincirdeki tüm modeller kota nedeniyle başarısız oldu."""


class SchemaIncompleteError(ValueError):
    """Model eksik veya geçersiz şema döndürdü; sıradaki modelle tekrar denenebilir."""


# ============================================================================
# Pydantic Şemaları (Gemini Structured Output uyumlu — serbest dict yerine List)
# ============================================================================
class NotableEventItem(BaseModel):
    date_label: str = Field(description="Tarih veya gün etiketi. Örn: '28 Aralık' veya 'Hafta boyunca'")
    title: str = Field(description="Kısa başlık (en fazla 6 kelime). Örn: 'Yengeç Burcunda Dolunay'")
    impact: str = Field(description="1-2 cümlelik somut, sade etki açıklaması.")


class SignScores(BaseModel):
    love: int = Field(ge=1, le=5, description="Aşk ve ilişkiler skoru (1-5)")
    career: int = Field(ge=1, le=5, description="İş ve kariyer skoru (1-5)")
    energy: int = Field(ge=1, le=5, description="Genel enerji skoru (1-5)")


class WeeklySignForecast(BaseModel):
    sign_id: SignId = Field(description="Burç anahtarı: koc, boga, ikizler, yengec, aslan, basak, terazi, akrep, yay, oglak, kova, balik")
    one_liner: str = Field(description="Paylaşılabilir tek cümlelik haftanın özeti (en fazla 14 kelime).")
    focus_area: str = Field(description="Haftanın ana teması (2-4 kelime). Örn: 'Kariyer ve İletişim'")
    general: str = Field(description="2-3 cümlelik haftalık öngörü (hem Güneş hem Yükselen burç olarak okunabilir).")
    do: List[str] = Field(description="Bu hafta yapılması iyi olacak 2-3 kısa madde (her biri en fazla 8 kelime).")
    dont: List[str] = Field(description="Bu hafta kaçınılması iyi olacak 2-3 kısa madde (her biri en fazla 8 kelime).")
    scores: SignScores


class WeeklyAstrologyResponse(BaseModel):
    week_headline: str = Field(description="Haftanın gökyüzü başlığı (en fazla 8 kelime).")
    sky_overview: str = Field(description="Herkesi ilgilendiren haftanın genel gökyüzü özeti (2-3 cümle).")
    notable_events: List[NotableEventItem] = Field(description="Yalnızca bu haftanın gerçekten dikkat çeken 2-5 gökyüzü olayı.")
    signs: List[WeeklySignForecast] = Field(description="12 burcun tamamı eksiksiz listelenmelidir.")


class YearlyTransitItem(BaseModel):
    period: str = Field(description="Dönem bilgisi. Örn: 'Şubat 2027' veya 'Temmuz - Ağustos 2027'")
    title: str = Field(description="Kısa olay başlığı (en fazla 7 kelime).")
    summary: str = Field(description="2 cümlelik genel etki açıklaması.")


class YearlySignForecast(BaseModel):
    sign_id: SignId = Field(description="Burç anahtarı: koc..balik")
    year_theme: str = Field(description="Yılın ana teması (3-5 kelime).")
    summary: str = Field(description="3-4 cümlelik yılın genel çerçevesi (Güneş ve Yükselen burca uygun).")
    love: str = Field(description="1-2 cümlelik aşk ve ilişkiler öngörüsü.")
    career_money: str = Field(description="1-2 cümlelik iş, üretim ve maddi denge öngörüsü.")
    key_periods: List[str] = Field(description="Yılın öne çıkan 2-3 dönemi. Örn: 'Nisan - Mayıs: Yeni başlangıçlar'")
    advice: str = Field(description="Yıl için akılda kalıcı tek cümlelik kapanış notu.")


class YearlyAstrologyResponse(BaseModel):
    year_headline: str = Field(description="Yılın gökyüzü manşeti (en fazla 9 kelime).")
    year_overview: str = Field(description="Yılın ana gökyüzü temasını anlatan 3-4 cümle.")
    major_transits: List[YearlyTransitItem] = Field(description="Yılın en dikkat çeken 4-6 büyük gökyüzü olayı.")
    signs: List[YearlySignForecast] = Field(description="12 burcun tamamı eksiksiz listelenmelidir.")


# ============================================================================
# Yardımcılar
# ============================================================================
def get_repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_output_dir() -> str:
    return os.path.join(get_repo_root(), "cdn_data", "astrology")


def get_skyfield_cache_dir() -> str:
    cache_dir = os.path.join(get_repo_root(), ".cache", "skyfield")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def atomic_write_json(path: str, payload: dict) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def format_tr_date(d: date) -> str:
    return f"{d.day} {TR_MONTHS[d.month]}"


def format_tr_date_full(d: date) -> str:
    return f"{d.day} {TR_MONTHS[d.month]} {d.year}"


def deg_to_sign(deg: float) -> tuple[str, str, float]:
    norm = deg % 360.0
    idx = int(norm // 30) % 12
    sign_id, sign_name = ZODIAC_SIGNS[idx]
    return sign_id, sign_name, round(norm % 30.0, 1)


def angle_diff_signed(lon_later: float, lon_earlier: float) -> float:
    return ((lon_later - lon_earlier + 180.0) % 360.0) - 180.0


def angular_separation(lon1: float, lon2: float) -> float:
    diff = abs(lon1 - lon2) % 360.0
    return 360.0 - diff if diff > 180.0 else diff


def resolve_target_week(week_start_arg: Optional[str], now_tr: datetime) -> tuple[date, date]:
    """
    Pazar öğleden sonra çalıştığında bir sonraki Pazartesi-Pazar haftasını hedefler;
    hafta içi manuel çalıştırmada içinde bulunulan haftayı (Pazartesi-Pazar) alır.
    """
    if week_start_arg:
        start = date.fromisoformat(week_start_arg)
        return start, start + timedelta(days=6)

    today = now_tr.date()
    weekday = today.weekday()  # 0=Pzt ... 6=Paz
    if weekday == 6 and now_tr.hour >= 12:
        monday = today + timedelta(days=1)
    else:
        monday = today - timedelta(days=weekday)
    return monday, monday + timedelta(days=6)


# ============================================================================
# Astronomi Motoru (Skyfield + NASA JPL DE421, MIT Lisans)
# ============================================================================
class SkyEngine:
    def __init__(self) -> None:
        cache_dir = get_skyfield_cache_dir()
        loader = Loader(cache_dir)
        # builtin=True: harici USNO/IERS ağ isteğini önler, CI ortamında kesinti riskini sıfırlar
        self.ts = loader.timescale(builtin=True)
        self.eph = loader("de421.bsp")
        self.earth = self.eph["earth"]

    def _time_from_tr(self, dt_tr: datetime):
        dt_utc = dt_tr.astimezone(timezone.utc)
        return self.ts.utc(
            dt_utc.year, dt_utc.month, dt_utc.day,
            dt_utc.hour, dt_utc.minute, dt_utc.second,
        )

    def planet_position(self, eph_key: str, t) -> tuple[float, float]:
        astrometric = self.earth.at(t).observe(self.eph[eph_key]).apparent()
        lat, lon, _ = astrometric.frame_latlon(ecliptic_frame)
        return lon.degrees % 360.0, lat.degrees

    def is_retrograde(self, eph_key: str, dt_tr: datetime) -> bool:
        t1 = self._time_from_tr(dt_tr - timedelta(hours=12))
        t2 = self._time_from_tr(dt_tr + timedelta(hours=12))
        lon1, _ = self.planet_position(eph_key, t1)
        lon2, _ = self.planet_position(eph_key, t2)
        return angle_diff_signed(lon2, lon1) < 0.0

    def snapshot(self, dt_tr: datetime) -> dict:
        t = self._time_from_tr(dt_tr)
        result = {}
        for key, tr_name, eph_key, can_retro in PLANETS:
            lon, lat = self.planet_position(eph_key, t)
            sign_id, sign_name, sign_deg = deg_to_sign(lon)
            retro = self.is_retrograde(eph_key, dt_tr) if can_retro else False
            result[key] = {
                "name": tr_name,
                "lon": round(lon, 2),
                "lat": round(lat, 2),
                "sign_id": sign_id,
                "sign": sign_name,
                "degree": sign_deg,
                "retrograde": retro,
            }
        return result

    def find_lunations(self, start_date: date, end_date: date) -> list[dict]:
        """Verilen aralıktaki Yeniay (0) ve Dolunay (2) anlarını + olası tutulmaları bulur."""
        t0 = self._time_from_tr(datetime(start_date.year, start_date.month, start_date.day, 0, 0, tzinfo=TR_TZ))
        t1 = self._time_from_tr(datetime(end_date.year, end_date.month, end_date.day, 23, 59, tzinfo=TR_TZ))
        times, phases = almanac.find_discrete(t0, t1, almanac.moon_phases(self.eph))

        events = []
        for t, phase in zip(times, phases):
            if phase not in (0, 2):
                continue
            dt_tr = t.utc_datetime().astimezone(TR_TZ)
            moon_lon, moon_lat = self.planet_position("moon", t)
            sign_id, sign_name, sign_deg = deg_to_sign(moon_lon)

            # Tutulma kontrolü: Yeniay/Dolunay anında Ay'ın ekliptik enlemi düğüme çok yakınsa tutulma olur
            is_eclipse = False
            eclipse_label = None
            if phase == 0 and abs(moon_lat) < 1.55:
                is_eclipse = True
                eclipse_label = "Güneş Tutulması"
            elif phase == 2 and abs(moon_lat) < 1.05:
                is_eclipse = True
                eclipse_label = "Ay Tutulması"

            events.append({
                "date": dt_tr.date().isoformat(),
                "date_tr": format_tr_date(dt_tr.date()),
                "time_tr": dt_tr.strftime("%H:%M"),
                "phase": "Yeniay" if phase == 0 else "Dolunay",
                "sign": sign_name,
                "sign_id": sign_id,
                "degree": sign_deg,
                "is_eclipse": is_eclipse,
                "eclipse_type": eclipse_label,
            })
        return events

    def scan_weekly(self, week_start: date, week_end: date) -> dict:
        mid_week = datetime(week_start.year, week_start.month, week_start.day, 12, 0, tzinfo=TR_TZ) + timedelta(days=3)
        start_snap = self.snapshot(datetime(week_start.year, week_start.month, week_start.day, 12, 0, tzinfo=TR_TZ))
        mid_snap = self.snapshot(mid_week)

        daily_snaps = []
        for offset in range(-1, 8):
            d = week_start + timedelta(days=offset)
            dt = datetime(d.year, d.month, d.day, 12, 0, tzinfo=TR_TZ)
            daily_snaps.append((d, self.snapshot(dt)))

        ingresses = []
        retro_changes = []
        for i in range(1, len(daily_snaps)):
            _, prev_s = daily_snaps[i - 1]
            curr_d, curr_s = daily_snaps[i]
            if not (week_start <= curr_d <= week_end):
                continue
            for key, tr_name, _, can_retro in PLANETS:
                if key == "moon":
                    continue  # Ay her 2.5 günde bir değişir, haftalık öngörüde kalabalık yapmasın
                if prev_s[key]["sign"] != curr_s[key]["sign"]:
                    ingresses.append({
                        "date": curr_d.isoformat(),
                        "date_tr": format_tr_date(curr_d),
                        "planet": tr_name,
                        "from_sign": prev_s[key]["sign"],
                        "to_sign": curr_s[key]["sign"],
                    })
                if can_retro and prev_s[key]["retrograde"] != curr_s[key]["retrograde"]:
                    retro_changes.append({
                        "date": curr_d.isoformat(),
                        "date_tr": format_tr_date(curr_d),
                        "planet": tr_name,
                        "event": "Retro Başlangıcı" if curr_s[key]["retrograde"] else "Retro Bitişi (Düz Hareket)",
                        "sign": curr_s[key]["sign"],
                    })

        # Hafta boyunca aktif retrolar
        active_retrogrades = [
            {"planet": info["name"], "sign": info["sign"]}
            for info in mid_snap.values()
            if info["retrograde"]
        ]

        # Önemli gezegen açıları (Ay hariç; haftanın en kesin günü seçilir)
        aspect_keys = [p[0] for p in PLANETS if p[0] != "moon"]
        best_aspects = {}
        for d, snap in daily_snaps:
            if not (week_start <= d <= week_end):
                continue
            for idx_a in range(len(aspect_keys)):
                for idx_b in range(idx_a + 1, len(aspect_keys)):
                    ka, kb = aspect_keys[idx_a], aspect_keys[idx_b]
                    sep = angular_separation(snap[ka]["lon"], snap[kb]["lon"])
                    for exact_deg, aspect_name, max_orb in ASPECT_DEFS:
                        orb = abs(sep - exact_deg)
                        if orb <= max_orb:
                            pair_key = (ka, kb, aspect_name)
                            if pair_key not in best_aspects or orb < best_aspects[pair_key]["orb"]:
                                best_aspects[pair_key] = {
                                    "date": d.isoformat(),
                                    "date_tr": format_tr_date(d),
                                    "planet1": snap[ka]["name"],
                                    "planet2": snap[kb]["name"],
                                    "aspect": aspect_name,
                                    "orb": round(orb, 2),
                                }

        notable_aspects = sorted(best_aspects.values(), key=lambda x: (x["date"], x["orb"]))[:8]
        lunations = self.find_lunations(week_start, week_end)

        return {
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "week_label": f"{format_tr_date(week_start)} - {format_tr_date_full(week_end)}",
            "positions_start": {
                k: f"{v['sign']} {v['degree']}°{' (Retro)' if v['retrograde'] else ''}"
                for k, v in start_snap.items()
                if k != "moon"
            },
            "active_retrogrades": active_retrogrades,
            "lunations": lunations,
            "ingresses": ingresses,
            "retro_changes": retro_changes,
            "notable_aspects": notable_aspects,
        }

    def scan_yearly(self, year: int) -> dict:
        start_d = date(year, 1, 1)
        end_d = date(year, 12, 31)
        total_days = (end_d - start_d).days + 1

        # Yıllık öngörüde sadece büyük gezegen geçişleri (Jüpiter, Satürn, Uranüs, Neptün, Plüton)
        # ve Merkür/Venüs/Mars/Jüpiter/Satürn retroları + tüm tutulmalar çıkarılır.
        slow_keys = {"jupiter", "saturn", "uranus", "neptune", "pluto"}
        retro_track_keys = {"mercury", "venus", "mars", "jupiter", "saturn"}

        prev_snap = self.snapshot(datetime(year - 1, 12, 31, 12, 0, tzinfo=TR_TZ))
        major_ingresses = []
        retro_windows = {k: [] for k in retro_track_keys}
        open_retro = {}

        for k in retro_track_keys:
            if prev_snap[k]["retrograde"]:
                open_retro[k] = {
                    "planet": prev_snap[k]["name"],
                    "start": f"{year - 1} sonundan devir",
                    "start_sign": prev_snap[k]["sign"],
                }

        for day_idx in range(total_days):
            d = start_d + timedelta(days=day_idx)
            snap = self.snapshot(datetime(d.year, d.month, d.day, 12, 0, tzinfo=TR_TZ))

            for k in slow_keys:
                if prev_snap[k]["sign"] != snap[k]["sign"]:
                    major_ingresses.append({
                        "date": d.isoformat(),
                        "date_tr": format_tr_date_full(d),
                        "planet": snap[k]["name"],
                        "from_sign": prev_snap[k]["sign"],
                        "to_sign": snap[k]["sign"],
                    })

            for k in retro_track_keys:
                was_r = prev_snap[k]["retrograde"]
                is_r = snap[k]["retrograde"]
                if not was_r and is_r:
                    open_retro[k] = {
                        "planet": snap[k]["name"],
                        "start": format_tr_date(d),
                        "start_sign": snap[k]["sign"],
                    }
                elif was_r and not is_r and k in open_retro:
                    win = open_retro.pop(k)
                    win["end"] = format_tr_date(d)
                    win["end_sign"] = snap[k]["sign"]
                    retro_windows[k].append(win)

            prev_snap = snap

        for k, win in open_retro.items():
            win["end"] = f"{year + 1} başına devir"
            win["end_sign"] = prev_snap[k]["sign"]
            retro_windows[k].append(win)

        lunations = self.find_lunations(start_d, end_d)
        eclipses = [e for e in lunations if e["is_eclipse"]]

        year_start_snap = self.snapshot(datetime(year, 1, 1, 12, 0, tzinfo=TR_TZ))

        return {
            "year": year,
            "slow_planets_jan1": {
                k: f"{year_start_snap[k]['sign']} {year_start_snap[k]['degree']}°"
                for k in ("jupiter", "saturn", "uranus", "neptune", "pluto")
            },
            "major_ingresses": major_ingresses,
            "eclipses": eclipses,
            "retrogrades": {
                k: v for k, v in retro_windows.items() if v
            },
        }


# ============================================================================
# Gemini Çağrısı (hourly_summary.py ile aynı dayanıklı yedekleme deseni)
# ============================================================================
def call_gemini_structured(prompt: str, schema_cls):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY ortam değişkeni tanımlı değil.")

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    last_error = None
    failures = 0
    quota_failures = 0

    for model_name in MODEL_FALLBACK_CHAIN:
        transient_attempt = 0
        while True:
            try:
                print(f"🤖 '{model_name}' ile içerik üretiliyor...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=genai.types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=0.65,
                    ),
                )

                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, schema_cls):
                    data = parsed.model_dump()
                elif response.text:
                    data = schema_cls.model_validate_json(response.text).model_dump()
                else:
                    raise SchemaIncompleteError(f"{model_name} boş yanıt döndürdü.")

                # 12 burcun tamamı tekil ve eksiksiz gelmiş mi kontrol et
                signs_list = data.get("signs") or []
                returned_ids = {item["sign_id"] for item in signs_list}
                if len(signs_list) != 12 or set(VALID_SIGN_IDS) != returned_ids:
                    raise SchemaIncompleteError(
                        f"{model_name} 12 burcu eksiksiz döndürmedi ({len(signs_list)} kayıt, {len(returned_ids)} benzersiz)."
                    )

                data["_model"] = model_name
                return data

            except SchemaIncompleteError as e:
                last_error = e
                failures += 1
                print(f"⚠️ {e} Sıradaki modele geçiliyor...")
                break

            except Exception as e:
                last_error = e
                error_str = str(e)

                if any(c in error_str for c in TRANSIENT_MARKERS) and transient_attempt < len(TRANSIENT_RETRY_DELAYS):
                    delay = TRANSIENT_RETRY_DELAYS[transient_attempt]
                    transient_attempt += 1
                    print(f"⏳ {model_name} geçici hata verdi, {delay} sn sonra tekrar denenecek...")
                    time.sleep(delay)
                    continue

                if any(c in error_str for c in RETRYABLE_MARKERS):
                    failures += 1
                    if any(c in error_str for c in QUOTA_MARKERS):
                        quota_failures += 1
                    print(f"⚠️ {model_name} başarısız ({error_str[:120]}). Sıradaki modele geçiliyor...")
                    break
                raise

    if failures and quota_failures == failures == len(MODEL_FALLBACK_CHAIN):
        raise QuotaExhaustedError("Tüm modellerin günlük kotası dolu.")
    raise last_error


def build_weekly_prompt(sky_data: dict) -> str:
    sky_json = json.dumps(sky_data, ensure_ascii=False, indent=2)
    return f"""Sen Gezo uygulamasının modern, akıcı ve güvenilir astroloji editörüsün.

Aşağıda NASA JPL (Skyfield) verileriyle hesaplanmış GERÇEK haftalık gökyüzü tablosu bulunuyor:
{sky_json}

GÖREVİN:
Bu gerçek gökyüzü verisine dayanarak {sky_data['week_label']} haftası için Türkçe haftalık astroloji öngörüsü hazırla.

KESİN KURALLAR:
1. SADECE yukarıdaki JSON'da yer alan gökyüzü olaylarına, tarihlerine, retrolara ve burç konumlarına dayan. Veride olmayan bir tutulma, retro veya tarih ASLA UYDURMA.
2. Dil ve ton: Günlük hayata dokunan, klişeden uzak, sade, akıcı ve modern Türkçe kullan.
3. Sorumluluk sınırı: Eğlence ve genel eğilim tonunda kal. Kesin tıbbi tanı/tedavi, yatırım/finansal emir veya hukuki karar telkini ("imza atma, hisse alma, ayrıl" gibi kesin emirler) YAZMA; bunun yerine "acele kararları gözden geçirmek iyi olabilir" gibi dengeli ifadeler kullan.
4. `notable_events` alanında yalnızca gerçekten dikkat çeken olayları (Dolunay/Yeniay, retro başlangıç/bitiş, önemli gezegen geçişi veya keskin açı) öne çıkar.
5. `signs` dizisinde şu 12 burcun TAMAMI eksiksiz ve birer kez yer almalıdır:
   koc, boga, ikizler, yengec, aslan, basak, terazi, akrep, yay, oglak, kova, balik.
6. Her burç metni hem Güneş hem Yükselen burç olarak okunabilecek doğal bir üslupta yazılmalı; her burcun yorumu birbirinden özgün olmalı, kopyala-yapıştır kalıplar tekrar edilmemeli.
"""


def build_yearly_prompt(sky_data: dict) -> str:
    sky_json = json.dumps(sky_data, ensure_ascii=False, indent=2)
    year = sky_data["year"]
    return f"""Sen Gezo uygulamasının modern, derinlikli ve güvenilir astroloji editörüsün.

Aşağıda NASA JPL (Skyfield) verileriyle hesaplanmış {year} yılının GERÇEK büyük gökyüzü hareketleri (yavaş gezegen geçişleri, tutulmalar ve retro dönemleri) bulunuyor:
{sky_json}

GÖREVİN:
Bu gerçek gökyüzü takvimine dayanarak "{year}'de Burçları Neler Bekliyor?" yıllık rehberini Türkçe olarak hazırla.

KESİN KURALLAR:
1. SADECE yukarıdaki JSON'da yer alan tutulma tarihleri, gezegen geçişleri ve retro dönemlerine dayan. Veride olmayan hiçbir astronomik tarih veya geçişi UYDURMA.
2. Dil ve ton: Merak uyandıran ama abartısız, somut, modern ve akıcı Türkçe kullan.
3. Sorumluluk sınırı: Eğlence ve genel eğilim tonunda kal. Tıbbi, hukuki veya kesin finansal yönlendirme yapma.
4. `major_transits` listesinde {year} yılının en büyük 4-6 gökyüzü dönüm noktasını herkesin anlayacağı sade dille özetle.
5. `signs` dizisinde şu 12 burcun TAMAMI eksiksiz ve birer kez yer almalıdır:
   koc, boga, ikizler, yengec, aslan, basak, terazi, akrep, yay, oglak, kova, balik.
6. Her burcun `key_periods` maddelerinde yukarıdaki takvimle tutarlı dönemlere (ay/mevsim) referans ver; metin hem Güneş hem Yükselen burç okuyucusuna hitap etsin.
"""


def signs_list_to_map(signs_list: list[dict]) -> dict:
    out = {}
    for item in signs_list:
        sid = item["sign_id"]
        entry = {k: v for k, v in item.items() if k != "sign_id"}
        entry["name"] = SIGN_ID_TO_NAME[sid]
        out[sid] = entry
    return {sid: out[sid] for sid in VALID_SIGN_IDS}


# ============================================================================
# Üretim Akışları
# ============================================================================
def generate_weekly(engine: SkyEngine, week_start_arg: Optional[str]) -> str:
    now_tr = datetime.now(TR_TZ)
    week_start, week_end = resolve_target_week(week_start_arg, now_tr)
    print(f"🔭 Haftalık gökyüzü hesaplanıyor: {week_start} -> {week_end}")

    sky_data = engine.scan_weekly(week_start, week_end)
    prompt = build_weekly_prompt(sky_data)
    ai_data = call_gemini_structured(prompt, WeeklyAstrologyResponse)

    payload = {
        "schema_version": 1,
        "type": "weekly",
        "generated_at": now_tr.isoformat(timespec="seconds"),
        "week_start": sky_data["week_start"],
        "week_end": sky_data["week_end"],
        "week_label": sky_data["week_label"],
        "headline": ai_data["week_headline"],
        "overview": ai_data["sky_overview"],
        "active_retrogrades": sky_data["active_retrogrades"],
        "lunations": sky_data["lunations"],
        "notable_events": ai_data["notable_events"],
        "signs": signs_list_to_map(ai_data["signs"]),
        "disclaimer": "Astroloji içerikleri eğlence ve genel farkındalık amaçlıdır; tıbbi, hukuki veya finansal tavsiye niteliği taşımaz.",
    }

    out_path = os.path.join(get_output_dir(), "weekly.json")
    atomic_write_json(out_path, payload)
    print(f"✅ Haftalık öngörü kaydedildi: {out_path} (model: {ai_data.get('_model')})")
    return out_path


def generate_yearly(engine: SkyEngine, year: int) -> str:
    now_tr = datetime.now(TR_TZ)
    print(f"🔭 {year} yıllık gökyüzü haritası hesaplanıyor (365 gün)...")

    sky_data = engine.scan_yearly(year)
    prompt = build_yearly_prompt(sky_data)
    ai_data = call_gemini_structured(prompt, YearlyAstrologyResponse)

    payload = {
        "schema_version": 1,
        "type": "yearly",
        "year": year,
        "generated_at": now_tr.isoformat(timespec="seconds"),
        "headline": ai_data["year_headline"],
        "overview": ai_data["year_overview"],
        "eclipses": sky_data["eclipses"],
        "major_transits": ai_data["major_transits"],
        "signs": signs_list_to_map(ai_data["signs"]),
        "disclaimer": "Astroloji içerikleri eğlence ve genel farkındalık amaçlıdır; tıbbi, hukuki veya finansal tavsiye niteliği taşımaz.",
    }

    out_path = os.path.join(get_output_dir(), f"yearly_{year}.json")
    atomic_write_json(out_path, payload)
    print(f"✅ {year} yıllık rehber kaydedildi: {out_path} (model: {ai_data.get('_model')})")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Gezo Astroloji İçerik Üreticisi (Skyfield + Gemini)")
    parser.add_argument("--mode", choices=["weekly", "yearly", "both"], default="weekly")
    parser.add_argument("--year", type=int, default=2027)
    parser.add_argument("--week-start", type=str, default=None, help="Opsiyonel YYYY-MM-DD Pazartesi başlangıcı")
    parser.add_argument("--dry-sky", action="store_true", help="Yalnızca Skyfield gökyüzü verisini basar (LLM çağırmaz)")
    args = parser.parse_args()

    engine = SkyEngine()

    if args.dry_sky:
        now_tr = datetime.now(TR_TZ)
        if args.mode in ("weekly", "both"):
            ws, we = resolve_target_week(args.week_start, now_tr)
            print("=== WEEKLY SKY ===")
            print(json.dumps(engine.scan_weekly(ws, we), ensure_ascii=False, indent=2))
        if args.mode in ("yearly", "both"):
            print(f"=== YEARLY {args.year} SKY ===")
            print(json.dumps(engine.scan_yearly(args.year), ensure_ascii=False, indent=2))
        return

    generated_files = []
    if args.mode in ("weekly", "both"):
        generated_files.append(generate_weekly(engine, args.week_start))
    if args.mode in ("yearly", "both"):
        generated_files.append(generate_yearly(engine, args.year))

    marker = os.path.join(get_output_dir(), ".upload_ready")
    with open(marker, "w", encoding="utf-8") as f:
        f.write("\n".join(os.path.basename(p) for p in generated_files) + "\n")


if __name__ == "__main__":
    try:
        main()
    except QuotaExhaustedError as e:
        print(f"🚨 {e}")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Astroloji üretimi başarısız: {e}")
        sys.exit(1)
