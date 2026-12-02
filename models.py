"""Domain models, outcomes, and strict date/time/input validation helpers.

Design conventions:
- Dataclasses and encapsulation (validation before state mutation)
- ISO-8601 zero-padded text timestamps (YYYY-MM-DD HH:MM:SS) and dates (YYYY-MM-DD)
- Named Outcome enum so CLI and Flask map results/HTTP status codes cleanly
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import os
from pathlib import Path
import re


ISO_DATETIME_FMT = "%Y-%m-%d %H:%M:%S"
ISO_DATETIME_SHORT_FMT = "%Y-%m-%d %H:%M"
ISO_DATE_FMT = "%Y-%m-%d"
SCHEDULE_TIME_FMT = "%H:%M"
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{2,24}$")


def validate_username(value: str) -> str:
    """Validate single-word username matching ^[a-zA-Z0-9_-]{2,24}$."""
    if not isinstance(value, str):
        raise ValueError(
            "Geçersiz kullanıcı adı. Boşluksuz, 2-24 karakter (harf, rakam, '_' veya '-') olmalıdır."
        )
    if value != value.strip() or not USERNAME_PATTERN.match(value):
        raise ValueError(
            f"Geçersiz kullanıcı adı '{value}'. Boşluksuz, 2-24 karakter (harf, rakam, '_' veya '-') olmalıdır."
        )
    return value


def resolve_user_db_path(username: str, users_dir: str | Path | None = None) -> Path:
    """Return users/<username>.db after validating username and creating users_dir."""
    valid_user = validate_username(username)
    base_dir = Path(users_dir if users_dir is not None else os.environ.get("TRACKER_USERS_DIR", "users"))
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir / f"{valid_user}.db"


def default_low_stock_threshold(stock_qty: int) -> int:
    """Calculate default critical stock threshold as 10% of initial stock."""
    if stock_qty <= 0:
        return 0
    return max(1, round(stock_qty * 0.10))


def now_iso_datetime() -> str:
    """Return current local timestamp in sortable YYYY-MM-DD HH:MM:SS format."""
    return datetime.now().strftime(ISO_DATETIME_FMT)


def now_iso_date() -> str:
    """Return current local date in sortable YYYY-MM-DD format."""
    return datetime.now().strftime(ISO_DATE_FMT)


def validate_iso_datetime(value: str) -> str:
    """Validate YYYY-MM-DD HH:MM or YYYY-MM-DD HH:MM:SS and normalize to 19 chars."""
    if not isinstance(value, str):
        raise ValueError("Tarih/saat değeri metin olmalıdır (YYYY-MM-DD HH:MM).")
    cleaned = value.strip()
    if len(cleaned) == 19:
        try:
            datetime.strptime(cleaned, ISO_DATETIME_FMT)
            return cleaned
        except ValueError as exc:
            raise ValueError(
                f"Geçersiz tarih/saat '{value}'. Beklenen format: YYYY-MM-DD HH:MM veya YYYY-MM-DD HH:MM:SS."
            ) from exc
    if len(cleaned) == 16:
        try:
            dt = datetime.strptime(cleaned, ISO_DATETIME_SHORT_FMT)
            return dt.strftime(ISO_DATETIME_FMT)
        except ValueError as exc:
            raise ValueError(
                f"Geçersiz tarih/saat '{value}'. Beklenen format: YYYY-MM-DD HH:MM veya YYYY-MM-DD HH:MM:SS."
            ) from exc
    raise ValueError(
        f"Geçersiz tarih/saat '{value}'. Beklenen format: YYYY-MM-DD HH:MM veya YYYY-MM-DD HH:MM:SS."
    )


def validate_iso_date(value: str) -> str:
    """Validate strict zero-padded YYYY-MM-DD date string."""
    if not isinstance(value, str):
        raise ValueError("Tarih değeri metin olmalıdır (YYYY-MM-DD).")
    cleaned = value.strip()
    if len(cleaned) != 10:
        raise ValueError(
            f"Geçersiz tarih '{value}'. Beklenen format: YYYY-MM-DD (örn. 2026-11-30)."
        )
    try:
        datetime.strptime(cleaned, ISO_DATE_FMT)
    except ValueError as exc:
        raise ValueError(
            f"Geçersiz tarih '{value}'. Beklenen format: YYYY-MM-DD (örn. 2026-11-30)."
        ) from exc
    return cleaned


def validate_schedule_time(value: str | None) -> str | None:
    """Validate optional daily schedule time in HH:MM format (e.g. '20:00')."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Kullanım saati metin olmalıdır (HH:MM).")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) != 5:
        raise ValueError(
            f"Geçersiz kullanım saati '{value}'. Beklenen format: HH:MM (örn. 20:00)."
        )
    try:
        datetime.strptime(cleaned, SCHEDULE_TIME_FMT)
    except ValueError as exc:
        raise ValueError(
            f"Geçersiz kullanım saati '{value}'. Beklenen format: HH:MM (örn. 20:00)."
        ) from exc
    return cleaned


def resolve_reference_datetime(
    date_str: str | None = None,
    at_str: str | None = None,
    *,
    default_time_for_date: str | None = None,
) -> str:
    """Resolve optional --date / --at simulation flags to YYYY-MM-DD HH:MM:SS."""
    if date_str is not None and at_str is not None:
        raise ValueError(
            "--date ve --at parametreleri aynı anda kullanılamaz; lütfen yalnızca birini belirtin."
        )
    if at_str is not None:
        return validate_iso_datetime(at_str)
    if date_str is not None:
        valid_date = validate_iso_date(date_str)
        time_part = (
            default_time_for_date
            if default_time_for_date is not None
            else datetime.now().strftime("%H:%M:%S")
        )
        return validate_iso_datetime(f"{valid_date} {time_part}")
    return now_iso_datetime()


def parse_ingredients_spec(raw_spec: str) -> list[tuple[str, float, str]]:
    """Parse 'Zinc:30:mg,Vitamin D:1000:IU' into (name, amount, unit) tuples."""
    if not raw_spec or not raw_spec.strip():
        return []

    parsed: dict[str, tuple[str, float, str]] = {}
    for token in raw_spec.split(","):
        part = token.strip()
        if not part:
            continue
        pieces = [p.strip() for p in part.split(":")]
        if len(pieces) != 3:
            raise ValueError(
                f"Geçersiz etken madde formatı '{part}'. 'Ad:Miktar:Birim' kullanın (örn. 'Creatine:5000:mg')."
            )
        ing_name, raw_amount, unit = pieces
        if not ing_name or not unit:
            raise ValueError(f"Etken madde adı ve birimi boş olamaz: '{part}'.")
        try:
            amount = float(raw_amount)
        except ValueError as exc:
            raise ValueError(
                f"'{ing_name}' için geçersiz sayısal miktar: '{raw_amount}'."
            ) from exc
        if amount <= 0:
            raise ValueError(
                f"'{ing_name}' için etken madde miktarı pozitif olmalıdır (girilen: {amount})."
            )
        key = ing_name.casefold()
        if key not in parsed:
            parsed[key] = (ing_name, amount, unit)
    return list(parsed.values())


class Outcome(Enum):
    """Named business outcomes decoupled from UI wording and HTTP status mapping."""

    OK = "ok"
    NOT_FOUND = "not_found"
    INSUFFICIENT_STOCK = "insufficient_stock"
    INVALID_INPUT = "invalid_input"
    ALREADY_EXISTS = "already_exists"


@dataclass
class SupplementIngredient:
    """Active ingredient entry belonging to a supplement (1-to-N)."""

    id: int | None
    supplement_id: int | None
    ingredient_name: str
    amount_per_unit: float
    unit: str

    def __post_init__(self) -> None:
        self.ingredient_name = self.ingredient_name.strip()
        self.unit = self.unit.strip()
        if not self.ingredient_name:
            raise ValueError("Etken madde adı boş olamaz.")
        if not self.unit:
            raise ValueError("Etken madde birimi boş olamaz.")
        if self.amount_per_unit <= 0:
            raise ValueError("Etken madde miktarı pozitif olmalıdır.")


@dataclass
class Supplement:
    """Supplement/medication inventory record."""

    id: int | None
    name: str
    unit: str = "tablet"
    stock_qty: int = 0
    daily_dose: int = 1
    schedule_time: str | None = None
    low_stock_threshold: int = 5
    notes: str | None = None
    ingredients: list[SupplementIngredient] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.name = self.name.strip()
        self.unit = self.unit.strip()
        if not self.name:
            raise ValueError("Takviye adı boş olamaz.")
        if not self.unit:
            raise ValueError("Birim alanı boş olamaz.")
        if not isinstance(self.stock_qty, int) or isinstance(self.stock_qty, bool) or self.stock_qty < 0:
            raise ValueError("Stok miktarı 0 veya pozitif bir tam sayı olmalıdır.")
        if not isinstance(self.daily_dose, int) or isinstance(self.daily_dose, bool) or self.daily_dose <= 0:
            raise ValueError("Günlük doz (daily_dose) pozitif bir tam sayı olmalıdır.")
        if (
            not isinstance(self.low_stock_threshold, int)
            or isinstance(self.low_stock_threshold, bool)
            or self.low_stock_threshold < 0
        ):
            raise ValueError("Kritik stok eşiği 0 veya pozitif bir tam sayı olmalıdır.")
        self.schedule_time = validate_schedule_time(self.schedule_time)
        if self.notes is not None:
            cleaned_notes = self.notes.strip()
            self.notes = cleaned_notes if cleaned_notes else None

    @property
    def is_low_stock(self) -> bool:
        """Read-only view indicating whether stock is at or below threshold."""
        return self.stock_qty <= self.low_stock_threshold

    @property
    def estimated_days_remaining(self) -> float:
        """Estimated days of stock left based on daily_dose."""
        return round(self.stock_qty / self.daily_dose, 1)


@dataclass
class IntakeLog:
    """Single intake event linked to a supplement (status: TAKEN or MISSED)."""

    id: int | None
    supplement_id: int
    dose_qty: int
    taken_at: str
    status: str = "TAKEN"
    note: str | None = None
    supplement_name: str | None = None

    def __post_init__(self) -> None:
        self.status = self.status.strip().upper()
        if self.status not in ("TAKEN", "MISSED"):
            raise ValueError("Kayıt durumu yalnızca 'TAKEN' veya 'MISSED' olabilir.")
        if not isinstance(self.dose_qty, int) or isinstance(self.dose_qty, bool):
            raise ValueError("Doz miktarı tam sayı olmalıdır.")
        if self.status == "TAKEN" and self.dose_qty <= 0:
            raise ValueError("Alınan doz miktarı (TAKEN) pozitif bir tam sayı olmalıdır.")
        if self.status == "MISSED" and self.dose_qty != 0:
            raise ValueError("Kaçırılan doz kaydı (MISSED) için doz miktarı 0 olmalıdır.")
        self.taken_at = validate_iso_datetime(self.taken_at)
        if self.note is not None:
            cleaned = self.note.strip()
            self.note = cleaned if cleaned else None


@dataclass(frozen=True)
class Alert:
    """Informative alert telling the user what happened and what to do next."""

    kind: str  # LOW_STOCK, OUT_OF_STOCK, UPPER_LIMIT, INSUFFICIENT_STOCK, UPCOMING_DOSE, MISSED_DOSE, OVERDUE_DOSE
    message: str
    next_step: str
    supplement_id: int | None = None
    supplement_name: str | None = None

    def format_line(self) -> str:
        return f"ALERT [{self.kind}]: {self.message} Sonraki adım: {self.next_step}"


@dataclass
class SupplementDailyStatus:
    """Computed daily status for one supplement at a simulated or real timestamp."""

    supplement: Supplement
    reference_at: str
    taken_today: int
    remaining_today: int
    estimated_days_remaining: float
    dose_status: str  # "COMPLETED", "PENDING", "OVERDUE"
    last_taken_at: str | None = None
    days_since_last_intake: int | None = None


@dataclass
class TakeResult:
    """Structured result of taking a supplement dose."""

    outcome: Outcome
    message: str
    supplement: Supplement | None = None
    intake_log: IntakeLog | None = None
    alerts: list[Alert] = field(default_factory=list)


@dataclass
class SimStepItem:
    """Evaluation outcome for one supplement during a `sim-step` timestamp check."""

    supplement: Supplement
    reference_at: str
    action: str  # COMPLETED, UPCOMING, MISSED_RECORDED, MISSED_ALREADY_RECORDED, PENDING, UNSCHEDULED
    taken_today: int
    alerts: list[Alert] = field(default_factory=list)


@dataclass
class DemoSimulationReport:
    """Summary statistics produced by `demo-30d` multi-day simulation."""

    supplement_name: str
    unit: str
    daily_dose: int
    start_date: str
    end_date: str
    days_simulated: int
    planned_total_units: int
    taken_days: int
    taken_total_units: int
    missed_days: int
    stockout_days: int
    missed_dates: list[str]
    stockout_dates: list[str]
    adherence_pct: float
    remaining_stock: int
    low_stock_threshold: int
    alerts: list[Alert] = field(default_factory=list)


@dataclass
class SupplementStats:
    """Aggregated TAKEN/MISSED statistics for a supplement (CLI & Flask)."""

    supplement_name: str
    unit: str
    daily_dose: int
    taken_logs: int
    taken_units: int
    missed_days: int
    total_tracked_days: int
    adherence_pct: float
    missed_dates: list[str]
    remaining_stock: int
    estimated_days_remaining: float
