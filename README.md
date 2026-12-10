# Tuttuğunu İndir 1.3

İndirme iznin olan normal bir video, bölüm veya gönderi sayfasının HTTPS bağlantısını gir. Uygun kaynak bulunduğunda uygulama akışları gösterir, seçtiğin dosyayı hazırlar ve cihazına kaydeder. MP4, WebM, MKV, MP3 ve M4A çıktıları desteklenir.

## Windows'ta çalıştır

1. Python 3.12, FFmpeg ve FFprobe'u kur. `py -3.12 --version`, `ffmpeg -version` ve `ffprobe -version` komutları çalışmalı.
2. `KUR.bat` ile bağımlılıkları kur. `BASLAT.bat` ile [yerel uygulamayı aç](http://127.0.0.1:8080/).
3. **Örnek bağlantı** ile Wikimedia Commons’ın normal sayfasını ekle. İndirme iznini onayla ve **Dosyayı hazırla** seçeneğine bas.
4. Birden fazla akış varsa sayfanın 480p örneğini seçebilirsin. **Dosyalarım** bölümündeki **Dosyayı indir** düğmesi hazır dosyayı kaydeder.

`TANILAMA.bat` araç sürümlerini, sağlık ve hazırlık uçlarını kontrol eder. Windows yerel modunda statik sayfa, doğrudan medya ve şifresiz manifest motoru çalışır. yt-dlp ve Chromium çözümlemesini etkinleştiren Linux Docker Compose kurulumu [YAYIN.md](YAYIN.md) belgesindedir.

## Kaynaklar ve dosyalar

- Statik motor video/ses etiketleri, JSON-LD ve oynatıcı verileri, açık dosya bağlantıları, izinli iframe’ler, şifresiz sonlu HLS ve statik DASH kaynaklarını inceler.
- **Varsa akış ve ses seçeneklerini listele** kutusu uygun yayınlarda çözünürlük, ses ve biçim seçimini açar. Boyut bilinirse gösterilir. Seçilen çıktı çözünürlüğü, formdaki kalite üst sınırına tabidir.
- Ayrı video ve ses kaynakları uygun olduğunda birleştirilebilir. Hazırlama sırasında gerçek bayt, hız ve geçen süre gösterilir. Kalan süre hesabı aktarımın toplamı bilindiğinde görünür.
- Varsayılan izin listesi Wikimedia Commons, medya CDN’i ve MDN’nin açık örneğini kapsar. Yönetici diğer sağlayıcıları ve ilgili tam CDN alan adlarını ayarlayabilir. DRM, canlı yayın, hesap ve abonelik gerektiren içerik kapsam dışındadır. [Platform denemeleri](PLATFORM-DESTEK.md)
- Varsayılan iş sınırı 64 MiB’dir. `TI_MAX_MIB`, `TI_STAGE_SECONDS` ve `TI_MAX_SEGMENTS` Docker kapasitesine göre ayarlanabilir. Kaynak ve çıktı ayrı ayrı sınırlanır. Bir iş çalışır, bir iş bekler. Hazır dosyalar yaklaşık 30 dakika saklanır.

## Geliştirme ve doğrulama

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
node --check static/app.js
python -m playwright install chromium
python tests/e2e_browser.py
python tests/e2e_dynamic.py
python tests/e2e_platforms.py
python tests/e2e_large.py
```

Platform testi lisansı belirtilen iki gerçek sayfayı kullanır ve geçerli dış ağ erişimi gerektirir. `--uzun` eklenirse Wikimedia’daki uzun özgün dosya da denenir. Kayıt ve FFprobe ölçümleri [TEST-RAPORU.md](TEST-RAPORU.md) belgesindedir.

Temiz dağıtım ZIP’i için `python paketle.py` çalıştır. Paketleyici bir dosya listesi kullanır ve içerik ile ZIP bütünlüğünü doğrular. Mimari, güvenlik ve dağıtım ayrıntıları [MIMARI.md](MIMARI.md), [GUVENLIK.md](GUVENLIK.md) ve [YAYIN.md](YAYIN.md) belgelerindedir.
