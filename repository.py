"""Repository layer isolating SQLite CRUD, JOINs, TAKEN/MISSED logs, and atomic transactions.

Uses the Repository Pattern to decouple storage from business rules:
- Business logic depends on the SupplementRepository contract, not raw SQL.
- Lookup methods return model objects or None (never KeyError on missing ID/name).
- Includes both SqliteSupplementRepository (real DB) and
  InMemorySupplementRepository (fast, database-free testing).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
import sqlite3
from typing import Any

from database import transaction
from models import IntakeLog, Supplement, SupplementIngredient


UNSET: Any = object()


class SupplementRepository(ABC):
    """Storage contract consumed by SupplementService."""

    @abstractmethod
    def add_supplement_with_ingredients(
        self,
        supplement: Supplement,
        ingredients: list[SupplementIngredient],
    ) -> Supplement:
        """Atomically insert a supplement and its active ingredients."""

    @abstractmethod
    def get_supplement_by_id(self, supplement_id: int) -> Supplement | None:
        """Return a Supplement (with ingredients) or None if not found."""

    @abstractmethod
    def get_supplement_by_name(self, name: str) -> Supplement | None:
        """Return a Supplement by name (case-insensitive) or None if not found."""

    @abstractmethod
    def list_supplements(self) -> list[Supplement]:
        """Return all supplements ordered by id, including their ingredients."""

    @abstractmethod
    def update_stock(self, supplement_id: int, delta: int) -> Supplement | None:
        """Adjust stock_qty by delta and return updated record."""

    @abstractmethod
    def update_supplement_fields(
        self,
        supplement_id: int,
        *,
        daily_dose: int | Any = UNSET,
        schedule_time: str | None | Any = UNSET,
        low_stock_threshold: int | Any = UNSET,
        unit: str | Any = UNSET,
        notes: str | None | Any = UNSET,
    ) -> Supplement | None:
        """Update editable properties of an existing supplement inside a transaction."""

    @abstractmethod
    def delete_supplement(self, supplement_id: int) -> bool:
        """Atomically delete a supplement and all linked logs/ingredients."""

    @abstractmethod
    def record_intake_and_deduct_stock(
        self,
        supplement_id: int,
        dose_qty: int,
        taken_at: str,
        note: str | None = None,
    ) -> tuple[Supplement, IntakeLog] | None:
        """Atomically deduct stock and insert a TAKEN intake_log inside one transaction."""

    @abstractmethod
    def record_missed_dose(
        self,
        supplement_id: int,
        missed_at: str,
        note: str | None = None,
    ) -> tuple[IntakeLog, bool] | None:
        """Insert a MISSED intake_log for that date if not already recorded.

        Returns (log, created) where created=False if a MISSED row already exists
        for (supplement_id, YYYY-MM-DD), or None if the supplement does not exist.
        """

    @abstractmethod
    def list_intake_logs(
        self,
        supplement_id: int | None = None,
        limit: int = 20,
    ) -> list[IntakeLog]:
        """Return recent intake logs (TAKEN and MISSED) ordered newest first."""

    @abstractmethod
    def list_all_logs(
        self,
        supplement_id: int | None = None,
    ) -> list[IntakeLog]:
        """Return all intake logs ordered chronologically (oldest first)."""

    @abstractmethod
    def list_intake_logs_in_date_range(
        self,
        start_date: str,
        end_date: str,
    ) -> list[IntakeLog]:
        """Return all intake logs between start_date and end_date (YYYY-MM-DD inclusive)."""

    @abstractmethod
    def get_daily_dose_totals(self, target_date: str) -> dict[int, int]:
        """Return {supplement_id: total_TAKEN_dose_qty} logged on YYYY-MM-DD."""

    @abstractmethod
    def get_last_intake_timestamps(self, up_to: str | None = None) -> dict[int, str]:
        """Return {supplement_id: most_recent_TAKEN_timestamp} up to optional timestamp."""

    @abstractmethod
    def get_daily_ingredient_totals(self, target_date: str) -> dict[tuple[str, str], float]:
        """Return {(ingredient_name_lower, unit_lower): total_TAKEN_amount} for YYYY-MM-DD."""

    @abstractmethod
    def find_supplements_by_ingredient(self, ingredient_name: str) -> list[tuple[str, float, str]]:
        """Bidirectional lookup returning supplements that contain the given ingredient."""


class SqliteSupplementRepository(SupplementRepository):
    """SQLite implementation using parameterized queries and explicit transactions."""

    _SELECT_SUPP_COLS = (
        "id, name, unit, stock_qty, daily_dose, schedule_time, low_stock_threshold, notes"
    )

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _fetch_ingredients(self, supplement_id: int) -> list[SupplementIngredient]:
        rows = self._conn.execute(
            """
            SELECT id, supplement_id, ingredient_name, amount_per_unit, unit
            FROM supplement_ingredients
            WHERE supplement_id = ?
            ORDER BY ingredient_name ASC, id ASC
            """,
            (supplement_id,),
        ).fetchall()
        return [SupplementIngredient(*row) for row in rows]

    def _row_to_supplement(self, row: tuple) -> Supplement:
        supp = Supplement(
            id=row[0],
            name=row[1],
            unit=row[2],
            stock_qty=row[3],
            daily_dose=row[4],
            schedule_time=row[5],
            low_stock_threshold=row[6],
            notes=row[7],
        )
        supp.ingredients = self._fetch_ingredients(row[0])
        return supp

    def _row_to_log(self, row: tuple) -> IntakeLog:
        return IntakeLog(
            id=row[0],
            supplement_id=row[1],
            dose_qty=row[2],
            taken_at=row[3],
            status=row[4],
            note=row[5],
            supplement_name=row[6],
        )

    def add_supplement_with_ingredients(
        self,
        supplement: Supplement,
        ingredients: list[SupplementIngredient],
    ) -> Supplement:
        """Atomically insert a parent supplement and its active ingredient records."""
        with transaction(self._conn):
            cur = self._conn.execute(
                """
                INSERT INTO supplements
                    (name, unit, stock_qty, daily_dose, schedule_time, low_stock_threshold, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    supplement.name,
                    supplement.unit,
                    supplement.stock_qty,
                    supplement.daily_dose,
                    supplement.schedule_time,
                    supplement.low_stock_threshold,
                    supplement.notes,
                ),
            )
            supplement_id = cur.lastrowid
            assert supplement_id is not None

            if ingredients:
                self._conn.executemany(
                    """
                    INSERT INTO supplement_ingredients
                        (supplement_id, ingredient_name, amount_per_unit, unit)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (
                            supplement_id,
                            ing.ingredient_name,
                            ing.amount_per_unit,
                            ing.unit,
                        )
                        for ing in ingredients
                    ],
                )

        created = self.get_supplement_by_id(supplement_id)
        assert created is not None
        return created

    def get_supplement_by_id(self, supplement_id: int) -> Supplement | None:
        row = self._conn.execute(
            f"SELECT {self._SELECT_SUPP_COLS} FROM supplements WHERE id = ?",
            (supplement_id,),
        ).fetchone()
        return self._row_to_supplement(row) if row is not None else None

    def get_supplement_by_name(self, name: str) -> Supplement | None:
        row = self._conn.execute(
            f"SELECT {self._SELECT_SUPP_COLS} FROM supplements WHERE lower(name) = lower(?)",
            (name.strip(),),
        ).fetchone()
        return self._row_to_supplement(row) if row is not None else None

    def list_supplements(self) -> list[Supplement]:
        rows = self._conn.execute(
            f"SELECT {self._SELECT_SUPP_COLS} FROM supplements ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_supplement(row) for row in rows]

    def update_stock(self, supplement_id: int, delta: int) -> Supplement | None:
        with transaction(self._conn):
            cur = self._conn.execute(
                """
                UPDATE supplements
                SET stock_qty = stock_qty + ?
                WHERE id = ? AND stock_qty + ? >= 0
                """,
                (delta, supplement_id, delta),
            )
            if cur.rowcount == 0:
                return None
        return self.get_supplement_by_id(supplement_id)

    def update_supplement_fields(
        self,
        supplement_id: int,
        *,
        daily_dose: int | Any = UNSET,
        schedule_time: str | None | Any = UNSET,
        low_stock_threshold: int | Any = UNSET,
        unit: str | Any = UNSET,
        notes: str | None | Any = UNSET,
    ) -> Supplement | None:
        assignments: list[str] = []
        params: list[Any] = []

        if daily_dose is not UNSET:
            assignments.append("daily_dose = ?")
            params.append(daily_dose)
        if schedule_time is not UNSET:
            assignments.append("schedule_time = ?")
            params.append(schedule_time)
        if low_stock_threshold is not UNSET:
            assignments.append("low_stock_threshold = ?")
            params.append(low_stock_threshold)
        if unit is not UNSET:
            assignments.append("unit = ?")
            params.append(unit)
        if notes is not UNSET:
            assignments.append("notes = ?")
            params.append(notes)

        if not assignments:
            return self.get_supplement_by_id(supplement_id)

        params.append(supplement_id)
        sql = f"UPDATE supplements SET {', '.join(assignments)} WHERE id = ?"
        with transaction(self._conn):
            cur = self._conn.execute(sql, tuple(params))
            if cur.rowcount == 0:
                return None
        return self.get_supplement_by_id(supplement_id)

    def delete_supplement(self, supplement_id: int) -> bool:
        """Delete child logs & ingredients and the supplement inside ONE transaction."""
        with transaction(self._conn):
            self._conn.execute(
                "DELETE FROM intake_logs WHERE supplement_id = ?",
                (supplement_id,),
            )
            self._conn.execute(
                "DELETE FROM supplement_ingredients WHERE supplement_id = ?",
                (supplement_id,),
            )
            cur = self._conn.execute(
                "DELETE FROM supplements WHERE id = ?",
                (supplement_id,),
            )
            return cur.rowcount > 0

    def record_intake_and_deduct_stock(
        self,
        supplement_id: int,
        dose_qty: int,
        taken_at: str,
        note: str | None = None,
    ) -> tuple[Supplement, IntakeLog] | None:
        """Conditional stock deduction + TAKEN intake log in ONE explicit SQL transaction."""
        with transaction(self._conn):
            updated = self._conn.execute(
                """
                UPDATE supplements
                SET stock_qty = stock_qty - ?
                WHERE id = ? AND stock_qty >= ?
                """,
                (dose_qty, supplement_id, dose_qty),
            )
            if updated.rowcount == 0:
                self._conn.execute("ROLLBACK")
                return None

            log_cur = self._conn.execute(
                """
                INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status, note)
                VALUES (?, ?, ?, 'TAKEN', ?)
                """,
                (supplement_id, dose_qty, taken_at, note),
            )
            log_id = log_cur.lastrowid

        supp = self.get_supplement_by_id(supplement_id)
        assert supp is not None
        created_log = IntakeLog(
            id=log_id,
            supplement_id=supplement_id,
            dose_qty=dose_qty,
            taken_at=taken_at,
            status="TAKEN",
            note=note,
            supplement_name=supp.name,
        )
        return supp, created_log

    def record_missed_dose(
        self,
        supplement_id: int,
        missed_at: str,
        note: str | None = None,
    ) -> tuple[IntakeLog, bool] | None:
        """Atomically record a MISSED log once per supplement per date (no duplicates)."""
        supp = self.get_supplement_by_id(supplement_id)
        if supp is None:
            return None

        target_date = missed_at[:10]
        with transaction(self._conn):
            existing_row = self._conn.execute(
                """
                SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
                FROM intake_logs AS l
                INNER JOIN supplements AS s ON s.id = l.supplement_id
                WHERE l.supplement_id = ?
                  AND l.status = 'MISSED'
                  AND substr(l.taken_at, 1, 10) = ?
                LIMIT 1
                """,
                (supplement_id, target_date),
            ).fetchone()
            if existing_row is not None:
                return self._row_to_log(existing_row), False

            cur = self._conn.execute(
                """
                INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status, note)
                VALUES (?, 0, ?, 'MISSED', ?)
                """,
                (supplement_id, missed_at, note),
            )
            log_id = cur.lastrowid

        created = IntakeLog(
            id=log_id,
            supplement_id=supplement_id,
            dose_qty=0,
            taken_at=missed_at,
            status="MISSED",
            note=note,
            supplement_name=supp.name,
        )
        return created, True

    def list_intake_logs(
        self,
        supplement_id: int | None = None,
        limit: int = 20,
    ) -> list[IntakeLog]:
        if supplement_id is not None:
            rows = self._conn.execute(
                """
                SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
                FROM intake_logs AS l
                INNER JOIN supplements AS s ON s.id = l.supplement_id
                WHERE l.supplement_id = ?
                ORDER BY l.taken_at DESC, l.id DESC
                LIMIT ?
                """,
                (supplement_id, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
                FROM intake_logs AS l
                INNER JOIN supplements AS s ON s.id = l.supplement_id
                ORDER BY l.taken_at DESC, l.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        return [self._row_to_log(row) for row in rows]

    def list_all_logs(
        self,
        supplement_id: int | None = None,
    ) -> list[IntakeLog]:
        if supplement_id is not None:
            rows = self._conn.execute(
                """
                SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
                FROM intake_logs AS l
                INNER JOIN supplements AS s ON s.id = l.supplement_id
                WHERE l.supplement_id = ?
                ORDER BY l.taken_at ASC, l.id ASC
                """,
                (supplement_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
                FROM intake_logs AS l
                INNER JOIN supplements AS s ON s.id = l.supplement_id
                ORDER BY l.taken_at ASC, l.id ASC
                """
            ).fetchall()
        return [self._row_to_log(row) for row in rows]

    def list_intake_logs_in_date_range(
        self,
        start_date: str,
        end_date: str,
    ) -> list[IntakeLog]:
        rows = self._conn.execute(
            """
            SELECT l.id, l.supplement_id, l.dose_qty, l.taken_at, l.status, l.note, s.name
            FROM intake_logs AS l
            INNER JOIN supplements AS s ON s.id = l.supplement_id
            WHERE substr(l.taken_at, 1, 10) >= ? AND substr(l.taken_at, 1, 10) <= ?
            ORDER BY l.taken_at ASC, l.id ASC
            """,
            (start_date, end_date),
        ).fetchall()
        return [self._row_to_log(row) for row in rows]

    def get_daily_dose_totals(self, target_date: str) -> dict[int, int]:
        rows = self._conn.execute(
            """
            SELECT supplement_id, SUM(dose_qty)
            FROM intake_logs
            WHERE status = 'TAKEN' AND taken_at LIKE ?
            GROUP BY supplement_id
            """,
            (f"{target_date}%",),
        ).fetchall()
        return {int(row[0]): int(row[1]) for row in rows}

    def get_last_intake_timestamps(self, up_to: str | None = None) -> dict[int, str]:
        if up_to is not None:
            rows = self._conn.execute(
                """
                SELECT supplement_id, MAX(taken_at)
                FROM intake_logs
                WHERE status = 'TAKEN' AND taken_at <= ?
                GROUP BY supplement_id
                """,
                (up_to,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT supplement_id, MAX(taken_at)
                FROM intake_logs
                WHERE status = 'TAKEN'
                GROUP BY supplement_id
                """
            ).fetchall()
        return {int(row[0]): str(row[1]) for row in rows}

    def get_daily_ingredient_totals(self, target_date: str) -> dict[tuple[str, str], float]:
        """JOIN intake_logs -> supplement_ingredients to sum daily TAKEN active intake."""
        rows = self._conn.execute(
            """
            SELECT lower(si.ingredient_name), lower(si.unit), SUM(l.dose_qty * si.amount_per_unit)
            FROM intake_logs AS l
            INNER JOIN supplement_ingredients AS si
                ON si.supplement_id = l.supplement_id
            WHERE l.status = 'TAKEN' AND l.taken_at LIKE ?
            GROUP BY lower(si.ingredient_name), lower(si.unit)
            ORDER BY lower(si.ingredient_name) ASC
            """,
            (f"{target_date}%",),
        ).fetchall()
        return {(row[0], row[1]): float(row[2]) for row in rows}

    def find_supplements_by_ingredient(self, ingredient_name: str) -> list[tuple[str, float, str]]:
        """Return [(supplement_name, amount_per_unit, unit)] containing ingredient_name."""
        rows = self._conn.execute(
            """
            SELECT s.name, si.amount_per_unit, si.unit
            FROM supplements AS s
            INNER JOIN supplement_ingredients AS si
                ON s.id = si.supplement_id
            WHERE lower(si.ingredient_name) = lower(?)
            ORDER BY s.name ASC
            """,
            (ingredient_name.strip(),),
        ).fetchall()
        return [(row[0], float(row[1]), row[2]) for row in rows]


class InMemorySupplementRepository(SupplementRepository):
    """Pure-Python in-memory repository for laptop/unit testing without SQLite."""

    def __init__(self) -> None:
        self._supplements: dict[int, Supplement] = {}
        self._ingredients: list[SupplementIngredient] = []
        self._logs: list[IntakeLog] = []
        self._next_supp_id = 1
        self._next_ing_id = 1
        self._next_log_id = 1

    def _clone_with_ingredients(self, supp: Supplement) -> Supplement:
        ings = [
            replace(ing)
            for ing in self._ingredients
            if ing.supplement_id == supp.id
        ]
        ings.sort(key=lambda i: (i.ingredient_name, i.id or 0))
        return replace(supp, ingredients=ings)

    def add_supplement_with_ingredients(
        self,
        supplement: Supplement,
        ingredients: list[SupplementIngredient],
    ) -> Supplement:
        if self.get_supplement_by_name(supplement.name) is not None:
            raise sqlite3.IntegrityError(
                f"UNIQUE constraint failed: supplements.name ({supplement.name})"
            )
        supp_id = self._next_supp_id
        self._next_supp_id += 1
        stored = replace(supplement, id=supp_id, ingredients=[])
        self._supplements[supp_id] = stored

        for ing in ingredients:
            ing_id = self._next_ing_id
            self._next_ing_id += 1
            self._ingredients.append(replace(ing, id=ing_id, supplement_id=supp_id))
        return self._clone_with_ingredients(stored)

    def get_supplement_by_id(self, supplement_id: int) -> Supplement | None:
        supp = self._supplements.get(supplement_id)
        return self._clone_with_ingredients(supp) if supp is not None else None

    def get_supplement_by_name(self, name: str) -> Supplement | None:
        target = name.strip().casefold()
        for supp in self._supplements.values():
            if supp.name.casefold() == target:
                return self._clone_with_ingredients(supp)
        return None

    def list_supplements(self) -> list[Supplement]:
        return [
            self._clone_with_ingredients(self._supplements[sid])
            for sid in sorted(self._supplements)
        ]

    def update_stock(self, supplement_id: int, delta: int) -> Supplement | None:
        supp = self._supplements.get(supplement_id)
        if supp is None or supp.stock_qty + delta < 0:
            return None
        supp.stock_qty += delta
        return self._clone_with_ingredients(supp)

    def update_supplement_fields(
        self,
        supplement_id: int,
        *,
        daily_dose: int | Any = UNSET,
        schedule_time: str | None | Any = UNSET,
        low_stock_threshold: int | Any = UNSET,
        unit: str | Any = UNSET,
        notes: str | None | Any = UNSET,
    ) -> Supplement | None:
        supp = self._supplements.get(supplement_id)
        if supp is None:
            return None
        if daily_dose is not UNSET:
            supp.daily_dose = daily_dose
        if schedule_time is not UNSET:
            supp.schedule_time = schedule_time
        if low_stock_threshold is not UNSET:
            supp.low_stock_threshold = low_stock_threshold
        if unit is not UNSET:
            supp.unit = unit
        if notes is not UNSET:
            supp.notes = notes
        return self._clone_with_ingredients(supp)

    def delete_supplement(self, supplement_id: int) -> bool:
        if supplement_id not in self._supplements:
            return False
        del self._supplements[supplement_id]
        self._ingredients = [
            i for i in self._ingredients if i.supplement_id != supplement_id
        ]
        self._logs = [
            log for log in self._logs if log.supplement_id != supplement_id
        ]
        return True

    def record_intake_and_deduct_stock(
        self,
        supplement_id: int,
        dose_qty: int,
        taken_at: str,
        note: str | None = None,
    ) -> tuple[Supplement, IntakeLog] | None:
        supp = self._supplements.get(supplement_id)
        if supp is None or supp.stock_qty < dose_qty:
            return None
        supp.stock_qty -= dose_qty
        log_id = self._next_log_id
        self._next_log_id += 1
        log = IntakeLog(
            id=log_id,
            supplement_id=supplement_id,
            dose_qty=dose_qty,
            taken_at=taken_at,
            status="TAKEN",
            note=note,
            supplement_name=supp.name,
        )
        self._logs.append(log)
        return self._clone_with_ingredients(supp), replace(log)

    def record_missed_dose(
        self,
        supplement_id: int,
        missed_at: str,
        note: str | None = None,
    ) -> tuple[IntakeLog, bool] | None:
        supp = self._supplements.get(supplement_id)
        if supp is None:
            return None
        target_date = missed_at[:10]
        for existing in self._logs:
            if (
                existing.supplement_id == supplement_id
                and existing.status == "MISSED"
                and existing.taken_at.startswith(target_date)
            ):
                return replace(existing), False

        log_id = self._next_log_id
        self._next_log_id += 1
        log = IntakeLog(
            id=log_id,
            supplement_id=supplement_id,
            dose_qty=0,
            taken_at=missed_at,
            status="MISSED",
            note=note,
            supplement_name=supp.name,
        )
        self._logs.append(log)
        return replace(log), True

    def list_intake_logs(
        self,
        supplement_id: int | None = None,
        limit: int = 20,
    ) -> list[IntakeLog]:
        items = [
            replace(log)
            for log in self._logs
            if supplement_id is None or log.supplement_id == supplement_id
        ]
        items.sort(key=lambda x: (x.taken_at, x.id or 0), reverse=True)
        return items[:limit]

    def list_all_logs(
        self,
        supplement_id: int | None = None,
    ) -> list[IntakeLog]:
        items = [
            replace(log)
            for log in self._logs
            if supplement_id is None or log.supplement_id == supplement_id
        ]
        items.sort(key=lambda x: (x.taken_at, x.id or 0))
        return items

    def list_intake_logs_in_date_range(
        self,
        start_date: str,
        end_date: str,
    ) -> list[IntakeLog]:
        items = [
            replace(log)
            for log in self._logs
            if start_date <= log.taken_at[:10] <= end_date
        ]
        items.sort(key=lambda x: (x.taken_at, x.id or 0))
        return items

    def get_daily_dose_totals(self, target_date: str) -> dict[int, int]:
        totals: dict[int, int] = {}
        for log in self._logs:
            if log.status == "TAKEN" and log.taken_at.startswith(target_date):
                totals[log.supplement_id] = totals.get(log.supplement_id, 0) + log.dose_qty
        return totals

    def get_last_intake_timestamps(self, up_to: str | None = None) -> dict[int, str]:
        latest: dict[int, str] = {}
        for log in self._logs:
            if log.status != "TAKEN":
                continue
            if up_to is not None and log.taken_at > up_to:
                continue
            prev = latest.get(log.supplement_id)
            if prev is None or log.taken_at > prev:
                latest[log.supplement_id] = log.taken_at
        return latest

    def get_daily_ingredient_totals(self, target_date: str) -> dict[tuple[str, str], float]:
        totals: dict[tuple[str, str], float] = {}
        for log in self._logs:
            if log.status != "TAKEN" or not log.taken_at.startswith(target_date):
                continue
            for ing in self._ingredients:
                if ing.supplement_id == log.supplement_id:
                    key = (ing.ingredient_name.casefold(), ing.unit.casefold())
                    totals[key] = totals.get(key, 0.0) + (log.dose_qty * ing.amount_per_unit)
        return totals

    def find_supplements_by_ingredient(self, ingredient_name: str) -> list[tuple[str, float, str]]:
        target = ingredient_name.strip().casefold()
        results: list[tuple[str, float, str]] = []
        for ing in self._ingredients:
            if ing.ingredient_name.casefold() == target and ing.supplement_id is not None:
                supp = self._supplements[ing.supplement_id]
                results.append((supp.name, ing.amount_per_unit, ing.unit))
        results.sort(key=lambda item: item[0])
        return results
