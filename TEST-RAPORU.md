# Doğrulama raporu · 10 Aralık 2026

Ölçülen ortam Windows, Python 3.12.10, FFmpeg/FFprobe 9.1, Node.js 24.19.0, yt-dlp 2026.12.06, Playwright 1.65.3 ve Chromium 159.0.8154.6. Başlangıçta 1.2’nin 36 testi yeniden geçti.

## Çalıştırılan kontroller

| Kontrol | Sonuç |
|---|---|
| `python -m pytest -q tests` | 61 geçti. Önceki 36 test korunuyor. Sağlayıcı profilleri, gerçek yt-dlp Wikimedia çıkarıcısının kontrollü API cevabı, 403 ve 429, ağ aracısı kotası, izin dışı yönlendirme, DRM’de zinciri durdurma, seçim ve ayrı akış birleştirme denetlendi. Starlette test istemcisinin httpx kullanımı için bir kullanım dışı bırakma uyarısı verdi. |
| `python tests/e2e_dynamic.py` | Geçti. Gerçek sandbox’lı Chromium, kontrollü HTML’nin JavaScript ile çağırdığı oynatıcı verisini gördü. Statik motorun sonuç vermediği bu işte Playwright seçildi. İkinci Chromium indirilen 91.501 baytı diske yazdı. FFprobe H.264/AAC ve 3,000 sn ölçtü. |
| `python tests/e2e_platforms.py` | Normal Wikimedia Commons ve Internet Archive sayfalarından iki gerçek indirme tamamlandı. Lisans ve doğrulama sınırları [PLATFORM-DESTEK.md](PLATFORM-DESTEK.md) belgesinde. |
| `python tests/e2e_platforms.py --uzun` | Wikimedia’daki ek uzun özgün dosyanın HTTP 429 ile durması beklendiği gibi kullanıcıya bildirildi. Komut bu ek iş için başarısız koduyla çıkabilir. |
| `python tests/e2e_large.py` | 128 MiB limitli kontrollü aktarımda 91.821.387 baytlık MP4 Chromium’da kaydedildi. H.264/AAC, 640×360, 23,000 sn. SHA-256 `137b252e3f792e3cdeea278239b2bd214a913bf0e3562cea8df402c03e282bab`. |
| `python tests/e2e_browser.py --live` | Kontrollü ve MDN MP4/MP3 kayıtları, 206 ve 410, seçim, oynatma ve ileri sarma geçti. 360, 390, 768, 1280, 1440 px, koyu tema, klavye ve azaltılmış hareket Chromium’da denetlendi. |
| `python tests/e2e_web.py` | Yerel HTTPS pilotunda parolasız 401, Basic Auth ile 200, başlatmada 202, MP4 kaydı ve diğer oturumda 404 geçti. Yerel geçici sertifika kullanıldı. |
| `node --check static/app.js`, `python -m pip check` | Geçti. |
| Temiz ZIP’ten Windows kurulumu | 50 kaynak girdisi ve ZIP bütünlüğü denetlendi. Yeni dizinde `KUR.bat`, `TANILAMA.bat`, 61 Python testi ve dinamik Chromium indirme testi geçti. |
| `docker compose config --quiet` | Docker Compose v5.8.1 ile geçti. İşçi ağ modu, salt okunur dosya sistemi ve soket montajları yapılandırmada yer alıyor. |
| Render Blueprint JSON şeması | `render.yaml` resmî yayımlanan şemaya göre yerelde doğrulandı. [Render şeması](https://render.com/schema/render.yaml.json) |

## Gerçek sayfa indirmelerinin özeti

| Normal sayfa | Dosya | FFprobe | Tarayıcı kopyasının SHA-256 özeti |
|---|---:|---|---|
| Wikimedia Commons kısa klip | 160.742 bayt | MP4, 854×480, H.264/AAC, 15,667 sn | `2451539a51b41e5e57b318c645b2c18333d5f81ed29a50060da6a0fb632a4d69` |
| Internet Archive Big Buck Bunny | 61.878.691 bayt | MP4, 640×360, H.264/AAC, 596,480 sn | `71dec5eb93c773a37e25181fcb91eb34e8083008cc074c77dabc3a48d4299b3a` |

Her tarayıcı dosyası sunucu çıktısıyla boyut ve SHA-256 olarak eşleşti. Platform örnekleri gerçek DNS/TLS üzerinden alındı. Dinamik ve büyük dosya örnekleri kontrollü taşıyıcı kullandı.

## Çalıştırılamayan kontroller

- Docker API, Windows’ta Docker Engine adlandırılmış kanalını bulamadı. İmaj derleme, Linux ağ alanında çalışma, Chromium seccomp davranışı ve iki soketli uçtan uca Docker testi bu makinede çalıştırılmadı. `python tests/compose_smoke.py` ve GitHub Actions Linux adımı hazır.
- Render hesabı ve doğrulama API’sine ait çalışma alanı bilgileri bulunmadığından canlı dağıtım ve hesap düzeyindeki doğrulama yapılmadı.
- Belirtilen TV ve sosyal medya platformlarından izinli canlı dosya örneği doğrulanmadı. Profil ve giriş düzeyi erişim kontrolünün kapsamı [platform raporunda](PLATFORM-DESTEK.md).

Dağıtım ZIP’ine yalnız kaynaklar, bağımlılık tanımları, tasarım dosyaları, testler, belgeler ve dağıtım yapılandırmaları girdi. Test videoları, sanal ortamlar, tarayıcı profilleri ve geçici sertifikalar çalışma dizini dışında tutuldu.
