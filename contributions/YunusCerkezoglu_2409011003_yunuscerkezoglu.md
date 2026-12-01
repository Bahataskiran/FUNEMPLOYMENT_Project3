# Bireysel Katkı Raporu

- **Ad Soyad:** Yunus Çerkezoğlu
- **Öğrenci No:** 2409011003
- **GitHub Kullanıcı Adı:** yunuscerkezoglu
- **Sorumlu Olduğu Modül:** `service.py`

## Üstlenilen Mimari Sorumluluklar

Hem CLI hem Flask web arayüzü tarafından ortak kullanılan iş mantığı (`SupplementService`) katmanını, kritik stok ve günlük etken madde üst limit (UL) kurallarını, saat bazlı zaman simülasyonunu (`sim-step`), çok günlük simülasyonu (`demo-30d`) ve raporlama/istatistik hesaplamalarını geliştirdim.

## Yapılan Teknik Geliştirmeler ve Eklenen Bileşenler

### 1. Dinamik Envanter ve Doz İş Kuralları (`SupplementService`)
- `add_supplement`, `restock_supplement`, `update_supplement`, `remove_supplement`: Mükerrer isim kontrolü, girdi doğrulama ve atomik envanter yönetimini gerçekleştirdim.
- `take_supplement`: Miktar belirtilmediğinde ürünün `daily_dose` değerini kullanan, yetersiz stokta işlemi reddedip `INSUFFICIENT_STOCK` uyarısı üreten, stok düşümü sonrası `OUT_OF_STOCK` / `LOW_STOCK` eşiğini ve `DAILY_UPPER_LIMITS` üzerinden tüm takviyeler arası birleşik günlük etken madde üst limitini (`UPPER_LIMIT`) denetleyen karar akışını yazdım.
- `dispatch_alerts`: Üretilen uyarıları enjekte edilen `Notice` bildirim kanallarına polimorfik olarak ileten mekanizmayı kurdum.

### 2. Saat Bazlı Zaman Simülasyonu ve 30 Günlük Simülasyon
- `run_sim_step`: Verilen `--at` zamanına göre planlanan saatten önceki 1 saatlik pencerede `UPCOMING_DOSE`, saat geçildiğinde ise `MISSED_DOSE` uyarısı üreten ve mükerrer kayıt açmadan veritabanına `MISSED` işleyen saat bazlı simülasyon motorunu geliştirdim.
- `run_demo_simulation`: Seçilen takviye için belirtilen gün sayısı ve `--adherence` uyum oranıyla `TAKEN` / `MISSED` geçmişi oluşturan, stok tükendiğinde negatif stoğa düşmeden stok yetersizliği günlerini ve uyarılarını raporlayan `DemoSimulationReport` akışını yazdım.

### 3. Durum Analizi, Raporlama ve Uyum İstatistikleri
- `get_inventory_status` ve `check_alerts`: Tahmini kalan gün sayısını, günlük `COMPLETED` / `PENDING` / `OVERDUE` durumlarını ve son alımdan bu yana geçen gün sayısını hesapladım.
- `get_daily_ingredient_summary`, `get_missing_daily_supplements` (küme farkı yaklaşımı), `get_weekly_adherence_report`, `get_adherence_stats` ve `lookup_term` metotlarını tamamladım.
