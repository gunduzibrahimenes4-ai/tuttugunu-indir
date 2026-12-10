# Dosya teslimi incelemesi

## 1.3 normal sayfa denemeleri

Wikimedia ilk denemede özgün dosyanın örnek isteğine zaman zaman HTTP 429 döndürdü. Seçim sırasında bütün sayfayı ve aday örneklerini tekrar okumak, geçerli görünen adayın kaybolmasına yol açıyordu. Seçim planı kısa süre bellekte tutuluyor. Wikimedia’nın kendi sayfasında yayımladığı akışlar listeleme sırasında tanınıyor ve dosya alınırken doğrulanıyor. Uzak sunucunun 429 yanıtı ayrı hata koduyla gösteriliyor ve otomatik yeniden deneme yapılmıyor.

Normal Wikimedia sayfasındaki yayımlanmış 480p türevi ve Internet Archive sayfasındaki Big Buck Bunny MP4 kaydı gerçek Chromium’da tamamlandı. Uzun özgün Wikimedia dosyasına uygulanan 429 devam etti. Ölçüler [TEST-RAPORU.md](TEST-RAPORU.md) belgesinde.

## 1.1 davranışının yeniden üretimi

10 Aralık 2026'da yerel 1.1 yedeği `5fbb388`, Windows ve gerçek Chromium 159.0.8154.6 ile açıldı. Formdan açık MDN MP4 adresi ve indirme yetkisi gönderildi. HTTP 202 alındı, iş `ready` oldu ve indirme düğmesi Chromium `expect_download` olayını üretti. Kaydedilen 1.130.951 bayt sunucu yanıtıyla aynıydı. SHA-256 `1dc4b72dffbee099d9f8a652ea8b6ba1a9a8e07c60819950e87e490cd1ec47b3`. FFprobe H.264 960×540, AAC ve 5,055 saniye ölçtü.

Bu ortamda Tuttuğunu İndir 1.1 için bildirilen indirmeme belirtisi oluşmadı. Eski VideoAl olayı farklı bir dağıtıma aittir. O dağıtımın sunucu, tarayıcı ve Render kayıtları olmadan kesin neden belirlenemedi.

## Doğrulanan kusurlar ve düzeltmeler

- İki başlangıç testi Windows FFmpeg 9.1'in DASH init/segment ve HLS fMP4 init çıktılarını çalışma dizinine yazması nedeniyle 17 testin ikisinde başarısız oldu. Fixture komutları kendi geçici dizinlerinden başlatıldı. Her iki manifest testi de gerçek FFmpeg ve FFprobe ile geçti.
- Süresi dolan dosya liste isteğinin tetiklediği temizlikte kaybolabiliyordu. Hazır dosya sunulurken silme, çıktı açılmadan önce veya aktarım sırasında gerçekleşebiliyordu. Yaşam döngüsü temizliğe ayrıldı, yanıt süresince dosya kiralama eklendi, saklama süresi dolan çıktıya HTTP 410 sağlandı. API testi kiralama varken silme reddini ve kiralama sonrasındaki temizliği doğrular.
- Başlangıç oturumu şekil doğrulaması yapıyordu. Yeni oturum HMAC imzalı ve süreli. Değiştirilmiş bir oturum ve ikinci bağımsız oturum başkasının dosya/rapor/iş eylemlerine erişemedi.
- MP4 ve MP3 için gerçek Chromium kaydı, dosya eki başlığı, HTTP 206, disk çıktısı SHA-256 eşleşmesi ve kaydedilen dosyanın FFprobe doğrulaması yeni kabul testinde ayrı ayrı ölçüldü. MP4 ön izleme testi oynatma saatini ve aramayı da doğruladı.

Sonuçlar ve tekrarlama komutları [TEST-RAPORU.md](TEST-RAPORU.md) belgesindedir.
