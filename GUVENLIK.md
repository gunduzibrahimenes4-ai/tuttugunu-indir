# Güvenlik sınırları

## Ağ ve erişim

- Kullanıcı adresleri, yönlendirmeler, iframe’ler ve tüm manifest parçaları HTTPS ve tam alan adı listesiyle denetlenir. DNS yanıt kümesindeki tüm IP’ler kontrol edilir. TLS özgün sunucu adıyla doğrulanır, bağlantı doğrulanmış adrese sabitlenir. Özel, ayrılmış veya yerel adresler reddedilir.
- Docker profilinde yt-dlp ve Chromium işçisi `network_mode: none` ile başlar. İşçi root yetkisiyle veya ek ağ arayüzüyle başlamayı reddeder. İşçi ve web süreci iki ayrı, tek yönlü yazma izinli Unix soket dizini paylaşır. İşçinin çalışma kökü salt okunur. Parola ve iş dosyası dizini işçiye verilmez.
- Aracı yalnız GET/HEAD ve iş için tanımlanan tam kaynak/bağımlılık alan adlarını kabul eder. Analiz yetkisi kısa ömürlü, iptal edilebilir ve istek, yanıt boyutu ile toplam bayt kotasına bağlıdır. İstek çerezi, yetki başlığı, kimlik taklidi, WebSocket ve service worker kullanımı kapsam dışındadır.
- Chromium, kendi sandbox’ıyla başlatılır. yt-dlp yalnız eşleşen tekil çıkarıcıları kullanır. Oynatma listesini ve hesap erişimini kullanmaz. JavaScript çalışma zamanı, uzak bileşen, eklenti, çerez ve lisans modülü eklenmez. Vimeo’da yalnız yayımlanmış indirme seçeneği işlenir. DRM, 401/403 erişim kısıtı ve HTTP 429 başka bir motorla zorlanmaz.
- FFmpeg/FFprobe uygulamanın özel veri dizinindeki yerel dosyaları alır. Protokol ve demuxer listesi, dış MOV referansı engeli, işlem süresi, çıktı boyutu, iş parçacığı ve tekil bellek ayırma sınırları uygulanır.

## Kötüye kullanım ve veri

Web profili HTTPS ve güçlü parola gerektirir. İmzalı süreli oturum, sahibiyle bağlı iş ve dosya erişimi, Origin ve Host denetimi, CSP, HSTS, gövde boyut sınırı, oturum ve sunucu genelinde hız sınırı, kısa dosya ömrü, sınırlı işlem kuyruğu ve eşzamanlı aktarım sınırı uygulanır. Veri dizini tek süreç tarafından kilitlenir. SQLite'a uzak URL, imza veya çerez yazılmaz.

Bir işin varsayılan kaynak ve çıktı tavanı ayrı ayrı 64 MiB’dir. Özellikle transcode maliyeti yüksek akışlar için kaynak limitlerini ve işçi kapasitesini birlikte ayarla. Genel dağıtım öncesinde ağsız kapsayıcı denetimi, kullanıcı bazlı erişim ve kota, broker ile FFmpeg için kaynak tüketimi ve bağımsız güvenlik değerlendirmesi gerekir. Render profili parola korumalı statik pilot olarak kalır. Docker Compose profili ayrıca bir TLS giriş katmanı ister.

Kullanım koşulu indirme yetkisine sahip olmaktır. Sağlayıcının yayımladığı bir akış adresi tek başına açık indirme yetkisini kanıtlamaz. Hak sahibi kurulum yöneticisine sayfayı ve varsa işin iz kimliğini iletebilir.
