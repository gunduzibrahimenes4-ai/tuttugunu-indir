# Mimari ve iş akışı

| Bileşen | Sorumluluk |
|---|---|
| `app.py` ve `jobs.py` | Oturum, izin listesi, kuyruk, seçim, SQLite, dosya teslimi ve hız sınırı |
| `providers.py` | Tam alan adından sağlayıcı profili, tek video/gönderi yolu ve erişim politikası |
| `media.py` | Statik keşif, sınırlı HTTPS aktarımı, HLS/DASH, FFmpeg ve FFprobe |
| `resolvers.py` | Motor sırası, yetkili seçenekler, şeffaf fallback ve akış birleştirme planı |
| `analyzer.py` | İzole süreçte yt-dlp çıkarıcıları ve özel Chromium bağlamında sayfa analizi |
| `analysis_broker.py` ve `resolver_wire.py` | Süreli iş yetkisiyle sınırlandırılan iki Unix soketi ve HTTPS aracısı |

## Çözümleyici sırası

1. HTTPS sözdizimi ve izin listesi doğrulanır. Uzak okuma ayrı işçiye verilir. Statik motor sayfadaki yayımlanmış medya etiketlerini, JSON alanlarını, izinli gömüleri veya doğrudan medyayı inceler.
2. Statik keşif sonuç bulamazsa ve yalıtımlı işçi hazırsa sağlayıcıyla eşleşen yt-dlp çıkarıcısı çalışır. Sonuç yoksa uygun profilde Chromium devreye girer. DRM, erişim engeli ve uzak sunucu hız sınırı zinciri durdurur.
3. Yöntem seçimi ve bulunan çözümler tanılamaya yazılır. Tarayıcıya yalnızca güvenli akış bilgileri ve kısa seçim kimlikleri döner. Uzak adres ile imzalı parametreler bellekte kalır. Seçenek formu ikinci bir sayfa analizi başlatmadan yayımlanan akışa gider ve asıl indirme sırasında erişim ile dosya doğrulanır.
4. Motor kaynağı diske akıtır. FFmpeg yalnız yerel dosyalarla çalışır. FFprobe akış, süre ve boyutu denetler. Hazır dosya aynı origin’den HTTP attachment olarak teslim edilir. Uyumlu ön izleme ayrı uçta HTTP Range kullanır.

## İki soketli çözümleme

Web süreci `worker.sock` ile ağ arayüzü olmayan, root yetkisi bulunmayan işçiye gider. İşçi bir iş için rastgele yetki alır. `broker.sock` bu yetkiyle yalnız doğrulanmış HTTPS GET ve HEAD isteklerini ağ kısıtları altında yapar. Her yönlendirme ayrıca doğrulanır. Doğrudan DNS veya HTTP erişimi işçinin ağ alanında bulunmaz. Sonuçlar medya baytları yerine aday akışların sınırlı metadatasını içerir. İndirme yolunda alan adı, erişim, boyut, DRM ve medya kontrolleri tekrar uygulanır.

## Durum ve veri ömrü

`queued → resolving → fetching → processing → verifying → ready` olağan durum sırasıdır. Seçim gerektiğinde `awaiting_selection`, iptalde `cancelling` ve `cancelled`, süre dolumunda `expired` kullanılır.

SQLite güvenli iş özetini tutar. Kaynak URL’si, geçici seçim ve teknik ayrıntılar bellektedir. Yeniden başlatmada tamamlanmamış işler `INTERRUPTED` olur. Kalıcı veri dizini olan kurulumda önceki oturum hazır dosyaya süre içinde erişebilir. Akıştaki dosya son HTTP yanıtı kapanana kadar silinemez.

`POST /api/jobs` isteği `show_options` düğmesini kabul eder. `POST /api/jobs/{id}/select` eski `source_id` alanını ve isteğe bağlı `variant_id` alanını kabul eder. Liste ve ayrıntı isteklerinde `elapsed_seconds`, ölçülebiliyorsa `bytes_total`, `speed` ve `eta` yer alır. Eski dosya, ön izleme, tanılama, iptal, yeniden deneme ve silme uçları korunur.
