import os
import sys
import json
import feedparser
import time
import tempfile
import subprocess
import socket
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from dateutil import parser as date_parser
from google import genai
from pydantic import BaseModel, Field
from typing import Optional, List
from bs4 import BeautifulSoup
from rapidfuzz import fuzz
from google.cloud import texttospeech
import imageio_ffmpeg

# Global zaman aşımı: herhangi bir ağ isteği 15 sn'de cevap vermezse bağlantı kopar.
socket.setdefaulttimeout(15)

# 🛡️ ANTI-BAN (ENGEL ÖNLEYİCİ) KİMLİK
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
feedparser.USER_AGENT = USER_AGENT

TR_TZ = timezone(timedelta(hours=3))

# Bir maddenin güncellenmeden listede en fazla ne kadar kalabileceği (saat).
# Süre, maddenin SON GÜNCELLENME zamanına (last_updated) göre hesaplanır.
STALE_ITEM_MAX_AGE_HOURS = 16

# Liste boyutu sınırları
MIN_ITEMS = 4
MAX_ITEMS = 6

# Bir maddede tutulacak en fazla kaynak linki (en yeniler korunur).
MAX_SOURCE_LINKS = 6

# 5 Katmanlı Ücretsiz Kota Yedekleme Zinciri (Standart 20 RPD x3 + Lite 500 RPD x2)
MODEL_FALLBACK_CHAIN = [
    'gemini-3.8-flash',
    'gemini-3.6-flash',
    'gemini-2.5-flash',
    'gemini-3.5-flash-lite',
    'gemini-3.1-flash-lite',
]

# "Değişiklik yok" kararı yalnızca bu modellerden geldiyse yeni haberler "görüldü" sayılır.
# Yedek (zayıf) modelden gelen karar haberleri tüketmez: sonraki turda yeniden değerlendirilir.
PRIMARY_MODELS = tuple(MODEL_FALLBACK_CHAIN[:2])

# Geçici 503/UNAVAILABLE hatasında aynı modeli bu aralıklarla (sn) tekrar dene, sonra sıradaki modele geç.
TRANSIENT_MARKERS = ("503", "UNAVAILABLE")
TRANSIENT_RETRY_DELAYS = (10, 25)

QUOTA_MARKERS = ("429", "RESOURCE_EXHAUSTED")
RETRYABLE_MARKERS = QUOTA_MARKERS + ("503", "UNAVAILABLE", "404", "NOT_FOUND")

# Chirp 3 HD istek başına ~5000 bayt sınırı var; güvenli pay bırakıyoruz.
TTS_MAX_BYTES = 4500

# source_titles içindeki "[CNN Türk] Başlık" / "CNN Türk] Başlık" önekini temizler.
# Köşeli parantez içermeyen en fazla 40 karakterlik kaynak adını hedefler;
# böylece başlığın ortasındaki "[Video]" gibi ifadeler yanlışlıkla silinmez.
SOURCE_PREFIX_RE = re.compile(r'^\[?[^\[\]]{1,40}\]\s*')

SOURCES = [
    {"name": "CNN Türk",     "url": "https://www.cnnturk.com/feed/rss/all/news"},
    {"name": "Hürriyet",     "url": "https://www.hurriyet.com.tr/rss/anasayfa"},
    {"name": "Sözcü",        "url": "https://www.sozcu.com.tr/feeds-son-dakika"},
    {"name": "Sabah",        "url": "https://www.sabah.com.tr/rss/gundem.xml"},
    {"name": "Milliyet",     "url": "https://www.milliyet.com.tr/rss/rssnew/sondakikarss.xml"},
    {"name": "Habertürk",    "url": "https://www.haberturk.com/rss/manset.xml"},
    {"name": "En Son Haber", "url": "https://www.ensonhaber.com/rss/ensonhaber.xml"},
    {"name": "Mynet",        "url": "https://www.mynet.com/haber/rss/sondakika"},
    {"name": "NTV Spor",     "url": "https://www.ntvspor.net/rss/anasayfa"},
    {"name": "Fotomaç",      "url": "https://www.fotomac.com.tr/rss/son24saat.xml"},
    {"name": "Ekonomim",     "url": "https://www.ekonomim.com/rss"}
]


class QuotaExhaustedError(Exception):
    """Zincirdeki TÜM modeller kota nedeniyle başarısız oldu; yeniden denemek anlamsız."""


# Yapay Zeka Çıktı Şemaları (Type-Safe Yapı)
class NewsItem(BaseModel):
    title: str = Field(description="Vurucu Kısa Başlık. Maksimum 6 kelime.")
    desc: str = Field(description="Detaylı açıklama. 2-3 cümle.")
    source_titles: List[str] = Field(description="Bu maddeyi oluştururken kullanılan ham RSS başlıkları.")

class SummaryResponse(BaseModel):
    has_changes: bool = Field(description="Sana verilen 'Bir Önceki Saatin Özeti' ile yeni gelen haberleri kıyasladığında, gündemi değiştirecek ÖNEMLİ YENİ BİR GELİŞME var mı?")
    detailed_summary: Optional[List[NewsItem]] = Field(default=None, description="Haber maddelerinin listesi.")
    sources_used: Optional[str] = Field(default=None, description="Kullanılan kaynaklar. Örn: 'CNN Türk • Sözcü'")


# ----------------------------------------------------------------------------
# Yardımcılar
# ----------------------------------------------------------------------------
def get_output_dir():
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'cdn_data', 'summaries'
    )


def atomic_write_json(path, payload, **dump_kwargs):
    """Yazma sırasında kesilirse bozuk JSON kalmasın diye tmp + os.replace."""
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, **dump_kwargs)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def normalize_link(link):
    """utm_*, fbclid vb. takip parametrelerini ve fragment'ı temizler."""
    link = (link or "").strip()
    if not link:
        return ""
    try:
        parts = urlsplit(link)
        query = [
            (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not (k.lower().startswith("utm_") or k.lower() in ("fbclid", "gclid", "ref", "source"))
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    except Exception:
        return link


def build_sources_line(items, fallback=""):
    """Maddelerin gerçek source_links alan adlarından 'CNN Türk • Sözcü' satırı üretir.
    SOURCES listesi tek kaynak: ad <-> alan adı eşleşmesi buradan türetilir.
    Hiç link eşleşmediyse (ör. eski veri) modelin yazdığı satıra düşer."""
    domain_to_name = {}
    for src in SOURCES:
        host = (urlsplit(src["url"]).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            domain_to_name[host] = src["name"]

    names = []
    for item in items or []:
        for link in (item or {}).get("source_links") or []:
            host = (urlsplit(link).hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            for domain, name in domain_to_name.items():
                if host == domain or host.endswith("." + domain):
                    if name not in names:
                        names.append(name)
                    break

    return " • ".join(names) if names else (fallback or "")


# ----------------------------------------------------------------------------
# Haber toplama
# ----------------------------------------------------------------------------
def fetch_source(source, today_start):
    items = []
    try:
        feed = feedparser.parse(source['url'])

        status = getattr(feed, "status", None)
        if status and status >= 400:
            print(f"⚠️ {source['name']} HTTP {status} döndürdü.")
        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"⚠️ {source['name']} feed'i okunamadı: {getattr(feed, 'bozo_exception', '')}")
    except Exception as e:
        print(f"❌ {source['name']} okunurken hata (Atlandı): {e}")
        return items

    for entry in feed.entries:
        # Hata tek bir girdiyi etkiler, kaynağın geri kalanı kaybolmaz.
        try:
            title = (entry.get('title') or '').strip()
            if not title:
                continue

            raw_date = entry.get('published') or entry.get('updated') or entry.get('pubDate')
            if not raw_date:
                continue
            pub_date = date_parser.parse(raw_date)
            if pub_date.tzinfo is None:
                # Türk sitelerinin feed'leri çoğunlukla yerel saatle yayınlar.
                pub_date = pub_date.replace(tzinfo=TR_TZ)
            if pub_date < today_start:
                continue

            link = normalize_link(entry.get('link') or entry.get('id') or '')
            if not link:
                continue

            raw_desc = entry.get('summary', entry.get('description', ''))
            clean_desc = BeautifulSoup(raw_desc, "html.parser").get_text(separator=' ', strip=True)[:300]

            items.append({
                "source": source['name'],
                "title": title,
                "desc": clean_desc,
                "link": link,
                "published": pub_date
            })
        except Exception as e:
            print(f"⚠️ {source['name']} girdisi atlandı: {e}")
            continue
    return items


def get_todays_news():
    now_tr = datetime.now(TR_TZ)
    today_start = now_tr - timedelta(hours=24)

    print(f"🔎 {now_tr.strftime('%d.%m.%Y %H:%M')} itibarıyla son 24 saatin haberleri taranıyor...")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda s: fetch_source(s, today_start), SOURCES))

    news, seen = [], set()
    for source_items in results:
        for n in source_items:
            if n['link'] in seen:
                continue
            seen.add(n['link'])
            news.append(n)

    # Modele en yeni haberler önce gitsin.
    news.sort(key=lambda n: n['published'], reverse=True)
    return news


def get_previous_summary():
    local_path = os.path.join(get_output_dir(), 'hourly_latest.json')
    if os.path.exists(local_path):
        try:
            with open(local_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ Lokal önceki özet okunamadı: {e}")
    return None


def get_seen_links_cache():
    local_path = os.path.join(get_output_dir(), 'seen_links_cache.json')
    if os.path.exists(local_path):
        try:
            with open(local_path, 'r', encoding='utf-8') as f:
                links = json.load(f).get("seen_links", [])
            # Eski (ham) linkleri normalize et: ilk çalıştırmada büyük delta oluşmasın,
            # ve cache dosyası bir sonraki kayıtta kalıcı olarak temizlenmiş olsun.
            return list(dict.fromkeys(l for l in (normalize_link(x) for x in links) if l))
        except Exception as e:
            print(f"⚠️ Lokal link cache okunamadı: {e}")
    return []


# ----------------------------------------------------------------------------
# Gündem yönetimi
# ----------------------------------------------------------------------------
def expire_stale_items(previous_summary_data, max_age_hours=STALE_ITEM_MAX_AGE_HOURS):
    """Güncellenmeden max_age_hours'tan uzun süre kalan maddeleri düşürür.
    Döndürür: (veri, düşürülen_madde_sayısı)"""
    if not previous_summary_data or "items" not in previous_summary_data:
        return previous_summary_data, 0

    now = datetime.now(TR_TZ)
    fresh_items = []
    expired_count = 0

    for item in previous_summary_data["items"]:
        # Son güncelleme zamanı yoksa (eski format) first_seen'e düş.
        ref_time = item.get("last_updated") or item.get("first_seen")
        if ref_time:
            try:
                ref_dt = date_parser.parse(ref_time)
                if ref_dt.tzinfo is None:
                    ref_dt = ref_dt.replace(tzinfo=TR_TZ)
                if now - ref_dt > timedelta(hours=max_age_hours):
                    expired_count += 1
                    continue
            except Exception:
                pass
        fresh_items.append(item)

    if expired_count:
        print(f"🗑️ {expired_count} bayat madde ({max_age_hours} saatten uzun süredir güncellenmemiş) gündemden düşürüldü.")

    previous_summary_data["items"] = fresh_items
    return previous_summary_data, expired_count


def track_first_seen(summary_items, previous_summary_data, now_iso):
    """first_seen (ilk görülme) ve last_updated (son anlamlı değişiklik) alanlarını yönetir."""
    prev_by_title = {}
    if previous_summary_data and "items" in previous_summary_data:
        for i in previous_summary_data["items"]:
            if i.get("title"):
                prev_by_title[i["title"]] = i

    for item in summary_items:
        prev = prev_by_title.get(item.get("title"))
        item["first_seen"] = prev["first_seen"] if prev and prev.get("first_seen") else now_iso

        # Eski başlıklar RSS feed'inden düşse bile önceki turda eşleşen linkler kaybolmasın.
        prev_links = (prev or {}).get("source_links") or []
        merged_links = list(dict.fromkeys(prev_links + (item.get("source_links") or [])))
        item["source_links"] = merged_links[-MAX_SOURCE_LINKS:]

        changed = (not prev) or prev.get("desc") != item.get("desc")
        if changed:
            item["last_updated"] = now_iso
        else:
            item["last_updated"] = prev.get("last_updated") or item["first_seen"]

    return summary_items


# ----------------------------------------------------------------------------
# Yapay zeka
# ----------------------------------------------------------------------------
def generate_ai_summary(new_news_data, previous_summary_data=None):
    def _clock(n):
        pub = n.get('published')
        return pub.astimezone(TR_TZ).strftime('%H:%M') if pub else '--:--'

    # Başlık biçimi "[Kaynak] Başlık" olarak korunur (source_titles eşleştirmesi buna dayanır);
    # saat Detay bölümünün başına eklenir.
    news_text = "\n".join([
        f"- [{n['source']}] {n['title']} (Saat {_clock(n)} | Detay: {n['desc']})"
        for n in new_news_data
    ])
    now_str = datetime.now(TR_TZ).strftime('%d.%m.%Y %H:%M')

    prev_items = []
    if previous_summary_data and previous_summary_data.get("items"):
        # Modele yalnızca gerekli alanları ver (token tasarrufu + karışıklık önleme).
        prev_items = [
            {
                "title": i.get("title"),
                "desc": i.get("desc"),
                "source_titles": i.get("source_titles", []),
            }
            for i in previous_summary_data["items"]
        ]

    prev_context = ""
    if prev_items:
        prev_text = json.dumps(prev_items, ensure_ascii=False, indent=2)
        prev_context = f"\nBİR ÖNCEKİ SAATİN ÖZETİ (MEVCUT GÜNDEM):\n{prev_text}\n"

    # Mevcut liste yetersizse modeli has_changes=true'ya zorla.
    shortage_note = ""
    if len(prev_items) < MIN_ITEMS:
        shortage_note = (
            f"\nÖNEMLİ: Mevcut gündemde yalnızca {len(prev_items)} madde var "
            f"(minimum {MIN_ITEMS} gerekli). Bu nedenle has_changes=true döndürmek ZORUNDASIN "
            f"ve Delta Havuzu'ndaki en önemli gelişmelerle listeyi {MIN_ITEMS}-{MAX_ITEMS} maddeye tamamlamalısın.\n"
        )

    prompt = f"""
Sen Gezo Gündem uygulamasının Kıdemli Genel Yayın Yönetmenisin.

ŞU ANKİ ZAMAN (Türkiye saati): {now_str}

Aşağıda SON GÜNCELLEMEDEN BU YANA sisteme düşmüş olan SADECE YENİ HABERLER (DELTA HAVUZU) bulunuyor.
Haberler en yeniden en eskiye sıralıdır ve her birinin yanında yayın saati yazar:
{news_text}

Aşağıda ise sistemde kayıtlı olan MEVCUT GÜNDEM bulunuyor (Bu veri, önceki çalıştırmada üretilmiş JSON'daki `detailed_summary` listesidir):
{prev_context}
{shortage_note}
GÖREVİN VE EDİTORYAL KURALLAR:
1. KESİN ÇIKTI FORMATI:
Yanıtın SADECE VE SADECE geçerli bir JSON olmalıdır.
- Markdown (```json) kullanma.
- Kod bloğu kullanma.
- Açıklama yazma.
- Ön metin yazma.
- Sadece ham JSON string'i döndür.

2. KARAR AKIŞI (ÇOK KRİTİK):
Önce Delta Havuzu ile Mevcut Gündemi karşılaştır.
Önce değişiklik gerekip gerekmediğine karar ver.
Daha sonra yalnızca uygun JSON çıktısını üret.
JSON'u üretmeden önce editoryal kararını tamamla.

3. HARMANLAMA VE HAFIZA (KRİTİK):
"MEVCUT GÜNDEM" senin ana listendir.
Listeyi sıfırdan oluşturma.
Mevcut gündemdeki `title` alanları o olayların değişmez kimliğidir (ID), sadece stilistik/kozmetik sebeplerle değiştirilmez.
FAKAT olayın DURUMU değiştiyse (örn: "devam ediyor" iken sona erdiyse, "başlayacak" iken başladıysa,
iptal edildiyse, sonuçlandıysa) title bu yeni durumu yansıtacak şekilde GÜNCELLENMELİDİR.
Örnek: "NATO Zirvesi Ankara'da Devam Ediyor" → zirve bittiyse → "NATO Zirvesi Ankara'da Sona Erdi"
Böyle bir durum güncellemesi yapıldığında `desc` de yeni sonucu yansıtacak şekilde güncellenir.
Bunun dışındaki durumlarda:
- Yeni bilgi varsa yalnızca `desc` güncellenebilir.
- Yeni bilgi yoksa `desc` değiştirilmemelidir.
- Başlıkları gereksiz yere yeniden yazma.

4. KAYNAK BAŞLIKLARI (source_titles):
`source_titles`, o olaya ait tüm geçerli RSS başlıklarının birleşimidir.
Güncelleme sırasında:
- yalnızca aynı olaya ait yeni ve gerçek RSS başlıklarını ekle,
- mevcut ilgili başlıkları koru,
- aynı başlığı ikinci kez ekleme,
- farklı olaylara ait başlıkları aynı dizide birleştirme.

5. ANLAMLI GELİŞME KRİTERİ:
Aynı olay için yalnızca farklı kaynaklardan haberler geldiyse fakat kamuoyu açısından anlamlı yeni bir gelişme yoksa `has_changes=false` döndür.
RSS akışındaki ufak kelime değişikliklerine, tekrar haberlere ve farklı kaynakların aynı olayı yeniden yayınlamasına kanma.

6. OLAY BİRLEŞTİRME (DEDUPLICATION):
Aynı olaya ait farklı RSS başlıklarını tek maddede birleştir.
Bir olay için listede yalnızca BİR madde bulunmalıdır.

7. LİSTE BOYUTU:
Bu kural yalnızca `has_changes=true` olduğunda oluşturulan `detailed_summary` için geçerlidir.
Nihai liste:
- en az {MIN_ITEMS},
- en fazla {MAX_ITEMS} maddeden oluşmalıdır.

8. KIYASLAMA VE STABİLİTE:
Yeni bir olay, mevcut listedeki en düşük öncelikli olaydan DAHA ÖNEMLİ DEĞİLSE listeye eklenmeyecektir.
Yeni olay ile mevcut listedeki en düşük öncelikli olay benzer önem seviyesindeyse mevcut liste korunmalıdır.
Kararsız kalınan tüm durumlarda mevcut gündemi koru.
Nihai listeyi önem derecesine göre sırala.
Ancak mevcut sıralamayı yalnızca önem dengesi gerçekten değişmişse değiştir.
Benzer önemdeki olayların sırası korunmalıdır.

9. KAYNAKLAR ÖZETİ (sources_used):
`sources_used` alanına yalnızca nihai listedeki haberlerde kullanılan haber kuruluşlarının benzersiz adlarını yaz.
Örnek:
AA • Reuters • BBC • TRT Haber
Aynı kaynak adını tekrar etme.

10. ZAMAN DUYARLILIĞI VE SOMUTLAŞTIRMA:
Şu anki saat yukarıda verilmiştir.
- Başlıklarda "açıklanacak", "yapılacak", "bekleniyor" gibi gelecek zaman ifadeleri varsa olayı gerçekleşmiş gibi ("açıklandı", "yapıldı") yazma. Olay henüz gerçekleşmediyse gelecek ya da şimdiki zamanla yaz.
- Mevcut gündemde "açıklanacak/bekleniyor" diye duran bir olayın sonucu, rakamı, skoru ya da kararı Delta Havuzu'nda varsa bu bir DURUM DEĞİŞİKLİĞİDİR: has_changes=true döndür, başlığı ve `desc` alanını somut veriyle güncelle.
- Mevcut bir madde olayı "gerçekleşti" diye anlatıyor ama somut veri (rakam, skor, karar) içermiyorsa ve Delta Havuzu'nda bu veri varsa maddeyi güncelle.

11. DEĞİŞTİRME KARARI VE ÇIKTI OPTİMİZASYONU:
`has_changes=true` yalnızca şu durumlarda döndürülmelidir:
- Listeye gerçekten daha önemli yeni bir olay girdiyse.
- Mevcut önemli bir olayda kamuoyu açısından anlamlı yeni bir gelişme oluştuysa.
- Mevcut listedeki bir olayın DURUMU değiştiyse (madde 3'teki gibi).
- Mevcut bir maddenin beklenen sonucu ya da somut verisi geldiyse (madde 10).

Bunun dışındaki tüm durumlarda:
{{"has_changes": false}}
JSON'unu döndür.
Eğer `has_changes=false` ise başka hiçbir alan döndürme.
"""

    client = genai.Client(
        api_key=os.environ.get("GEMINI_API_KEY"),
        http_options={'api_version': 'v1beta'}
    )

    print(f"📝 Prompt boyutu: {len(prompt)} karakter ({len(new_news_data)} haber, {len(prev_items)} mevcut madde)")

    last_error = None
    failures = 0
    quota_failures = 0

    for model_name in MODEL_FALLBACK_CHAIN:
        transient_attempt = 0
        while True:
            try:
                print(f"🤖 Yapay zeka modeli '{model_name}' ile {len(new_news_data)} yeni haber değerlendiriliyor...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=genai.types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=SummaryResponse
                    )
                )

                data = None
                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, SummaryResponse):
                    data = parsed.model_dump(exclude_none=True)
                elif response.text:
                    data = json.loads(response.text)

                if data is None:
                    # Güvenlik filtresi vb. nedeniyle boş yanıt: sıradaki modeli dene.
                    failures += 1
                    last_error = ValueError(f"{model_name} boş/engellenmiş yanıt döndürdü.")
                    print(f"⚠️ {model_name} boş yanıt döndürdü. Sıradaki modele geçiliyor...")
                    break

                data["_model"] = model_name
                return data

            except Exception as e:
                last_error = e
                error_str = str(e)

                # Geçici yüksek talep (503): aynı modeli kısa beklemelerle tekrar dene.
                if any(code in error_str for code in TRANSIENT_MARKERS) and transient_attempt < len(TRANSIENT_RETRY_DELAYS):
                    delay = TRANSIENT_RETRY_DELAYS[transient_attempt]
                    transient_attempt += 1
                    print(f"⏳ {model_name} geçici hata verdi, {delay} sn sonra tekrar denenecek ({transient_attempt}/{len(TRANSIENT_RETRY_DELAYS)}).")
                    time.sleep(delay)
                    continue

                if any(code in error_str for code in RETRYABLE_MARKERS):
                    failures += 1
                    if any(code in error_str for code in QUOTA_MARKERS):
                        quota_failures += 1
                    print(f"⚠️ {model_name} başarısız ({error_str[:120]}...). Sıradaki modele geçiliyor...")
                    break
                raise

    if failures and quota_failures == failures == len(MODEL_FALLBACK_CHAIN):
        raise QuotaExhaustedError("Tüm modellerin kotası dolu.")

    raise last_error


def resolve_is_new_hybrid(summary_data, raw_news, previous_summary_data):
    title_to_link = {}
    for n in raw_news:
        norm_title = n['title'].strip().lower()
        if n.get('link') and norm_title not in title_to_link:
            title_to_link[norm_title] = n['link']

    prev_links = set()
    prev_texts = []

    if previous_summary_data and "items" in previous_summary_data:
        for item in previous_summary_data["items"]:
            for l in item.get("source_links", []):
                if l:
                    prev_links.add(l)

            p_title = (item.get("title") or "").strip().lower()
            p_desc = (item.get("desc") or "").strip().lower()
            prev_texts.append(f"{p_title} {p_desc}")

    for item in summary_data.get("detailed_summary") or []:
        if not item:
            continue

        raw_titles = item.get("source_titles", [])
        item["source_titles"] = list(dict.fromkeys(raw_titles))[-10:]
        source_titles = item["source_titles"]
        source_links = []

        for t in source_titles:
            # "CNN Türk] Başlık" veya "[CNN Türk] Başlık" önekini temizler
            clean_t = SOURCE_PREFIX_RE.sub('', t).strip().lower()
            if not clean_t:
                continue
            best_link, best_score = None, 0
            for raw_title, raw_link in title_to_link.items():
                score = fuzz.ratio(clean_t, raw_title)
                if score > best_score:
                    best_score, best_link = score, raw_link
            if best_score >= 90:
                source_links.append(best_link)

        # set() yerine dict.fromkeys: çıktı sırası deterministik kalır.
        item["source_links"] = list(dict.fromkeys(source_links))

        is_new_layer1 = True
        if item["source_links"] and any(l in prev_links for l in item["source_links"]):
            is_new_layer1 = False

        if not is_new_layer1:
            item["is_new"] = False
            continue

        c_title = (item.get("title") or "").strip().lower()
        c_desc = (item.get("desc") or "").strip().lower()
        current_text = f"{c_title} {c_desc}"

        is_new_layer2 = True
        for p_text in prev_texts:
            if fuzz.token_set_ratio(current_text, p_text) > 75:
                is_new_layer2 = False
                break

        item["is_new"] = is_new_layer2

    return summary_data


# ----------------------------------------------------------------------------
# Ses (TTS)
# ----------------------------------------------------------------------------
def reencode_cbr(audio_bytes: bytes) -> bytes:
    ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()

    with tempfile.NamedTemporaryFile(suffix=".mp3") as tmp_in, \
         tempfile.NamedTemporaryFile(suffix=".mp3") as tmp_out:
        tmp_in.write(audio_bytes)
        tmp_in.flush()

        # FFmpeg kilitlenmesini engellemek için timeout
        subprocess.run([
            ffmpeg_path, "-y", "-i", tmp_in.name,
            "-c:a", "libmp3lame",
            "-b:a", "48k",
            "-ac", "1",
            "-ar", "24000",
            tmp_out.name
        ], check=True, capture_output=True, timeout=30)

        tmp_out.seek(0)
        return tmp_out.read()


def tr_capitalize(word):
    """Türkçe'ye uygun 'KIRIKKALE' -> 'Kırıkkale', 'TÜRKİYE' -> 'Türkiye'."""
    lower = word.replace('İ', 'i').replace('I', 'ı').lower()
    first = {'i': 'İ', 'ı': 'I'}.get(lower[0], lower[0].upper())
    return first + lower[1:]


def fix_allcaps(match):
    word = match.group(0)
    return tr_capitalize(word) if len(word) >= 5 else word


def clean_tts_text(text):
    # Büyük harf düzeltmesi, kesme işareti silinmeden ÖNCE yapılmalı:
    # "İSTANBUL'da" -> "İstanbul'da" -> "İstanbulda"
    text = re.sub(r'\b[A-ZÇÖĞÜŞİ]{2,}\b', fix_allcaps, text)
    text = text.replace("'", "").replace("’", "").replace('"', '')
    text = re.sub(r'([A-Za-zÇÖĞÜŞİçöğüşı]+)-(\d+)', r'\1 \2', text)
    return text


def build_tts_chunks(summary_items, max_bytes=TTS_MAX_BYTES):
    """Metni madde sınırlarından bölerek her parçayı bayt limitinin altında tutar."""
    segments = [clean_tts_text(f"{item['title']}. {item['desc']} .... ") for item in summary_items]
    segments.append(clean_tts_text("Şimdilik gelişmeler bu kadar, gezo gündemi dinlediğiniz için teşekkürler."))

    chunks, current = [], ""
    for seg in segments:
        if current and len((current + seg).encode("utf-8")) > max_bytes:
            chunks.append(current)
            current = ""
        current += seg
    if current:
        chunks.append(current)
    return chunks


def synthesize_voice(client, voice_name, chunks, max_attempts=3):
    """Tek bir sesi sentezler; geçici ağ hatalarına karşı yerel retry yapar (Gemini kotası yakmaz)."""
    voice = texttospeech.VoiceSelectionParams(language_code="tr-TR", name=voice_name)
    audio_config = texttospeech.AudioConfig(
        audio_encoding=texttospeech.AudioEncoding.MP3,
        speaking_rate=1.0
    )

    last_error = None
    for attempt in range(max_attempts):
        try:
            audio_bytes = b""
            for chunk in chunks:
                response = client.synthesize_speech(
                    input=texttospeech.SynthesisInput(text=chunk),
                    voice=voice,
                    audio_config=audio_config
                )
                audio_bytes += response.audio_content
            return reencode_cbr(audio_bytes)
        except Exception as e:
            last_error = e
            print(f"⚠️ {voice_name} sentez denemesi {attempt + 1}/{max_attempts} başarısız: {e}")
            if attempt < max_attempts - 1:
                time.sleep(5 * (attempt + 1))

    raise RuntimeError(f"TTS oluşturulamadı ({voice_name}): {last_error}")


def generate_tts_audio(summary_items, output_dir):
    """
    Her iki ses de başarıyla üretilirse dosyaları (neredeyse) atomik olarak değiştirir.
    Herhangi biri başarısız olursa RuntimeError fırlatır ve MEVCUT mp3'lere DOKUNMAZ;
    böylece yayındaki eski JSON ile eski ses birbiriyle uyumlu kalır.
    """
    if not summary_items:
        return

    print("🎙️ Sesli özetler (MP3) oluşturuluyor...")

    voice_profiles = {
        # Charon: derin/otoriter (erkek) — Kore: nötr/bilgilendirici (kadın)
        "summary_male.mp3": "tr-TR-Chirp3-HD-Charon",
        "summary_female.mp3": "tr-TR-Chirp3-HD-Kore"
    }

    chunks = build_tts_chunks(summary_items)

    try:
        client = texttospeech.TextToSpeechClient()
    except Exception as e:
        raise RuntimeError(f"TTS İstemcisi başlatılamadı (GCP kimlik bilgileri eksik olabilir): {e}")

    # 1) Önce ikisini de bellekte üret; biri patlarsa diske hiçbir şey yazılmaz.
    rendered = {
        filename: synthesize_voice(client, voice_name, chunks)
        for filename, voice_name in voice_profiles.items()
    }

    # 2) İkisi de hazır: tmp'ye yaz, sonra yer değiştir.
    tmp_paths = {}
    try:
        for filename, data in rendered.items():
            tmp_path = os.path.join(output_dir, filename) + ".tmp"
            with open(tmp_path, "wb") as out:
                out.write(data)
            tmp_paths[filename] = tmp_path
        for filename, tmp_path in tmp_paths.items():
            final_path = os.path.join(output_dir, filename)
            os.replace(tmp_path, final_path)
            print(f"✅ Ses dosyası kaydedildi: {final_path}")
    finally:
        for tmp_path in tmp_paths.values():
            if os.path.exists(tmp_path):
                os.remove(tmp_path)


# ----------------------------------------------------------------------------
# Yayın saati / kayıt
# ----------------------------------------------------------------------------
# Sabit yayın saatleri — gerçek çalışma zamanından bağımsız
SLOT_HOURS_TR = [9, 14, 21]
TRIGGER_GRACE_MINUTES = 10  # Cron 55. dakikada tetiklendiği için ileri kaydırma payı

def get_edition_slot(now_tr: datetime) -> str:
    """
    Bu çalıştırmanın hangi sabit yayın saatine (09:00/14:00/21:00) ait olduğunu bulur.
    Cron X:55'te tetiklendiği ve manuel retry'lar geç kalabildiği için,
    'şu ana kadar geçmiş en yakın slot' mantığı kullanılır (küçük bir grace payı ile).
    Böylece 14:00 slotu patlayıp 15:15'te manuel tetiklense bile etiket hep "14:00" kalır.
    """
    adjusted = now_tr + timedelta(minutes=TRIGGER_GRACE_MINUTES)
    candidates = []
    for day_offset in (0, -1):
        base_date = adjusted.date() + timedelta(days=day_offset)
        for h in SLOT_HOURS_TR:
            slot_dt = datetime(
                base_date.year, base_date.month, base_date.day, h, 0, 0,
                tzinfo=adjusted.tzinfo
            )
            if slot_dt <= adjusted:
                candidates.append(slot_dt)
    chosen = max(candidates)
    return chosen.strftime("%H:%M")


def save_to_cdn(summary_data, scanned_count, all_raw_news, previous_seen_links, audio_version=None):
    output_dir = get_output_dir()
    os.makedirs(output_dir, exist_ok=True)

    now_tr = datetime.now(TR_TZ)
    yesterday_tr = now_tr - timedelta(hours=24)
    doc_id = now_tr.strftime("%Y-%m-%d_%H-%M")
    now_iso = now_tr.isoformat(timespec='seconds')

    items_out = summary_data.get('detailed_summary') or []

    cdn_payload = {
        "date": doc_id,
        "generated_at": now_iso,
        # Yalnızca ses gerçekten yeniden üretildiğinde değişir; uygulama
        # dosya adı / trackId / kayıtlı konum için bunu kullanır.
        "audio_version": audio_version or now_iso,
        "edition_slot": get_edition_slot(now_tr),
        "range": {
            "start": yesterday_tr.isoformat(timespec='seconds'),
            "end": now_iso
        },
        "scanned_count": scanned_count,
        "items": items_out,
        "sources": build_sources_line(items_out, summary_data.get('sources_used') or "")
    }

    latest_path = os.path.join(output_dir, "hourly_latest.json")
    atomic_write_json(latest_path, cdn_payload, separators=(',', ':'))
    print(f"📦 Özet dosyası güncellendi: {latest_path}")

    # En yeni 2000 linki tut: tekrar görülen eski linkler "yeni" konuma taşınır,
    # böylece hâlâ feed'de olan linkler kırpmada kaybolmaz.
    combined = [l for l in previous_seen_links if l] + [n['link'] for n in all_raw_news if n.get('link')]
    deduped_newest_first = list(dict.fromkeys(reversed(combined)))[:2000]
    updated_seen_links = list(reversed(deduped_newest_first))

    cache_path = os.path.join(output_dir, "seen_links_cache.json")
    atomic_write_json(cache_path, {"seen_links": updated_seen_links})
    print(f"🗄️ Link cache dosyası güncellendi (Toplam Link: {len(updated_seen_links)})")

    with open(os.path.join(output_dir, ".upload_ready"), 'w') as f:
        f.write("ready")


# ----------------------------------------------------------------------------
# Ana akış
# ----------------------------------------------------------------------------
def validate_items(items):
    items = [i for i in (items or []) if i]
    if not MIN_ITEMS <= len(items) <= MAX_ITEMS:
        raise ValueError(f"Geçersiz madde sayısı: {len(items)} (beklenen {MIN_ITEMS}-{MAX_ITEMS})")
    return items


if __name__ == "__main__":
    raw_news = get_todays_news()

    if len(raw_news) == 0:
        print("⚠️ Haber bulunamadı, işlem durduruldu.")
        sys.exit(0)

    total_scanned = len(raw_news)

    seen_links = get_seen_links_cache()
    seen_links_set = set(seen_links)

    new_unseen_news = [n for n in raw_news if n['link'] not in seen_links_set]

    print(f"📊 Toplam Havuz: {total_scanned} | Daha Önce Görülen: {len(seen_links)} | Yepyeni (Delta): {len(new_unseen_news)}")

    if len(new_unseen_news) == 0:
        print("🛑 Gündeme düşen YENİ hiçbir haber yok. Erken çıkış yapılıyor (Sıfır LLM maliyeti).")
        sys.exit(0)

    prev_summary = get_previous_summary()
    prev_summary, expired_count = expire_stale_items(prev_summary)

    output_dir = get_output_dir()
    last_error = None
    summary = None  # LLM sonucu denemeler arasında saklanır: TTS hatası Gemini kotası yakmasın.

    for deneme in range(4):
        try:
            print(f"🔄 Deneme {deneme + 1}/4...")
            if summary is None:
                summary = generate_ai_summary(new_unseen_news, prev_summary)
            else:
                print("♻️ Önceki LLM sonucu yeniden kullanılıyor (yalnızca başarısız adımlar tekrarlanıyor).")

            prev_items = (prev_summary or {}).get("items", []) or []

            if summary.get("has_changes") is False:
                if len(prev_items) < MIN_ITEMS:
                    # Mevcut gündem yetersizken "değişiklik yok" geçerli bir cevap değil.
                    summary = None  # LLM'e yeniden sorulsun
                    raise ValueError(
                        f"Model has_changes=false döndürdü ama mevcut liste yetersiz ({len(prev_items)} madde)."
                    )

                print("🛑 Yeni haberler var ama gündemi değiştirecek kadar önemli değil. Sadece cache güncelleniyor.")

                for item in prev_items:
                    item["is_new"] = False

                fallback_summary_data = {
                    "detailed_summary": prev_items,
                    "sources_used": (prev_summary or {}).get("sources", "")
                }

                now_iso = datetime.now(TR_TZ).isoformat(timespec='seconds')
                # Bayat maddeler düştüyse JSON değişti; ses de yeniden üretilmeli.
                if expired_count:
                    os.makedirs(output_dir, exist_ok=True)
                    generate_tts_audio(prev_items, output_dir)
                    audio_version = now_iso
                else:
                    audio_version = (
                        (prev_summary or {}).get("audio_version")
                        or (prev_summary or {}).get("generated_at")
                        or now_iso
                    )

                # Karar yedek (zayıf) modelden geldiyse yeni haberler "görüldü" yazılmaz;
                # sonraki turda (güçlü modelle) yeniden değerlendirilir.
                model_used = summary.get("_model")
                consume_delta = model_used in PRIMARY_MODELS
                if not consume_delta:
                    print(f"⚠️ 'Değişiklik yok' kararı yedek modelden ({model_used}) geldi; yeni haberler görüldü sayılmadı.")

                save_to_cdn(
                    fallback_summary_data,
                    total_scanned,
                    raw_news if consume_delta else [],
                    seen_links,
                    audio_version=audio_version
                )
                print("✅ Gündem korunarak yeni linkler hafızaya (cache) alındı!")
                break

            # has_changes=true: liste doğrulaması
            try:
                summary["detailed_summary"] = validate_items(summary.get("detailed_summary"))
            except ValueError:
                summary = None  # Geçersiz LLM çıktısı: yeniden sorulsun
                raise

            summary = resolve_is_new_hybrid(summary, raw_news, prev_summary)

            now_iso = datetime.now(TR_TZ).isoformat(timespec='seconds')
            summary["detailed_summary"] = track_first_seen(
                summary["detailed_summary"], prev_summary, now_iso
            )

            os.makedirs(output_dir, exist_ok=True)
            generate_tts_audio(summary["detailed_summary"], output_dir)

            save_to_cdn(summary, total_scanned, raw_news, seen_links, audio_version=now_iso)
            print("✅ SAATLİK YAPAY ZEKA ÖZETİ BAŞARIYLA OLUŞTURULDU!")
            break

        except QuotaExhaustedError as e:
            # Günlük kota bittiyse bekleyip tekrar denemek işe yaramaz.
            print(f"🚨 {e} Yeniden deneme yapılmayacak.")
            sys.exit(1)
        except Exception as e:
            last_error = e
            print(f"❌ Deneme {deneme + 1} başarısız: {e}")
            if deneme < 3:
                time.sleep(15 * (deneme + 1))
    else:
        print(f"🚨 4 denemenin tamamı başarısız oldu! Son hata: {last_error}")
        sys.exit(1)