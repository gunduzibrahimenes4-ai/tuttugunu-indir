# Platform doğrulaması

10 Aralık 2026, Windows, Python 3.12.10, FFmpeg/FFprobe 9.1 ve Chromium 159.0.8154.6. Canlı indirme kanıtı yalnızca aşağıda belirtilen normal sayfa ve akış için geçerlidir.

## Canlı tarayıcı indirmesi başarılı

| Platform | Normal sayfadan alınan gerçek çıktı |
|---|---|
| Wikimedia Commons | Sayfadaki yayımlanmış 480p WebM türevi seçildi. MP4 olarak kaydedildi. 160.742 bayt, 854×480 H.264/AAC ve 15,667 sn. Sağlayıcı türevinin ölçülen giriş süresi 15,792 sn. [Lisanslı örnek](https://commons.wikimedia.org/wiki/File:Big_Buck_Bunny_8_seconds_bird_clip.ogv) |
| Internet Archive | Normal öğe sayfasındaki yayımlanmış MP4 seçildi. 61.878.691 bayt, 640×360 H.264/AAC ve 596,480 sn. Yayın dosyasının adından bağımsız olarak FFprobe çıktısı esas alındı. [Lisanslı öğe](https://archive.org/details/BigBuckBunny_124) |

Her iki dosya Blender Foundation’ın **Big Buck Bunny** eserinden alınmıştır. Atıf `(c) copyright Blender Foundation | www.bigbuckbunny.org`. [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)

## Kısmi destek ve başarısız denemeler

- Wikimedia’nın uzun özgün Ogg dosyası için normal öğe ve indirme bağlantısı bulundu. CDN HTTP 429 döndürdü ve iş durdu. Kısa doğrulanmış türevle aynı sonuç varsayılmaz. [Uzun özgün dosyanın sayfası](https://commons.wikimedia.org/wiki/File:Big_Buck_Bunny_medium.ogv)
- Exxen ve tabii profilleri abonelik ya da resmî erişim gerektiren sayfaları reddeder. Exxen ana sayfası erişim kontrolünde HTTP 200 döndürdü. Bu sonuç medya indirme izni içermez.
- Vimeo profili yayımlanmış indirme seçeneği arar. Playwright ile yalnız oynatmaya sunulan Vimeo akışları işlenmez. [Vimeo indirme politikası](https://help.vimeo.com/hc/en-us/articles/12426502581265-How-to-download-a-video-on-Vimeo)

## Profil mevcut, yetkili canlı indirme doğrulanmadı

Bu grupta tam alan adı eşleştirme ve uygun yerlerde tekil sayfa yolu için kontrollü testler geçti. HEAD sonucu, medya indirme testi değildir. Normal sayfadan oynatma isteği veya dosya indirmesi yetkili örnek olmadan çalıştırılmadı.

| Sağlayıcı | Uygulama yolu | Normal erişim kontrolü |
|---|---|---|
| NOW TV | Statik sağlayıcı profili, izole Chromium seçeneği | Bilinen bölüm sayfası HTTP 200 |
| Kanal D | Statik sağlayıcı profili, izole Chromium seçeneği | Ana sayfa HTTP 200 |
| Star TV | Statik sağlayıcı profili, izole Chromium seçeneği | Ana sayfa HTTP 403 |
| TV8 | Statik sağlayıcı profili, izole Chromium seçeneği | Ana sayfa HTTP 200 |
| Show TV | Statik sağlayıcı profili, izole Chromium seçeneği | Ana sayfa HTTP 200 |
| ATV | Statik sağlayıcı profili, izole Chromium seçeneği | Ana sayfa HTTP 200 |
| TRT | Statik profil. Eşleşen TRT Çocuk sayfaları için yt-dlp, açık oynatıcılar için Chromium seçeneği | TRT 1 ana sayfası HTTP 200 |
| YouTube | Tek video/Shorts profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 200 |
| Instagram | Gönderi/Reel profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 200 |
| X | Gönderi profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 301, twitter.com |
| TikTok | Tek video ve kısa paylaşım URL’si profili, yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 200 |
| Facebook | Tekil video/Reel profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 200 |
| Vimeo | Açık indirme bağlantısı profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 301, vimeo.com |
| Dailymotion | Tekil video profili ve yt-dlp çıkarıcı eşlemesi | Ana sayfa HTTP 200 |

yt-dlp çıkarıcısının kurulumda bulunması, imza üretimi, kimlik doğrulama ya da özel HTTP yöntemleri gerektiren bir kaynağa indirme izni sağlamaz. Türkiye TV profillerinin çoğunda sağlayıcıya özel yt-dlp çıkarıcısı seçilmez. Uygun profiller yalnız statik HTML veya güvenli Chromium zincirini kullanır. Canlı Playwright ve yt-dlp entegrasyonunun Docker ağ alanında çalışma testi Linux çalıştırıcısı gerektirir.
