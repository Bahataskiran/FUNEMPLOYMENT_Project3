# Supplement & Med Tracker

A Python 3.12+ and SQLite local database application built with a clean layered architecture (`Repository + Service + CLI / Flask Web`), featuring dynamic inventory management, simple multi-user workspaces, hour-based and 30-day adherence simulations, and interactive `ntfy.sh` push notifications.

## Project Structure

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

## Module Overview

| File | Responsibility |
| --- | --- |
| `models.py` | `@dataclass` domain models (`Supplement`, `SupplementIngredient`, `IntakeLog` [`TAKEN`/`MISSED`], `Alert`, `SimStepItem`, `DemoSimulationReport`, `SupplementStats`), `Outcome` enum, strict date/time/input validators, and single-word username validation (`^[a-zA-Z0-9_-]{2,24}$`). |
| `database.py` | `sqlite3.connect(..., autocommit=True)`, `PRAGMA foreign_keys = ON`, 3 `STRICT` tables (`supplements`, `supplement_ingredients`, `intake_logs`), partial unique index preventing duplicate `MISSED` entries per day, explicit SQL `BEGIN`/`COMMIT`/`ROLLBACK` transaction management, online `conn.backup`, and `conn.iterdump`. |
| `repository.py` | `SupplementRepository(ABC)` contract, parameterized SQLite CRUD/JOIN implementation (`SqliteSupplementRepository`), and database-free unit test repository (`InMemorySupplementRepository`). |
| `service.py` | Shared business logic consumed identically by CLI and Flask: dynamic inventory CRUD, stock/upper-limit (UL) rules, hour-based `sim-step`, 30-day `demo-30d` simulation, daily/weekly adherence reports, and quick-action skip/restock helpers. |
| `notifier.py` | Polymorphic `Notice(ABC)` alert channels: `ConsoleNotice` and `NtfyNotice` with interactive `ntfy.sh` `Actions` HTTP buttons, per-user topics (`funemployment-<username>`), LAN IP auto-detection, and automatic crash-free fallback to `ConsoleNotice`. |
| `cli.py` | Strictly `argparse`-driven CLI (zero `input()` menus), zero-traceback error handling, supporting both `--db <path>` and multi-user `--user <username>`. |
| `web.py` | Flask web dashboard, simple multi-user sign-in (`/login`, `/logout`), JSON API, and interactive `ntfy.sh` webhook endpoints (`/api/ntfy/take`, `/api/ntfy/snooze`, `/api/ntfy/skip`, `/api/ntfy/restock`). |
| `test/test_tracker.py` | Comprehensive unit and integration test suite covering InMemory + SQLite business rules, `STRICT`/FK/`ROLLBACK`, `sim-step`, `demo-30d`, backups, `ntfy.sh` interactive buttons & offline fallback, multi-user login/CLI `--user`, webhooks, and zero-traceback guarantees. |

## Installation

Install the required dependencies (`Flask`, `requests`):

```powershell
pip install -r requirements.txt
```

## Simple Multi-User Support (Web & CLI)

Each user gets an isolated SQLite database at `users/<username>.db` (automatically created with `init_schema()` on first sign-in and excluded from Git via `.gitignore`).

> **Note:** User authentication is intentionally **over-simplified for now** (single-word username without spaces matching `^[a-zA-Z0-9_-]{2,24}$`; no password required).

- **Flask Web UI:** Open `http://127.0.0.1:5000` (redirects to `/login`), enter a single-word username, and use the **Switch User / Logout** button in the top bar to change accounts at any time.
- **Per-User Notification Topic:** Unless overridden by `NTFY_TOPIC`, notifications are automatically routed to `funemployment-<username>`.
- **CLI `--user` Option:** Use `--user <username>` instead of `--db` to target `users/<username>.db`:

```powershell
python cli.py --user alice init
python cli.py --user alice add Creatine --stock 150 --unit gram --dose 5 --time 20:00
python cli.py --user alice status
```

## CLI Usage

### 1. Clean Database & Dynamic Inventory Management

`init` initializes completely empty `STRICT` tables with `PRAGMA foreign_keys = ON`:

```powershell
# Create an empty database
python cli.py --db tracker.db init

# Add a new supplement (if --threshold is omitted, 10% of initial stock is calculated automatically)
python cli.py --db tracker.db add Creatine --stock 150 --unit gram --dose 5 --time 20:00 --ingredients "Creatine:1000:mg"

# Restock an existing supplement
python cli.py --db tracker.db restock Creatine 150

# Update daily dose, schedule time, or low-stock threshold
python cli.py --db tracker.db update Creatine --dose 5 --time 20:00

# Delete a supplement and all linked logs/ingredients in a single transaction
python cli.py --db tracker.db remove Creatine
```

### 2. Hour-Based Time Simulation (`sim-step` & `take`)

For a supplement scheduled at `20:00`:

```powershell
# 1) 1 hour before schedule -> UPCOMING_DOSE alert (with interactive ntfy action buttons)
python cli.py --db tracker.db sim-step --at "2026-11-30 19:00"

# 2) Take the dose -> atomically deducts daily dose (5) and logs TAKEN
python cli.py --db tracker.db take Creatine --at "2026-11-30 19:30"

# 3) After schedule passes without taking -> MISSED_DOSE alert + idempotent MISSED record
python cli.py --db tracker.db sim-step --at "2026-12-01 21:00"
```

### 3. Single-Command 30-Day Simulation & Statistics (`demo-30d`)

```powershell
python cli.py --db tracker.db demo-30d --supplement Creatine --days 30 --adherence 0.8
```

Optional flags: `--start-date YYYY-MM-DD`, `--seed 42` (for deterministic, reproducible runs).

Prints planned doses, `TAKEN` days/units, `MISSED` days/dates, adherence percentage (`%`), remaining stock, and triggered stock alerts. All generated logs and statistics are immediately visible in the Flask web UI.

### 4. Status, Lookup, Reports & Backups

```powershell
python cli.py --db tracker.db status --date 2026-12-01
python cli.py --db tracker.db check --date 2026-12-01
python cli.py --db tracker.db lookup Creatine
python cli.py --db tracker.db report --date 2026-11-30
python cli.py --db tracker.db report --date 2026-11-30 --weekly
python cli.py --db tracker.db backup tracker-backup.db
python cli.py --db tracker.db backup tracker-dump.sql --sql
```

## Interactive `ntfy.sh` Push Notifications & Action Buttons

Alerts triggered by `take`, `sim-step`, `demo-30d`, and `check` are delivered via `NtfyNotice` (`ntfy.sh`). On any network error, timeout (5s), or HTTP 4xx/5xx error, delivery gracefully falls back to `ConsoleNotice` with zero tracebacks.

### Environment Variables

```powershell
$env:NTFY_TOPIC             = "funemployment-supplement-alert" # Optional; defaults to funemployment-<username> when user is set
$env:NTFY_SERVER            = "https://ntfy.sh"                # Optional; defaults to https://ntfy.sh
$env:NTFY_CALLBACK_BASE_URL = "http://192.168.1.50:5000"       # Optional; auto-detects local LAN IP on port 5000 if unset
```

### Actionable Push Buttons (`Actions` HTTP Header)

When a notification is sent, `NtfyNotice.build_headers(alert)` attaches interactive HTTP POST action buttons targeting the Flask server:

- **`UPCOMING_DOSE` (3 buttons):**
  - **`Aldım`** -> `POST <base_url>/api/ntfy/take` (records daily dose and deducts stock atomically)
  - **`Daha Sonra Haber Ver`** -> `POST <base_url>/api/ntfy/snooze` (snoozes reminder by 15 minutes and schedules a delayed `ntfy.sh` reminder)
  - **`Almayacağım`** -> `POST <base_url>/api/ntfy/skip` (marks today's dose as `MISSED` without modifying stock)
- **`LOW_STOCK` and `OUT_OF_STOCK` (1 button):**
  - **`Stok Ekle (+<qty>)`** -> `POST <base_url>/api/ntfy/restock` (restocks by `max(daily_dose * 10, low_stock_threshold * 2)` via `service.restock_supplement`)

Subscribe to your topic in the mobile `ntfy` app (or browser at `https://ntfy.sh/<topic>`) while `python web.py` is running on the same local network to tap the buttons directly from your phone.

## Flask Web Interface

```powershell
python web.py
```

The server listens on `http://0.0.0.0:5000` (accessible locally at `http://127.0.0.1:5000` and from mobile devices on your LAN at `http://<your-lan-ip>:5000`):
- Simple single-word user sign-in (`/login`) and **Switch User / Logout** top bar,
- Dynamic **Add Supplement** form with automatic 10% low-stock threshold calculation,
- Inline **Take**, **+ Restock**, and **Delete** controls per supplement,
- **Adherence Statistics** (`TAKEN`/`MISSED`, adherence `%`, missed dates) and **Recent Intake History (Last 50)**,
- JSON API endpoints: `GET /api/supplements`, `GET /api/stats`, `GET /supplements/<name>`, `DELETE /api/supplements/<name>`, `GET /api/lookup/<term>`, `GET /api/check?date=YYYY-MM-DD`, plus the 4 interactive `ntfy.sh` webhooks (`POST /api/ntfy/take`, `/api/ntfy/snooze`, `/api/ntfy/skip`, `/api/ntfy/restock`).

## Running Tests

```powershell
python -m unittest discover test -v
```
