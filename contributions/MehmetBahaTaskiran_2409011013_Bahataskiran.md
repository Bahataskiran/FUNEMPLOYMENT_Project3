# Bireysel Katkı Raporu

- **Ad Soyad:** Mehmet Baha Taşkıran
- **Öğrenci No:** 2409011013
- **GitHub Kullanıcı Adı:** Bahataskiran
- **Sorumlu Olduğu Modüller:** `database.py`, `models.py`

## Üstlenilen Mimari Sorumluluklar

Projenin kalıcılık (persistence) altyapısını, ilişkisel veritabanı şemasını, veri bütünlüğü kısıtlarını, açık transaction yönetimini ve domain veri modellerini tasarlayıp geliştirdim.

## Yapılan Teknik Geliştirmeler ve Eklenen Bileşenler

### 1. SQLite Bağlantı, `STRICT` Şema ve Transaction Yönetimi (`database.py`)
- `connect(db_path)`: Python 3.12+ `sqlite3.connect(..., autocommit=True)` bağlantı yapılandırmasını, hedef klasör doğrulamasını (`_ensure_parent_dir_exists`) ve her bağlantıda `BEGIN` öncesi `PRAGMA foreign_keys = ON` zorunluluğunu uyguladım.
- `SCHEMA_SQL` & `init_schema(conn)`: `supplements`, `supplement_ingredients` ve `intake_logs` tablolarını `STRICT`, isimli `INTEGER PRIMARY KEY`, `COLLATE NOCASE UNIQUE`, `CHECK` (negatif olmayan stok, pozitif günlük doz, `TAKEN`/`MISSED` durum tutarlılığı) ve `ON DELETE CASCADE` yabancı anahtar kısıtlarıyla oluşturdum.
- Aynı gün aynı takviye için mükerrer `MISSED` kaydını veritabanı düzeyinde engelleyen `idx_unique_missed_per_day` kısmi benzersiz indeksini ve sorgu performans indekslerini tanımladım; eski şemalı veritabanları için güvenli geçiş (migration) mantığını ekledim.
- `transaction(conn)`: `autocommit=True` modunda atomik işlemler için açık SQL `BEGIN` / `COMMIT` / `ROLLBACK` yöneten context manager'ı geliştirdim.
- `backup_database(conn, destination_path)` & `dump_database_sql(conn, output_path)`: Çevrimiçi SQLite yedekleme (`conn.backup`) ve yabancı anahtar uyumlu SQL döküm (`conn.iterdump`) fonksiyonlarını tamamladım.

### 2. Domain Modelleri ve Girdi Doğrulama (`models.py`)
- `Supplement`, `SupplementIngredient`, `IntakeLog`, `Alert`, `SupplementDailyStatus`, `TakeResult`, `SimStepItem`, `DemoSimulationReport` ve `SupplementStats` dataclass yapılarını ve `Outcome` enum'ını oluşturdum.
- `Supplement` üzerinde `is_low_stock` ve `estimated_days_remaining` read-only `@property` özelliklerini ve `__post_init__` içi doğrulama kurallarını yazdım.
- `validate_iso_date`, `validate_iso_datetime`, `validate_schedule_time`, `resolve_reference_datetime`, `parse_ingredients_spec` ve `default_low_stock_threshold` (%10 otomatik kritik stok eşiği) doğrulama yardımcılarını ekledim.
