# Bireysel Katkı Raporu

- **Ad Soyad:** Muhammet Emin Bakırcı
- **Öğrenci No:** 2409111037
- **GitHub Kullanıcı Adı:** Eminbakircii
- **Sorumlu Olduğu Modül:** `repository.py`

## Üstlenilen Mimari Sorumluluklar

İş mantığı katmanını ham SQL sorgularından tamamen izole eden Repository Pattern soyutlamasını, parametreli SQLite veri erişim katmanını, ilişkisel `JOIN` sorgularını ve veritabanısız birim testler için bellek içi test deposunu geliştirdim.

## Yapılan Teknik Geliştirmeler ve Eklenen Bileşenler

### 1. Repository Sözleşmesi (`SupplementRepository`)
- `SupplementRepository(ABC)` soyut taban sınıfını tanımlayarak servis katmanının depolama detaylarından bağımsız çalışmasını sağladım.
- Bulunamayan kayıtlar için `KeyError` yerine `None` döndüren tutarlı okuma sözleşmesini (`get_supplement_by_id`, `get_supplement_by_name`) ve kısmi güncelleme için `UNSET` sentinel yapısını kurguladım.

### 2. SQLite Veri Erişim Katmanı (`SqliteSupplementRepository`)
- **Atomik Yazma İşlemleri:**
  - `add_supplement_with_ingredients`: Üst kayıt (`supplements`) ve etken madde alt kayıtlarını (`supplement_ingredients`) `lastrowid` üzerinden tek transaction içinde atomik ekledim.
  - `record_intake_and_deduct_stock`: Koşullu `UPDATE supplements SET stock_qty = stock_qty - ? WHERE id = ? AND stock_qty >= ?` ile yetersiz stokta açık `ROLLBACK` yapan ve başarılı durumda `TAKEN` log kaydı ekleyen atomik işlemi yazdım.
  - `record_missed_dose`: Aynı gün için mevcut `MISSED` kaydı olup olmadığını kontrol ederek mükerrer kaydı önleyen atomik kayıt fonksiyonunu geliştirdim.
  - `delete_supplement`: İlişkili `intake_logs` ve `supplement_ingredients` kayıtlarını ana takviyeyle birlikte tek transaction içinde güvenli şekilde silen kontrollü silme akışını ekledim.
  - `update_stock` ve `update_supplement_fields`: Dinamik stok ekleme ve günlük doz/saat/eşik güncelleme sorgularını `?` parametre bağlama ile izole ettim.
- **İlişkisel `JOIN` ve Toplulaştırma Sorguları:**
  - `list_intake_logs`, `list_all_logs` ve `list_intake_logs_in_date_range`: `intake_logs` ile `supplements` tablolarını `INNER JOIN` ile birleştirerek kronolojik geçmiş sorgularını yazdım.
  - `get_daily_ingredient_totals`: `intake_logs` ve `supplement_ingredients` tablolarını `INNER JOIN` + `GROUP BY` ile birleştirerek günlük toplam `TAKEN` etken madde alımını hesapladım.
  - `find_supplements_by_ingredient`: Etken madde adından ilgili takviyelere ulaşan çift yönlü `JOIN` sorgusunu ve `get_daily_dose_totals` / `get_last_intake_timestamps` özet sorgularını geliştirdim.

### 3. Bellek İçi Test Deposu (`InMemorySupplementRepository`)
- Aynı iş kurallarının SQLite bağlantısı olmadan da doğrulanabilmesi için `SupplementRepository` sözleşmesinin tamamını birebir uygulayan saf Python bellek içi deposunu geliştirdim.
