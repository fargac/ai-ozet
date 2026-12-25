# Gezo Astroloji Backend Paketi (`ai-ozet`)

Bu paket doğrudan `C:\react-native\ai-ozet\` klasörüne açılacak şekilde hazırlanmıştır; mevcut saatlik özet ve manşet dosyalarına dokunmaz.

## Paket İçeriği
- `scripts/astrology_generator.py` — NASA JPL DE421 (`Skyfield`, MIT lisans) + Gemini Structured Output ile haftalık ve yıllık (2027) JSON üreticisi.
- `scripts/requirements_astrology.txt` — Mevcut `requirements.txt` dosyasını şişirmeyen izole bağımlılıklar.
- `.github/workflows/astrology_worker.yml` — Her Pazar TR 22:00 otomatik haftalık üretim + elle `weekly` / `yearly` / `both` tetikleme.

## Kurulum ve Yerel Test (Windows PowerShell)
1. ZIP içindeki klasörleri doğrudan `C:\react-native\ai-ozet\` içine çıkarın.
2. `.gitignore` dosyanıza şu iki satırı ekleyin (17 MB efemeris dosyası repoya girmesin):
   ```gitignore
   .cache/
   cdn_data/astrology/.upload_ready
   ```
3. Bağımlılıkları kurun:
   ```powershell
   pip install -r scripts/requirements_astrology.txt
   ```
4. **Sıfır LLM maliyetiyle** yalnızca Skyfield gökyüzü hesaplamasını doğrulayın:
   ```powershell
   python scripts/astrology_generator.py --mode both --year 2027 --dry-sky
   ```
5. İlk gerçek `weekly.json` ve `yearly_2027.json` dosyalarını üretin:
   ```powershell
   $env:GEMINI_API_KEY="SENIN_ANAHTARIN"
   python scripts/astrology_generator.py --mode both --year 2027
   ```
   Çıktılar `cdn_data/astrology/weekly.json` ve `cdn_data/astrology/yearly_2027.json` olarak kaydedilir.
6. GitHub'a pushladıktan sonra **Actions → Gezo Astroloji Ongoru Uretici → Run workflow** menüsünden `mode: both`, `year: 2027` seçerek ilk R2 + CDN yayınını tetikleyin.
