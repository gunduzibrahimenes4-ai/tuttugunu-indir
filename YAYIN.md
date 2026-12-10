# Tuttuğunu İndir 1.3 yayın kılavuzu

## Linux Docker Compose ile izole çözümleme

1. Docker Engine ve Compose bulunan bir Linux sunucuda kaynakları aç. Chromium sandbox için root olmayan kullanıcıya user namespace desteği ve belgelenen seccomp profili gerekir.
2. `.env.example` dosyasından `.env` oluştur. `TI_ORIGIN` değerini gerçek HTTPS adresin yap. `TI_PASSWORD` için en az 24 karakterlik rastgele bir değer kullan. Başlangıç kullanıcı adı `videoal`.
3. `TI_ALLOWED_HOSTS` alanına yalnız yetkilendirdiğin tam adları ekle. Özel sayfanın medya, oynatıcı ve betik alanları ayrıca gerekirse hem genel izin listesinde hem de ilgili kök alan için `TI_PAGE_ASSETS` JSON nesnesinde yer almalı. Örneğin `{"video.ornek.example":["cdn.ornek.example"]}`.
4. `docker compose config --quiet` ile şemayı doğrula. `docker compose up --build -d` ile web uygulamasını ve ağsız çözümleyiciyi başlat. Web servisi yalnız `127.0.0.1:8080` adresini yayımlar. TLS giriş katmanı asıl `Host` başlığını koruyarak bu porta yönlendirmeli.
5. `/health` ve `/ready` HTTP 200 döndürmeli. Giriş yaptıktan sonra `/api/config` altında `yt-dlp` ve `playwright` değerlerinin hazırlanmış olduğunu kontrol et. `python tests/compose_smoke.py` ayrı test projesinde ağ alanını, Chromium sandbox’ını ve parola pilotunu denetler.

`analyzer` kapsayıcısının ağ modu `none` olmalı. Linux hostta önce bir yetkili kaynakla gerçek indirme testi yap. Docker Compose’un çalışma profili Render tek Dockerfile profilinden ayrıdır. [Docker ağ modu](https://docs.docker.com/compose/how-tos/networking/) · [Playwright Docker yönergesi](https://playwright.dev/python/docs/docker)

Kullanılan seccomp dosyası Microsoft Playwright’ın yayımladığı profildir. Pinlenen kaynak revizyonu `ae935a43d9e376e4759548f6b3c6905c7b282333`. Lisans ve kopya `deploy/` içindedir. [Kaynak profil](https://github.com/microsoft/playwright/blob/ae935a43d9e376e4759548f6b3c6905c7b282333/utils/docker/seccomp_profile.json)

## GitHub ve Render statik pilotu

1. ZIP’i aç. İçindeki `tuttugunu-indir` klasörünün içeriğini yeni GitHub deposunun köküne yerleştir. `.github`, `.dockerignore` ve `.gitignore` dahil kaynak dosyalarını yükle. ZIP ve `.env` depo dışında kalmalı.
2. Render’da Blueprint’e `render.yaml` dosyasını ver veya Docker Web Service oluştur. Depo kökü boş, Dockerfile `./Dockerfile`, sağlık yolu `/health`. `TI_PASSWORD` değerini gizli ortam değişkeni olarak gir.
3. `TI_ORIGIN` boşsa Render’ın `RENDER_EXTERNAL_URL` değeri alınır. `/ready` ile FFmpeg ve FFprobe hazırlığını denetle. Normal bir Wikimedia Commons dosya sayfasıyla giriş ve gerçek tarayıcı indirmesi yap.
4. Uzun işlerde sunucu belleği, CPU, geçici disk ve işletim planı sınırını değerlendir. 64 MiB ve tek işçi varsayılanını koruyarak başla. `TI_MAX_MIB` 8–2048, `TI_STAGE_SECONDS` 60–1800 ve `TI_MAX_SEGMENTS` 500–4000 aralığındadır.

Render tek servis profili uygulama ve yerel FFmpeg ile çalışır. Ağsız çözümleyici için gereken iki Unix soketli Compose topolojisi bu Blueprint’te yer almaz. Render özel ağ özelliği kapsayıcıların internet bağlantısını kaldıran Compose ağ alanı değildir. [Render özel ağı](https://render.com/docs/private-network) · [Blueprint şeması](https://render.com/docs/blueprint-spec)

Hesabın olan ortamda `render blueprints validate ./render.yaml` servis oluşturmadan ek denetim yapar. Bu teslimatta şema yerelde doğrulandı. [Render CLI](https://render.com/docs/cli-reference)

## Geri alma

Compose için önceki Git etiketi veya imajından tekrar başlat. Yerel veri birimi korunacaksa yalnız servisleri durdur. Render panelinde önceki başarılı dağıtımı yeniden dağıt ve `/health` ile `/ready` uçlarını denetle. Geçici disk temizlendiğinde hazırlanmış çıktılar yeniden oluşturulur.
