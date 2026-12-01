"""SQLite connection management, STRICT schema setup, migrations, transactions, and backups.

Database architecture rules:
- Python 3.12+ sqlite3.connect(..., autocommit=True)
- PRAGMA foreign_keys = ON executed on every connection BEFORE any BEGIN
- Explicit SQL BEGIN / COMMIT / ROLLBACK (never mixing conn.commit()/rollback())
- STRICT tables with explicit named INTEGER PRIMARY KEY, CHECK, and FOREIGN KEY constraints
- Online backup via conn.backup(dest) and SQL reconstruction export via conn.iterdump()
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS supplements (
    id INTEGER PRIMARY KEY,
    name TEXT COLLATE NOCASE UNIQUE NOT NULL CHECK(length(trim(name)) > 0),
    unit TEXT NOT NULL DEFAULT 'tablet' CHECK(length(trim(unit)) > 0),
    stock_qty INTEGER NOT NULL CHECK(stock_qty >= 0),
    daily_dose INTEGER NOT NULL DEFAULT 1 CHECK(daily_dose > 0),
    schedule_time TEXT CHECK(schedule_time IS NULL OR length(schedule_time) = 5),
    low_stock_threshold INTEGER NOT NULL DEFAULT 5 CHECK(low_stock_threshold >= 0),
    notes TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS supplement_ingredients (
    id INTEGER PRIMARY KEY,
    supplement_id INTEGER NOT NULL,
    ingredient_name TEXT NOT NULL CHECK(length(trim(ingredient_name)) > 0),
    amount_per_unit REAL NOT NULL CHECK(amount_per_unit > 0),
    unit TEXT NOT NULL CHECK(length(trim(unit)) > 0),
    UNIQUE(supplement_id, ingredient_name),
    FOREIGN KEY(supplement_id) REFERENCES supplements(id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS intake_logs (
    id INTEGER PRIMARY KEY,
    supplement_id INTEGER NOT NULL,
    dose_qty INTEGER NOT NULL CHECK(dose_qty >= 0),
    taken_at TEXT NOT NULL CHECK(length(taken_at) = 19),
    status TEXT NOT NULL DEFAULT 'TAKEN' CHECK(status IN ('TAKEN', 'MISSED')),
    note TEXT,
    CHECK((status = 'TAKEN' AND dose_qty > 0) OR (status = 'MISSED' AND dose_qty = 0)),
    FOREIGN KEY(supplement_id) REFERENCES supplements(id) ON DELETE CASCADE
) STRICT;

CREATE INDEX IF NOT EXISTS idx_supplement_ingredients_name
    ON supplement_ingredients(ingredient_name);

CREATE INDEX IF NOT EXISTS idx_intake_logs_supplement_taken_at
    ON intake_logs(supplement_id, taken_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_missed_per_day
    ON intake_logs(supplement_id, substr(taken_at, 1, 10))
    WHERE status = 'MISSED';
"""


def _ensure_parent_dir_exists(file_path: str | Path) -> Path:
    """Verify the target parent directory exists before opening or writing files."""
    path = Path(file_path)
    parent = path.parent
    if str(parent) not in ("", ".") and not parent.exists():
        raise FileNotFoundError(
            f"Hedef klasör bulunamadı: '{parent}'. Lütfen geçerli bir dosya yolu girin."
        )
    if path.exists() and path.is_dir():
        raise IsADirectoryError(
            f"'{path}' bir klasördür; geçerli bir dosya yolu belirtilmelidir."
        )
    return path


def connect(db_path: str | Path = "tracker.db") -> sqlite3.Connection:
    """Open a SQLite connection with autocommit=True and foreign_keys=ON."""
    raw = str(db_path)
    if raw != ":memory:" and not raw.startswith("file:"):
        _ensure_parent_dir_exists(raw)

    conn = sqlite3.connect(raw, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create empty STRICT tables and indexes; safely migrate older schemas if needed."""
    conn.executescript(SCHEMA_SQL)
    conn.execute("PRAGMA foreign_keys = ON")

    # Migrate supplements table if opened from an earlier version
    supp_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(supplements)").fetchall()
    }
    if "daily_dose" not in supp_cols:
        conn.execute(
            "ALTER TABLE supplements ADD COLUMN daily_dose INTEGER NOT NULL DEFAULT 1 CHECK(daily_dose > 0)"
        )
    if "schedule_time" not in supp_cols:
        conn.execute(
            "ALTER TABLE supplements ADD COLUMN schedule_time TEXT CHECK(schedule_time IS NULL OR length(schedule_time) = 5)"
        )

    # Migrate intake_logs table if opened from an earlier version without `status`
    log_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(intake_logs)").fetchall()
    }
    if "status" not in log_cols:
        with transaction(conn):
            conn.execute("ALTER TABLE intake_logs RENAME TO _intake_logs_legacy")
            conn.execute(
                """
                CREATE TABLE intake_logs (
                    id INTEGER PRIMARY KEY,
                    supplement_id INTEGER NOT NULL,
                    dose_qty INTEGER NOT NULL CHECK(dose_qty >= 0),
                    taken_at TEXT NOT NULL CHECK(length(taken_at) = 19),
                    status TEXT NOT NULL DEFAULT 'TAKEN' CHECK(status IN ('TAKEN', 'MISSED')),
                    note TEXT,
                    CHECK((status = 'TAKEN' AND dose_qty > 0) OR (status = 'MISSED' AND dose_qty = 0)),
                    FOREIGN KEY(supplement_id) REFERENCES supplements(id) ON DELETE CASCADE
                ) STRICT
                """
            )
            conn.execute(
                """
                INSERT INTO intake_logs (id, supplement_id, dose_qty, taken_at, status, note)
                SELECT id, supplement_id, dose_qty, taken_at, 'TAKEN', note
                FROM _intake_logs_legacy
                """
            )
            conn.execute("DROP TABLE _intake_logs_legacy")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_intake_logs_supplement_taken_at ON intake_logs(supplement_id, taken_at)"
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_missed_per_day
                ON intake_logs(supplement_id, substr(taken_at, 1, 10))
                WHERE status = 'MISSED'
            """
        )


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit SQL BEGIN / COMMIT / ROLLBACK block for autocommit=True connections."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


def _get_main_db_file(conn: sqlite3.Connection) -> Path | None:
    """Return resolved Path of the active main SQLite file, or None for :memory:."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main" and row[2]:
            return Path(row[2]).resolve()
    return None


def backup_database(conn: sqlite3.Connection, destination_path: str | Path) -> Path:
    """Create a consistent online backup using SQLite's source.backup(destination)."""
    dest_path = _ensure_parent_dir_exists(destination_path)
    main_file = _get_main_db_file(conn)
    if main_file is not None and main_file == dest_path.resolve():
        raise ValueError(
            "Yedek hedefi aktif veritabanı dosyasıyla aynı olamaz; farklı bir dosya yolu belirtin."
        )
    dest_conn = connect(dest_path)
    try:
        conn.backup(dest_conn)
    finally:
        dest_conn.close()
    return dest_path


def dump_database_sql(conn: sqlite3.Connection, output_path: str | Path) -> Path:
    """Serialize schema and committed records into a readable SQL reconstruction script."""
    out_path = _ensure_parent_dir_exists(output_path)
    main_file = _get_main_db_file(conn)
    if main_file is not None and main_file == out_path.resolve():
        raise ValueError(
            "SQL döküm hedefi aktif veritabanı dosyasıyla aynı olamaz; farklı bir dosya yolu belirtin."
        )
    with out_path.open("w", encoding="utf-8") as handle:
        handle.write("PRAGMA foreign_keys=OFF;\n")
        for statement in conn.iterdump():
            handle.write(statement + "\n")
        handle.write("PRAGMA foreign_keys=ON;\n")
    return out_path
