# Bireysel Katkı Raporu

- **Ad Soyad:** Mehmet Ali Saray
- **Öğrenci No:** 2509011054
- **GitHub Kullanıcı Adı:** MehmetAliS480
- **Sorumlu Olduğu Modüller:** `cli.py`, `test/test_tracker.py`

## Üstlenilen Mimari Sorumluluklar

Tamamen `argparse` tabanlı (etkileşimli `input()` döngüsü içermeyen), sıfır-traceback garantili komut satırı arayüzünü ve tüm katmanları kapsayan otomatik birim/entegrasyon test paketini geliştirdim.

## Yapılan Teknik Geliştirmeler ve Eklenen Bileşenler

### 1. Komut Satırı Arayüzü ve Katı Hata Yakalama (`cli.py`)
- `StrictArgumentParser`, `_parse_positive_int`, `_parse_non_negative_int`, `_parse_adherence_float`: Negatif/sıfır sayı, metin yerine sayı, geçersiz uyum oranı (`0.0`–`1.0` dışı) ve hatalı parametrelerde Python traceback basmadan anlaşılır Türkçe hata mesajı ve `exit code 1` döndüren doğrulama yapısını kurdum.
- `build_parser()` & `_run_command()`: `init`, `add` (`--dose`/`--daily-dose`, otomatik `%10` `--threshold`), `remove`/`delete`, `restock`, `update`, `take`, `sim-step`, `demo-30d`, `status`, `check`, `lookup`, `report [--weekly]` ve `backup [--sql]` alt komutlarını eksiksiz bağladım.
- `main()`: `KeyboardInterrupt` (`Ctrl+C`), `ValueError`, `FileNotFoundError`/`OSError` ve `sqlite3.Error` dahil tüm istisnaları yakalayan merkezi güvenli çıkış katmanını oluşturdum.

### 2. Kapsamlı Birim ve Entegrasyon Testleri (`test/test_tracker.py`)
- `SharedServiceRulesMixin`, `TestInMemoryRepositoryService`, `TestSqliteRepositoryService`: Aynı iş kurallarını hem bellek içi depo hem de `:memory:` SQLite üzerinde doğrulayan testleri yazdım (dinamik CRUD, `sim-step` 19:00/19:30/21:00/21:30 akışı, `demo-30d` yeterli ve yetersiz stok senaryoları, üst limit uyarısı, günlük/haftalık raporlar).
- `TestSqliteConstraintsBackupsAndTransactions`: `STRICT` tip reddi, `PRAGMA foreign_keys = ON` doğrulaması, kısmi benzersiz `MISSED` indeksi, açık `ROLLBACK` atomikliği ve `conn.backup` / `conn.iterdump` geri yükleme testlerini ekledim.
- `TestPolymorphicNotices`, `TestCliRigorSimStepAndDemo30d`, `TestFlaskWebLayer`: `NtfyNotice` push başlık/URL doğrulaması ve çevrimdışı `ConsoleNotice` fallback testlerini, hatalı CLI girdilerinde sıfır-traceback doğrulamasını ve Flask uç noktalarının HTTP durum/istatistik testlerini tamamladım.
