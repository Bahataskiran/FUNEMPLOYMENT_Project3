# Supplement & Med Tracker

Python 3.12+ ve SQLite tabanlı, katmanlı mimariye (Repository + Service + CLI/Flask Web) sahip, dinamik envanter yönetimli, saat/gün simülasyonlu ve `ntfy.sh` push bildirim destekli takviye ve ilaç takip uygulaması.

## Proje Klasör Yapısı

```text
.
├── cli.py
├── database.py
├── models.py
├── notifier.py
├── repository.py
├── service.py
├── web.py
├── requirements.txt
├── README.md
├── .gitignore
├── test/
│   └── test_tracker.py
└── contributions/
    ├── MehmetBahaTaskiran_2409011013_Bahataskiran.md
    ├── MuhammetEminBakirci_2409111037_Eminbakircii.md
    ├── YunusCerkezoglu_2409011003_yunuscerkezoglu.md
    ├── MehmetAliSaray_2509011054_MehmetAliS480.md
    └── SinanInan_2409011034_sinaninan.md
```

## Modül Özeti

| Dosya | Sorumluluk |
| --- | --- |
| `models.py` | `@dataclass` modelleri (`Supplement`, `SupplementIngredient`, `IntakeLog` [`TAKEN`/`MISSED`], `Alert`, `SimStepItem`, `DemoSimulationReport`, `SupplementStats`), `Outcome` enum'ı ve katı tarih/saat/girdi doğrulayıcıları |
| `database.py` | `sqlite3.connect(..., autocommit=True)`, `PRAGMA foreign_keys = ON`, 3 adet `STRICT` tablo (`supplements`, `supplement_ingredients`, `intake_logs`), mükerrer `MISSED` engelleyen kısmi benzersiz indeks, açık SQL `BEGIN`/`COMMIT`/`ROLLBACK` transaction yönetimi, `conn.backup` ve `conn.iterdump` |
| `repository.py` | `SupplementRepository(ABC)` sözleşmesi, parametreli SQLite CRUD/JOIN katmanı (`SqliteSupplementRepository`) ve veritabanısız birim test deposu (`InMemorySupplementRepository`) |
| `service.py` | CLI ve Flask tarafından ortak kullanılan iş mantığı: dinamik envanter CRUD, stok/üst limit (UL) kuralları, saat bazlı `sim-step`, 30 günlük `demo-30d` simülasyonu, günlük/haftalık raporlar ve uyum istatistikleri |
| `notifier.py` | `Notice(ABC)` polimorfik bildirim kanalları: `ConsoleNotice` ve `ntfy.sh` push bildirimi gönderen `NtfyNotice` (ağ/zaman aşımı/HTTP hatasında çökmeden otomatik `ConsoleNotice` fallback'i) |
| `cli.py` | Tamamen `argparse` tabanlı (sıfır `input()`), sıfır-traceback hata yakalamalı CLI |
| `web.py` | Aynı `SupplementService` katmanını paylaşan Flask web arayüzü ve JSON API |
| `test/test_tracker.py` | InMemory + SQLite iş kuralları, `sim-step`, `demo-30d`, `STRICT`/FK/ROLLBACK, yedekleme, `ntfy.sh` fallback, zero-traceback CLI ve Flask testleri |

## Kurulum

Gerekli bağımlılıkları (`Flask`, `requests`) kurun:

```powershell
pip install -r requirements.txt
```

## CLI Kullanımı

### 1. Temiz Veritabanı ve Dinamik Envanter Yönetimi

`init` komutu veritabanını tamamen boş tablolarla (`STRICT` + `PRAGMA foreign_keys = ON`) oluşturur:

```powershell
# Boş veritabanı oluştur
python cli.py --db tracker.db init

# Yeni takviye ekle (--threshold verilmezse başlangıç stoğunun %10'u otomatik hesaplanır)
python cli.py --db tracker.db add Creatine --stock 150 --unit gram --dose 5 --time 20:00 --ingredients "Creatine:1000:mg"

# Mevcut stoğa ekleme yap
python cli.py --db tracker.db restock Creatine 150

# Günlük doz / saat / eşik güncelle
python cli.py --db tracker.db update Creatine --dose 5 --time 20:00

# Takviyeyi ve ilişkili tüm kullanım/içerik kayıtlarını tek transaction içinde sil
python cli.py --db tracker.db remove Creatine
```

### 2. Saat Bazlı Zaman Simülasyonu (`sim-step` & `take`)

Planlanan kullanım saati `20:00` olan bir takviye için:

```powershell
# 1) Planlanan saatten 1 saat önce -> YAKLAŞAN DOZ UYARISI (notifier üzerinden)
python cli.py --db tracker.db sim-step --at "2026-11-30 19:00"

# 2) Kullanıcı dozu alırsa -> günlük doz (5) stoktan düşülür ve TAKEN kaydı işlenir
python cli.py --db tracker.db take Creatine --at "2026-11-30 19:30"

# 3) Doz alınmadan saat geçilirse -> GECİKMİŞ / KAÇIRILAN DOZ UYARISI + tekil MISSED kaydı
python cli.py --db tracker.db sim-step --at "2026-12-01 21:00"
```

### 3. Tek Komutla 30 Günlük Simülasyon ve İstatistik Özeti (`demo-30d`)

```powershell
python cli.py --db tracker.db demo-30d --supplement Creatine --days 30 --adherence 0.8
```

Opsiyonel parametreler: `--start-date YYYY-MM-DD`, `--seed 42` (tekrarlanabilir simülasyon için).

Simülasyon sonunda terminalde toplam planlanan doz, alınan (`TAKEN`) doz sayısı, kaçırılan (`MISSED`) gün sayısı ve tarihleri, uyum yüzdesi (`%`), kalan stok ve kritik stok uyarı özeti yazdırılır; oluşan geçmiş ve istatistikler Flask arayüzünde de anında görüntülenir.

### 4. Durum, Arama, Raporlar ve Yedekleme

```powershell
python cli.py --db tracker.db status --date 2026-12-01
python cli.py --db tracker.db check --date 2026-12-01
python cli.py --db tracker.db lookup Creatine
python cli.py --db tracker.db report --date 2026-11-30
python cli.py --db tracker.db report --date 2026-11-30 --weekly
python cli.py --db tracker.db backup tracker-backup.db
python cli.py --db tracker.db backup tracker-dump.sql --sql
```

### 5. `ntfy.sh` Push Bildirim Yapılandırması (`notifier.py`)

`take`, `sim-step`, `demo-30d` ve `check` komutlarındaki uyarılar `NtfyNotice` üzerinden `ntfy.sh` push bildirimi olarak gönderilir. `NTFY_TOPIC` tanımlı değilse varsayılan `"funemployment-supplement-alert"` kanalı kullanılır (isteğe bağlı `NTFY_SERVER`, varsayılan `"https://ntfy.sh"`). İnternet bağlantısı yoksa, zaman aşımı veya HTTP hatası oluşursa uygulama çökmeden otomatik olarak `ConsoleNotice` üzerinden devam eder:

```powershell
$env:NTFY_TOPIC  = "funemployment-supplement-alert"
$env:NTFY_SERVER = "https://ntfy.sh"
```

Telefonunuzda veya tarayıcıda `https://ntfy.sh/funemployment-supplement-alert` kanalına abone olarak bildirimleri anlık alabilirsiniz.

## Flask Web Arayüzü

```powershell
python web.py
```

`http://127.0.0.1:5000` adresinde:
- Seçmeli birim/saat ve otomatik `%10` kritik stok eşikli **Yeni Takviye Ekle** formu,
- Her takviye satırında **Aldım**, **+ Stok Ekle** ve **Sil** butonları,
- **Kullanım İstatistikleri (`TAKEN`/`MISSED`, Uyum `%`, pas geçilen tarihler)** tablosu ve **Kullanım Geçmişi (Son 50 Kayıt)** yer alır.
- JSON API uçları: `GET /api/supplements`, `GET /api/stats`, `GET /supplements/<name>`, `DELETE /api/supplements/<name>`, `GET /api/lookup/<term>`, `GET /api/check?date=YYYY-MM-DD`.

## Testleri Çalıştırma

```powershell
python -m unittest discover test -v
```
