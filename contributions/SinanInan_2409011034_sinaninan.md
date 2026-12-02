# Bireysel Katkı Raporu

- **Ad Soyad:** Sinan İnan
- **Öğrenci No:** 2409011034
- **GitHub Kullanıcı Adı:** sinaninan
- **Sorumlu Olduğu Modüller:** `notifier.py`, `web.py`, `README.md`, `requirements.txt`, `.gitignore`

## Üstlenilen Mimari Sorumluluklar

Polimorfik bildirim kanalı mimarisini, `ntfy.sh` push bildirim entegrasyonunu, ortak servis katmanını kullanan dinamik Flask web arayüzünü ve projenin kurulum/kullanım dokümantasyonu ile paketleme dosyalarını geliştirdim.

## Yapılan Teknik Geliştirmeler ve Eklenen Bileşenler

### 1. Polimorfik Bildirim Sistemi ve `ntfy.sh` Push Entegrasyonu (`notifier.py`)
- `Notice(ABC)` soyut taban sınıfı (`clean(text)` ve `@abstractmethod send(alert) -> str`) ile Liskov Yerine Geçebilirlik Prensibine uygun bildirim sözleşmesini kurdum.
- `ConsoleNotice(Notice)`: Herhangi bir metin akışına (`sys.stdout` veya testlerde `StringIO`) yazan konsol bildirim kanalını geliştirdim.
- `NtfyNotice(Notice)`: `requests.post` kullanarak `NTFY_TOPIC` (varsayılan: `funemployment-supplement-alert`) ve isteğe bağlı `NTFY_SERVER` (varsayılan: `https://ntfy.sh`) ortam değişkenleriyle `Title` ve `Priority` başlıkları altında gerçek push bildirimi gönderen sınıfı yazdım. Ağ hatası (`requests.RequestException`), zaman aşımı (`timeout=5`) veya HTTP 4xx/5xx durumunda çökmeden otomatik `ConsoleNotice` fallback'ine geçişi sağladım.
- `build_notifier()` & `build_notice_channels()`: Varsayılan olarak `NtfyNotice` (otomatik `ConsoleNotice` fallback'li) döndüren fabrika fonksiyonlarını ekledim.

### 2. Dinamik Flask Web Arayüzü ve JSON API (`web.py`)
- `create_app(db_path)`: `flask.g` ve `teardown_appcontext` ile istek başına güvenli SQLite bağlantısı yöneten, `SupplementService` ile birebir aynı iş kurallarını paylaşan uygulama fabrikasını geliştirdim.
- Dashboard arayüzü (`GET /`): Seçmeli birim (`<select>`) ve 30 dakikalık kullanım saati (`<select>`) alanları ile başlangıç stoğunun `%10`'unu dinamik hesaplayan (ve elle düzenlenebilen) yeni takviye ekleme formunu, her satır için **Aldım**, **+ Stok Ekle** ve **Sil** işlemlerini, **Kullanım İstatistikleri (`TAKEN`/`MISSED` & Uyum `%`)** tablosunu ve son 50 kayıtlık geçmiş görünümünü tasarladım.
- REST/JSON uçları: `POST /add`, `POST /take`, `POST /restock`, `POST /remove`, `DELETE /api/supplements/<name>`, `GET /supplements/<name>`, `GET /api/supplements`, `GET /api/stats`, `GET /api/check` ve `GET /api/lookup/<term>` rotalarını `OUTCOME_HTTP_STATUS` (`200`/`201`/`400`/`404`/`409`) eşlemesiyle tamamladım.

### 3. Proje Paketleme ve Dokümantasyon
- `requirements.txt`, `.gitignore` ve tüm kurulum/CLI/Web komutlarını kapsayan güncel `README.md` dokümantasyonunu hazırladım.
