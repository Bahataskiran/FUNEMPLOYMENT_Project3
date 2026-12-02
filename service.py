"""Business logic layer shared identically by CLI and Flask web routes.

Responsibilities:
- Full dynamic inventory management (add, update, restock, remove) — zero hard-coded items
- Atomic stock deduction + TAKEN intake logging via Repository
- Hour-based time simulation (`run_sim_step`): 1-hour upcoming reminder & post-schedule MISSED logging
- Multi-day automated simulation (`run_demo_simulation` / `demo-30d`) with adherence statistics
- Cross-supplement daily active ingredient Upper Limit (UL) checks
- Daily ingredient summary, missing daily supplements (set difference), weekly & overall adherence stats
- Polymorphic alert dispatch through notifier.Notice channels

NOTE: Upper limit values below are illustrative reference constants for
COE203 coursework demonstration, NOT medical advice.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import random
import sqlite3
from typing import Any

from models import (
    Alert,
    DemoSimulationReport,
    ISO_DATETIME_FMT,
    IntakeLog,
    Outcome,
    SimStepItem,
    Supplement,
    SupplementDailyStatus,
    SupplementIngredient,
    SupplementStats,
    TakeResult,
    now_iso_date,
    now_iso_datetime,
    validate_iso_date,
    validate_iso_datetime,
    validate_schedule_time,
)
from notifier import Notice
from repository import SupplementRepository, UNSET


# Editable reference table: lowercase ingredient name -> (daily_upper_limit, unit)
DAILY_UPPER_LIMITS: dict[str, tuple[float, str]] = {
    "vitamin d": (4000.0, "IU"),
    "vitamin c": (2000.0, "mg"),
    "zinc": (40.0, "mg"),
    "magnesium": (350.0, "mg"),
    "iron": (45.0, "mg"),
    "vitamin b6": (100.0, "mg"),
    "selenium": (400.0, "mcg"),
    "caffeine": (400.0, "mg"),
    "creatine": (10000.0, "mg"),
}


class SupplementService:
    """Core application service decoupled from both SQLite details and UI surfaces."""

    def __init__(
        self,
        repo: SupplementRepository,
        upper_limits: dict[str, tuple[float, str]] | None = None,
        notices: list[Notice] | None = None,
    ) -> None:
        self._repo = repo
        self._upper_limits: dict[str, tuple[float, str]] = (
            {k.casefold(): v for k, v in upper_limits.items()}
            if upper_limits is not None
            else dict(DAILY_UPPER_LIMITS)
        )
        # Per-instance list to avoid shared mutable state across service instances
        self._notices: list[Notice] = list(notices) if notices is not None else []

    @property
    def upper_limits(self) -> dict[str, tuple[float, str]]:
        """Read-only copy of active daily upper limits."""
        return dict(self._upper_limits)

    def dispatch_alerts(
        self,
        alerts: list[Alert],
        channels: list[Notice] | None = None,
    ) -> list[str]:
        """Deliver alerts polymorphically through Notice implementations."""
        active_channels = channels if channels is not None else self._notices
        acks: list[str] = []
        for alert in alerts:
            for channel in active_channels:
                acks.append(channel.send(alert))
        return acks

    # -----------------------------------------------------------------------
    # Dynamic Inventory Management (Add / Update / Restock / Remove)
    # -----------------------------------------------------------------------

    def add_supplement(
        self,
        name: str,
        stock_qty: int,
        unit: str = "tablet",
        daily_dose: int = 1,
        schedule_time: str | None = None,
        low_stock_threshold: int = 5,
        notes: str | None = None,
        ingredients: list[tuple[str, float, str]] | None = None,
    ) -> tuple[Outcome, str, Supplement | None]:
        """Create a supplement and its active ingredients in one atomic transaction."""
        try:
            supp_obj = Supplement(
                id=None,
                name=name,
                unit=unit,
                stock_qty=stock_qty,
                daily_dose=daily_dose,
                schedule_time=schedule_time,
                low_stock_threshold=low_stock_threshold,
                notes=notes,
            )
            ing_objs = [
                SupplementIngredient(
                    id=None,
                    supplement_id=None,
                    ingredient_name=ing_name,
                    amount_per_unit=amount,
                    unit=ing_unit,
                )
                for ing_name, amount, ing_unit in (ingredients or [])
            ]
        except ValueError as exc:
            return Outcome.INVALID_INPUT, str(exc), None

        if self._repo.get_supplement_by_name(supp_obj.name) is not None:
            return (
                Outcome.ALREADY_EXISTS,
                f"'{supp_obj.name}' adlı takviye zaten kayıtlı.",
                None,
            )

        try:
            created = self._repo.add_supplement_with_ingredients(supp_obj, ing_objs)
        except sqlite3.IntegrityError:
            return (
                Outcome.ALREADY_EXISTS,
                f"'{supp_obj.name}' adlı takviye zaten kayıtlı (veya aynı etken madde birden fazla girildi).",
                None,
            )

        sched_text = f", saat: {created.schedule_time}" if created.schedule_time else ""
        return (
            Outcome.OK,
            (
                f"Eklendi: '{created.name}' ({created.stock_qty} {created.unit}, "
                f"günlük doz: {created.daily_dose}, tahmini {created.estimated_days_remaining:g} gün, "
                f"eşik <= {created.low_stock_threshold}{sched_text})."
            ),
            created,
        )

    def restock_supplement(
        self,
        name: str,
        added_qty: int,
    ) -> tuple[Outcome, str, Supplement | None]:
        """Increase stock for an existing supplement (positive integer required)."""
        if not isinstance(added_qty, int) or isinstance(added_qty, bool) or added_qty <= 0:
            return Outcome.INVALID_INPUT, "Stok ekleme miktarı pozitif bir tam sayı olmalıdır.", None

        existing = self._repo.get_supplement_by_name(name)
        if existing is None or existing.id is None:
            return Outcome.NOT_FOUND, f"'{name}' adlı takviye bulunamadı.", None

        updated = self._repo.update_stock(existing.id, added_qty)
        if updated is None:
            return Outcome.NOT_FOUND, f"'{name}' stoğu güncellenemedi.", None

        return (
            Outcome.OK,
            (
                f"Stok güncellendi: '{updated.name}' +{added_qty} {updated.unit} eklendi; "
                f"yeni stok: {updated.stock_qty} {updated.unit} "
                f"(tahmini {updated.estimated_days_remaining:g} gün)."
            ),
            updated,
        )

    def update_supplement(
        self,
        name: str,
        *,
        daily_dose: int | Any = UNSET,
        schedule_time: str | None | Any = UNSET,
        low_stock_threshold: int | Any = UNSET,
        unit: str | Any = UNSET,
        notes: str | None | Any = UNSET,
    ) -> tuple[Outcome, str, Supplement | None]:
        """Update daily dose, schedule time, threshold, unit, or notes of a supplement."""
        existing = self._repo.get_supplement_by_name(name)
        if existing is None or existing.id is None:
            return Outcome.NOT_FOUND, f"'{name}' adlı takviye bulunamadı.", None

        if daily_dose is not UNSET:
            if not isinstance(daily_dose, int) or isinstance(daily_dose, bool) or daily_dose <= 0:
                return Outcome.INVALID_INPUT, "Günlük doz pozitif bir tam sayı olmalıdır.", None

        if low_stock_threshold is not UNSET:
            if (
                not isinstance(low_stock_threshold, int)
                or isinstance(low_stock_threshold, bool)
                or low_stock_threshold < 0
            ):
                return Outcome.INVALID_INPUT, "Kritik stok eşiği 0 veya pozitif bir tam sayı olmalıdır.", None

        if unit is not UNSET:
            if not isinstance(unit, str) or not unit.strip():
                return Outcome.INVALID_INPUT, "Birim alanı boş olamaz.", None
            unit = unit.strip()

        if schedule_time is not UNSET:
            try:
                schedule_time = validate_schedule_time(schedule_time)
            except ValueError as exc:
                return Outcome.INVALID_INPUT, str(exc), None

        if notes is not UNSET and notes is not None:
            cleaned = notes.strip()
            notes = cleaned if cleaned else None

        updated = self._repo.update_supplement_fields(
            existing.id,
            daily_dose=daily_dose,
            schedule_time=schedule_time,
            low_stock_threshold=low_stock_threshold,
            unit=unit,
            notes=notes,
        )
        if updated is None:
            return Outcome.NOT_FOUND, f"'{name}' güncellenemedi.", None

        return (
            Outcome.OK,
            (
                f"Güncellendi: '{updated.name}' (günlük doz: {updated.daily_dose}, "
                f"saat: {updated.schedule_time or '-'}, eşik <= {updated.low_stock_threshold}, "
                f"tahmini {updated.estimated_days_remaining:g} gün)."
            ),
            updated,
        )

    def remove_supplement(self, name: str) -> tuple[Outcome, str]:
        """Permanently delete a supplement and its linked logs/ingredients atomically."""
        existing = self._repo.get_supplement_by_name(name)
        if existing is None or existing.id is None:
            return Outcome.NOT_FOUND, f"'{name}' adlı takviye bulunamadı."

        deleted = self._repo.delete_supplement(existing.id)
        if not deleted:
            return Outcome.NOT_FOUND, f"'{name}' silinemedi."

        return (
            Outcome.OK,
            f"Silindi: '{existing.name}' ve ilişkili tüm kullanım/içerik kayıtları güvenli şekilde temizlendi.",
        )

    # -----------------------------------------------------------------------
    # Intake Logging (TAKEN) & Immediate Stock / UL Alert Evaluation
    # -----------------------------------------------------------------------

    def take_supplement(
        self,
        name: str,
        dose_qty: int | None = None,
        taken_at: str | None = None,
        note: str | None = None,
        *,
        channels: list[Notice] | None = None,
    ) -> TakeResult:
        """Record a TAKEN intake, deduct stock atomically, and evaluate stock + UL alerts.

        When `dose_qty` is None, defaults to the supplement's configured `daily_dose`.
        """
        if dose_qty is not None:
            if not isinstance(dose_qty, int) or isinstance(dose_qty, bool) or dose_qty <= 0:
                return TakeResult(
                    outcome=Outcome.INVALID_INPUT,
                    message="Alınan doz miktarı pozitif bir tam sayı olmalıdır.",
                )

        try:
            timestamp = (
                validate_iso_datetime(taken_at)
                if taken_at is not None
                else now_iso_datetime()
            )
        except ValueError as exc:
            return TakeResult(outcome=Outcome.INVALID_INPUT, message=str(exc))

        existing = self._repo.get_supplement_by_name(name)
        if existing is None or existing.id is None:
            return TakeResult(
                outcome=Outcome.NOT_FOUND,
                message=f"'{name}' adlı takviye bulunamadı. İsmi kontrol edip tekrar deneyin.",
            )

        effective_qty = dose_qty if dose_qty is not None else existing.daily_dose

        if existing.stock_qty < effective_qty:
            alert = Alert(
                kind="INSUFFICIENT_STOCK",
                message=(
                    f"{existing.name} için {effective_qty} {existing.unit} alınamadı; "
                    f"yalnızca {existing.stock_qty} {existing.unit} mevcut."
                ),
                next_step=f"Yeni doz kaydetmeden önce '{existing.name}' stoğunu yenileyin.",
                supplement_id=existing.id,
                supplement_name=existing.name,
            )
            self.dispatch_alerts([alert], channels=channels)
            return TakeResult(
                outcome=Outcome.INSUFFICIENT_STOCK,
                message=f"Reddedildi: '{existing.name}' için yetersiz stok (mevcut: {existing.stock_qty}).",
                supplement=existing,
                alerts=[alert],
            )

        tx_result = self._repo.record_intake_and_deduct_stock(
            supplement_id=existing.id,
            dose_qty=effective_qty,
            taken_at=timestamp,
            note=note,
        )
        if tx_result is None:
            return TakeResult(
                outcome=Outcome.INSUFFICIENT_STOCK,
                message=f"Reddedildi: '{existing.name}' stoğu işlem sırasında değişti.",
                supplement=self._repo.get_supplement_by_id(existing.id),
            )

        updated_supp, created_log = tx_result
        alerts: list[Alert] = []

        # Rule 1: Critical stock alert
        if updated_supp.stock_qty == 0:
            alerts.append(
                Alert(
                    kind="OUT_OF_STOCK",
                    message=f"{updated_supp.name} stoğu tükendi (0 {updated_supp.unit}).",
                    next_step=f"'{updated_supp.name}' için hemen yeni kutu sipariş edin.",
                    supplement_id=updated_supp.id,
                    supplement_name=updated_supp.name,
                )
            )
        elif updated_supp.stock_qty <= updated_supp.low_stock_threshold:
            alerts.append(
                Alert(
                    kind="LOW_STOCK",
                    message=(
                        f"{updated_supp.name} stoğu kritik seviyede: {updated_supp.stock_qty} "
                        f"{updated_supp.unit} kaldı (~{updated_supp.estimated_days_remaining:g} gün, "
                        f"eşik: {updated_supp.low_stock_threshold})."
                    ),
                    next_step=f"'{updated_supp.name}' stoğunu yakında yenileyin.",
                    supplement_id=updated_supp.id,
                    supplement_name=updated_supp.name,
                )
            )

        # Rule 2: Daily active ingredient Upper Limit (UL) alert across ALL supplements
        target_date = timestamp[:10]
        daily_totals = self._repo.get_daily_ingredient_totals(target_date)
        for ing in updated_supp.ingredients:
            ing_key = ing.ingredient_name.casefold()
            limit_entry = self._upper_limits.get(ing_key)
            if limit_entry is None:
                continue
            limit_amount, limit_unit = limit_entry
            if ing.unit.casefold() != limit_unit.casefold():
                continue
            total_today = daily_totals.get((ing_key, ing.unit.casefold()), 0.0)
            if total_today > limit_amount:
                alerts.append(
                    Alert(
                        kind="UPPER_LIMIT",
                        message=(
                            f"{target_date} tarihinde toplam {ing.ingredient_name} alımı "
                            f"{total_today:g} {limit_unit} oldu (günlük üst limit: {limit_amount:g} {limit_unit})."
                        ),
                        next_step=(
                            f"Bugün {ing.ingredient_name} içeren ek takviye almayın ve dozajınızı gözden geçirin."
                        ),
                        supplement_id=updated_supp.id,
                        supplement_name=updated_supp.name,
                    )
                )

        self.dispatch_alerts(alerts, channels=channels)
        return TakeResult(
            outcome=Outcome.OK,
            message=(
                f"Kaydedildi [TAKEN]: {updated_supp.name} x{effective_qty} {updated_supp.unit} "
                f"({created_log.taken_at}); kalan stok: {updated_supp.stock_qty} "
                f"(~{updated_supp.estimated_days_remaining:g} gün)."
            ),
            supplement=updated_supp,
            intake_log=created_log,
            alerts=alerts,
        )

    # -----------------------------------------------------------------------
    # Hour-Based Time Simulation (`sim-step`)
    # -----------------------------------------------------------------------

    def run_sim_step(
        self,
        reference_at: str,
        supplement_name: str | None = None,
        *,
        notify: bool = True,
        channels: list[Notice] | None = None,
    ) -> tuple[Outcome, list[SimStepItem], list[Alert], list[str]]:
        """Evaluate upcoming (1h before) & missed (after schedule) doses at `reference_at`.

        Rules:
        - If taken_today >= daily_dose -> COMPLETED (no dose alert).
        - If 0 <= (schedule_time - current_time) <= 60 min -> UPCOMING_DOSE alert via notifier.
        - If current_time > schedule_time -> MISSED_DOSE alert via notifier AND writes a single
          MISSED log for that date (no duplicate MISSED rows on repeated runs).
        """
        try:
            ref_ts = validate_iso_datetime(reference_at)
        except ValueError:
            return Outcome.INVALID_INPUT, [], [], []

        if supplement_name is not None:
            target = self._repo.get_supplement_by_name(supplement_name)
            if target is None:
                return Outcome.NOT_FOUND, [], [], []
            supplements = [target]
        else:
            supplements = self._repo.list_supplements()

        ref_date = ref_ts[:10]
        ref_dt = datetime.strptime(ref_ts, ISO_DATETIME_FMT)
        daily_doses = self._repo.get_daily_dose_totals(ref_date)

        items: list[SimStepItem] = []
        all_alerts: list[Alert] = []

        for supp in supplements:
            assert supp.id is not None
            taken_today = daily_doses.get(supp.id, 0)
            item_alerts: list[Alert] = []

            # Critical / out of stock awareness
            if supp.stock_qty == 0:
                item_alerts.append(
                    Alert(
                        kind="OUT_OF_STOCK",
                        message=f"{supp.name} stoğu tükendi (0 {supp.unit}).",
                        next_step=f"'{supp.name}' için hemen yeni kutu sipariş edin.",
                        supplement_id=supp.id,
                        supplement_name=supp.name,
                    )
                )
            elif supp.stock_qty <= supp.low_stock_threshold:
                item_alerts.append(
                    Alert(
                        kind="LOW_STOCK",
                        message=(
                            f"{supp.name} stoğu kritik seviyede: {supp.stock_qty} {supp.unit} "
                            f"(~{supp.estimated_days_remaining:g} gün, eşik: {supp.low_stock_threshold})."
                        ),
                        next_step=f"'{supp.name}' için stok yenilemesi planlayın.",
                        supplement_id=supp.id,
                        supplement_name=supp.name,
                    )
                )

            if taken_today >= supp.daily_dose:
                action = "COMPLETED"
            elif supp.schedule_time is None:
                action = "UNSCHEDULED"
            else:
                sched_dt = datetime.strptime(
                    f"{ref_date} {supp.schedule_time}:00", ISO_DATETIME_FMT
                )
                diff_minutes = (sched_dt - ref_dt).total_seconds() / 60.0
                remaining_today = supp.daily_dose - taken_today

                if 0.0 <= diff_minutes <= 60.0:
                    action = "UPCOMING"
                    mins_left = int(round(diff_minutes))
                    time_phrase = (
                        "vakti geldi"
                        if mins_left == 0
                        else f"{mins_left} dakika kaldı"
                    )
                    item_alerts.append(
                        Alert(
                            kind="UPCOMING_DOSE",
                            message=(
                                f"YAKLAŞAN DOZ UYARISI: {supp.name} için {ref_date} saat "
                                f"{supp.schedule_time} dozuna {time_phrase} "
                                f"({taken_today}/{supp.daily_dose} {supp.unit})."
                            ),
                            next_step=(
                                f"Saat {supp.schedule_time} için {remaining_today} {supp.unit} "
                                f"'{supp.name}' dozunuzu hazırlayın."
                            ),
                            supplement_id=supp.id,
                            supplement_name=supp.name,
                        )
                    )
                elif diff_minutes < 0.0:
                    missed_res = self._repo.record_missed_dose(
                        supp.id,
                        ref_ts,
                        note=f"sim-step: planlanan saat ({supp.schedule_time}) geçildi",
                    )
                    created = missed_res[1] if missed_res is not None else False
                    action = "MISSED_RECORDED" if created else "MISSED_ALREADY_RECORDED"
                    record_note = (
                        "veritabanına MISSED kaydı işlendi"
                        if created
                        else "bu gün için MISSED kaydı zaten mevcut"
                    )
                    item_alerts.append(
                        Alert(
                            kind="MISSED_DOSE",
                            message=(
                                f"GECİKMİŞ / KAÇIRILAN DOZ UYARISI: {supp.name} için {ref_date} "
                                f"saat {supp.schedule_time} dozu alınmadı "
                                f"({taken_today}/{supp.daily_dose} {supp.unit}; {record_note})."
                            ),
                            next_step=(
                                f"Gerekirse gecikmeli alım için `take {supp.name}` komutunu çalıştırın "
                                f"veya yarınki dozu zamanında alın."
                            ),
                            supplement_id=supp.id,
                            supplement_name=supp.name,
                        )
                    )
                else:
                    action = "PENDING"

            all_alerts.extend(item_alerts)
            items.append(
                SimStepItem(
                    supplement=supp,
                    reference_at=ref_ts,
                    action=action,
                    taken_today=taken_today,
                    alerts=item_alerts,
                )
            )

        acks: list[str] = []
        if notify and all_alerts:
            acks = self.dispatch_alerts(all_alerts, channels=channels)
        return Outcome.OK, items, all_alerts, acks

    # -----------------------------------------------------------------------
    # 30-Day Automated Simulation (`demo-30d`)
    # -----------------------------------------------------------------------

    def run_demo_simulation(
        self,
        supplement_name: str,
        days: int = 30,
        adherence: float = 0.80,
        start_date: str | None = None,
        seed: int | None = None,
        *,
        notify: bool = True,
        channels: list[Notice] | None = None,
    ) -> tuple[Outcome, str, DemoSimulationReport | None]:
        """Simulate `days` consecutive days of TAKEN/MISSED intake without user prompts."""
        if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
            return Outcome.INVALID_INPUT, "Simülasyon gün sayısı pozitif bir tam sayı olmalıdır.", None
        if isinstance(adherence, bool) or not isinstance(adherence, (int, float)) or not (0.0 <= adherence <= 1.0):
            return Outcome.INVALID_INPUT, "Uyum oranı (--adherence) 0.0 ile 1.0 arasında olmalıdır.", None

        try:
            if start_date is not None:
                valid_start = validate_iso_date(start_date)
                start_dt = datetime.strptime(valid_start, "%Y-%m-%d").date()
            else:
                today_dt = datetime.strptime(now_iso_date(), "%Y-%m-%d").date()
                start_dt = today_dt - timedelta(days=days - 1)
                valid_start = start_dt.strftime("%Y-%m-%d")
        except ValueError as exc:
            return Outcome.INVALID_INPUT, str(exc), None

        supp = self._repo.get_supplement_by_name(supplement_name)
        if supp is None or supp.id is None:
            return (
                Outcome.NOT_FOUND,
                f"'{supplement_name}' adlı takviye bulunamadı. Önce `add` komutuyla envantere ekleyin.",
                None,
            )

        # Pick exact target_taken days distributed across the window
        rng = random.Random(seed)
        target_taken = round(days * adherence)
        all_day_indices = list(range(days))
        rng.shuffle(all_day_indices)
        planned_take_days = set(all_day_indices[:target_taken])

        sched_time = supp.schedule_time or "20:00"
        taken_days = 0
        taken_total_units = 0
        missed_days = 0
        stockout_days = 0
        missed_dates: list[str] = []
        stockout_dates: list[str] = []
        summary_alerts: list[Alert] = []
        low_stock_flagged = False
        out_of_stock_flagged = False

        for offset in range(days):
            day_str = (start_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
            ts = f"{day_str} {sched_time}:00"

            if offset in planned_take_days:
                tx = self._repo.record_intake_and_deduct_stock(
                    supplement_id=supp.id,
                    dose_qty=supp.daily_dose,
                    taken_at=ts,
                    note="demo-30d: planlı doz alındı",
                )
                if tx is not None:
                    updated_supp, _ = tx
                    taken_days += 1
                    taken_total_units += supp.daily_dose
                    if updated_supp.stock_qty == 0 and not out_of_stock_flagged:
                        out_of_stock_flagged = True
                        summary_alerts.append(
                            Alert(
                                kind="OUT_OF_STOCK",
                                message=f"{updated_supp.name} stoğu {day_str} tarihinde tükendi (0 {updated_supp.unit}).",
                                next_step=f"'{updated_supp.name}' için stok yenileyin (`restock`).",
                                supplement_id=updated_supp.id,
                                supplement_name=updated_supp.name,
                            )
                        )
                    elif (
                        0 < updated_supp.stock_qty <= updated_supp.low_stock_threshold
                        and not low_stock_flagged
                    ):
                        low_stock_flagged = True
                        summary_alerts.append(
                            Alert(
                                kind="LOW_STOCK",
                                message=(
                                    f"{updated_supp.name} stoğu {day_str} tarihinde kritik seviyeye düştü: "
                                    f"{updated_supp.stock_qty} {updated_supp.unit} (eşik: {updated_supp.low_stock_threshold})."
                                ),
                                next_step=f"'{updated_supp.name}' için yakında yeni kutu alın.",
                                supplement_id=updated_supp.id,
                                supplement_name=updated_supp.name,
                            )
                        )
                else:
                    # Insufficient stock for the remaining planned dose
                    self._repo.record_missed_dose(
                        supp.id,
                        ts,
                        note="demo-30d: stok yetersizliği nedeniyle alınamadı",
                    )
                    missed_days += 1
                    stockout_days += 1
                    missed_dates.append(day_str)
                    stockout_dates.append(day_str)
                    if not out_of_stock_flagged:
                        out_of_stock_flagged = True
                        latest = self._repo.get_supplement_by_id(supp.id)
                        avail = latest.stock_qty if latest else 0
                        summary_alerts.append(
                            Alert(
                                kind="INSUFFICIENT_STOCK",
                                message=(
                                    f"{supp.name} için {day_str} tarihinden itibaren stok yetersiz "
                                    f"(kalan: {avail} {supp.unit}, gereken günlük doz: {supp.daily_dose})."
                                ),
                                next_step=f"'{supp.name}' stoğunu yenileyin (`restock {supp.name} <miktar>`).",
                                supplement_id=supp.id,
                                supplement_name=supp.name,
                            )
                        )
            else:
                self._repo.record_missed_dose(
                    supp.id,
                    ts,
                    note="demo-30d: pas geçilen gün",
                )
                missed_days += 1
                missed_dates.append(day_str)

        final_supp = self._repo.get_supplement_by_id(supp.id)
        assert final_supp is not None
        end_str = (start_dt + timedelta(days=days - 1)).strftime("%Y-%m-%d")
        adherence_pct = round((taken_days / days) * 100.0, 1)

        report = DemoSimulationReport(
            supplement_name=final_supp.name,
            unit=final_supp.unit,
            daily_dose=final_supp.daily_dose,
            start_date=valid_start,
            end_date=end_str,
            days_simulated=days,
            planned_total_units=days * final_supp.daily_dose,
            taken_days=taken_days,
            taken_total_units=taken_total_units,
            missed_days=missed_days,
            stockout_days=stockout_days,
            missed_dates=missed_dates,
            stockout_dates=stockout_dates,
            adherence_pct=adherence_pct,
            remaining_stock=final_supp.stock_qty,
            low_stock_threshold=final_supp.low_stock_threshold,
            alerts=summary_alerts,
        )

        if notify and summary_alerts:
            self.dispatch_alerts(summary_alerts, channels=channels)

        return (
            Outcome.OK,
            (
                f"{final_supp.name} için {days} günlük simülasyon tamamlandı "
                f"({valid_start} .. {end_str}): {taken_days}/{days} gün alındı (%{adherence_pct:g})."
            ),
            report,
        )

    # -----------------------------------------------------------------------
    # Inventory Status, Check Alerts, Queries & Reports
    # -----------------------------------------------------------------------

    def get_inventory_status(
        self,
        reference_at: str | None = None,
    ) -> list[SupplementDailyStatus]:
        """Compute estimated remaining days and daily/overdue status at `reference_at`."""
        ref_ts = (
            validate_iso_datetime(reference_at)
            if reference_at is not None
            else now_iso_datetime()
        )
        ref_date_str = ref_ts[:10]
        ref_time_str = ref_ts[11:16]  # HH:MM
        ref_date = datetime.strptime(ref_date_str, "%Y-%m-%d").date()

        supplements = self._repo.list_supplements()
        daily_doses = self._repo.get_daily_dose_totals(ref_date_str)
        last_timestamps = self._repo.get_last_intake_timestamps(up_to=ref_ts)

        results: list[SupplementDailyStatus] = []
        for supp in supplements:
            assert supp.id is not None
            taken_today = daily_doses.get(supp.id, 0)
            remaining_today = max(0, supp.daily_dose - taken_today)
            last_taken_at = last_timestamps.get(supp.id)

            days_since_last: int | None = None
            if last_taken_at is not None:
                last_date = datetime.strptime(last_taken_at[:10], "%Y-%m-%d").date()
                delta_days = (ref_date - last_date).days
                days_since_last = max(0, delta_days)

            if remaining_today == 0:
                dose_status = "COMPLETED"
            elif supp.schedule_time is not None:
                dose_status = "OVERDUE" if ref_time_str >= supp.schedule_time else "PENDING"
            elif days_since_last is not None and days_since_last >= 1:
                dose_status = "OVERDUE"
            else:
                dose_status = "PENDING"

            results.append(
                SupplementDailyStatus(
                    supplement=supp,
                    reference_at=ref_ts,
                    taken_today=taken_today,
                    remaining_today=remaining_today,
                    estimated_days_remaining=supp.estimated_days_remaining,
                    dose_status=dose_status,
                    last_taken_at=last_taken_at,
                    days_since_last_intake=days_since_last,
                )
            )
        return results

    def check_alerts(
        self,
        reference_at: str | None = None,
        *,
        notify: bool = False,
        channels: list[Notice] | None = None,
    ) -> tuple[list[SupplementDailyStatus], list[Alert], list[str]]:
        """Evaluate stock, overdue/missed doses, and UL alerts at `reference_at`."""
        ref_ts = (
            validate_iso_datetime(reference_at)
            if reference_at is not None
            else now_iso_datetime()
        )
        ref_date = ref_ts[:10]
        statuses = self.get_inventory_status(ref_ts)
        alerts: list[Alert] = []

        for st in statuses:
            supp = st.supplement
            if supp.stock_qty == 0:
                alerts.append(
                    Alert(
                        kind="OUT_OF_STOCK",
                        message=f"{supp.name} stoğu tükendi (0 {supp.unit}).",
                        next_step=f"'{supp.name}' için hemen yeni kutu temin edin.",
                        supplement_id=supp.id,
                        supplement_name=supp.name,
                    )
                )
            elif supp.stock_qty <= supp.low_stock_threshold:
                alerts.append(
                    Alert(
                        kind="LOW_STOCK",
                        message=(
                            f"{supp.name} stoğu kritik seviyede: {supp.stock_qty} {supp.unit} "
                            f"(tahmini {st.estimated_days_remaining:g} gün kaldı, eşik: {supp.low_stock_threshold})."
                        ),
                        next_step=f"'{supp.name}' için stok yenilemesi planlayın.",
                        supplement_id=supp.id,
                        supplement_name=supp.name,
                    )
                )

            if st.dose_status == "OVERDUE":
                sched_info = f" (planlanan saat: {supp.schedule_time})" if supp.schedule_time else ""
                gap_info = (
                    f"; son alımdan bu yana {st.days_since_last_intake} gün geçti"
                    if st.days_since_last_intake is not None and st.days_since_last_intake > 0
                    else ""
                )
                alerts.append(
                    Alert(
                        kind="OVERDUE_DOSE",
                        message=(
                            f"{supp.name} için {ref_date} günlük dozu gecikti: "
                            f"{st.taken_today}/{supp.daily_dose} {supp.unit} alındı{sched_info}{gap_info}."
                        ),
                        next_step=f"Kalan {st.remaining_today} {supp.unit} '{supp.name}' dozunu alın.",
                        supplement_id=supp.id,
                        supplement_name=supp.name,
                    )
                )

        for row in self.get_daily_ingredient_summary(ref_date):
            if row["status"] == "EXCEEDED":
                alerts.append(
                    Alert(
                        kind="UPPER_LIMIT",
                        message=(
                            f"{ref_date} tarihinde {row['ingredient_name']} alımı "
                            f"{row['total_amount']:g} {row['unit']} (limit: {row['upper_limit']:g} {row['unit']})."
                        ),
                        next_step="Bugün bu etken maddeyi içeren ek takviye almayın.",
                    )
                )

        acks: list[str] = []
        if notify and alerts:
            acks = self.dispatch_alerts(alerts, channels=channels)
        return statuses, alerts, acks

    def get_adherence_stats(
        self,
        supplement_name: str | None = None,
    ) -> list[SupplementStats]:
        """Compute per-supplement TAKEN vs MISSED adherence stats across stored history."""
        if supplement_name is not None:
            target = self._repo.get_supplement_by_name(supplement_name)
            supplements = [target] if target is not None else []
        else:
            supplements = self._repo.list_supplements()

        stats_list: list[SupplementStats] = []
        for supp in supplements:
            assert supp.id is not None
            logs = self._repo.list_all_logs(supplement_id=supp.id)
            taken_dates: set[str] = set()
            missed_dates_set: set[str] = set()
            taken_logs = 0
            taken_units = 0

            for log in logs:
                day = log.taken_at[:10]
                if log.status == "TAKEN":
                    taken_logs += 1
                    taken_units += log.dose_qty
                    taken_dates.add(day)
                elif log.status == "MISSED":
                    missed_dates_set.add(day)

            # If a user took the dose later on a day previously marked MISSED, count that day as taken
            effective_missed = sorted(missed_dates_set - taken_dates)
            total_days = len(taken_dates) + len(effective_missed)
            adherence_pct = (
                round((len(taken_dates) / total_days) * 100.0, 1)
                if total_days > 0
                else 0.0
            )
            stats_list.append(
                SupplementStats(
                    supplement_name=supp.name,
                    unit=supp.unit,
                    daily_dose=supp.daily_dose,
                    taken_logs=taken_logs,
                    taken_units=taken_units,
                    missed_days=len(effective_missed),
                    total_tracked_days=total_days,
                    adherence_pct=adherence_pct,
                    missed_dates=effective_missed,
                    remaining_stock=supp.stock_qty,
                    estimated_days_remaining=supp.estimated_days_remaining,
                )
            )
        return stats_list

    def get_supplement(self, name: str) -> Supplement | None:
        return self._repo.get_supplement_by_name(name)

    def list_supplements(self) -> list[Supplement]:
        return self._repo.list_supplements()

    def list_recent_logs(
        self,
        supplement_name: str | None = None,
        limit: int = 20,
    ) -> list[IntakeLog]:
        if supplement_name is not None:
            supp = self._repo.get_supplement_by_name(supplement_name)
            if supp is None or supp.id is None:
                return []
            return self._repo.list_intake_logs(supplement_id=supp.id, limit=limit)
        return self._repo.list_intake_logs(limit=limit)

    def lookup_term(self, term: str) -> dict[str, object]:
        """Search both supplement names and active ingredients for the given term."""
        supp = self._repo.get_supplement_by_name(term)
        containing = self._repo.find_supplements_by_ingredient(term)
        return {
            "term": term.strip(),
            "as_supplement": supp,
            "as_ingredient_in": containing,
        }

    def get_daily_ingredient_summary(
        self,
        target_date: str,
    ) -> list[dict[str, object]]:
        """Return daily active ingredient totals paired with upper limits and status."""
        valid_date = validate_iso_date(target_date)
        totals = self._repo.get_daily_ingredient_totals(valid_date)
        summary: list[dict[str, object]] = []

        for (ing_lower, unit_lower), total_amount in sorted(totals.items()):
            limit_entry = self._upper_limits.get(ing_lower)
            upper_limit: float | None = None
            percent_of_limit: float | None = None
            display_unit = unit_lower
            status = "NO_LIMIT"

            if limit_entry is not None and limit_entry[1].casefold() == unit_lower.casefold():
                upper_limit = limit_entry[0]
                display_unit = limit_entry[1]
                percent_of_limit = round((total_amount / upper_limit) * 100.0, 1)
                status = "EXCEEDED" if total_amount > upper_limit else "OK"

            summary.append(
                {
                    "date": valid_date,
                    "ingredient_name": ing_lower.title(),
                    "unit": display_unit,
                    "total_amount": round(total_amount, 2),
                    "upper_limit": upper_limit,
                    "percent_of_limit": percent_of_limit,
                    "status": status,
                }
            )
        return summary

    def get_missing_daily_supplements(
        self,
        target_date: str,
        required_names: set[str] | None = None,
    ) -> list[str]:
        """Find required supplements whose daily dose is incomplete on `target_date`."""
        valid_date = validate_iso_date(target_date)
        supplements = self._repo.list_supplements()
        daily_totals = self._repo.get_daily_dose_totals(valid_date)

        taken_names = {
            supp.name
            for supp in supplements
            if supp.id is not None and daily_totals.get(supp.id, 0) >= supp.daily_dose
        }
        required = (
            set(required_names)
            if required_names is not None
            else {supp.name for supp in supplements}
        )
        return sorted(required - taken_names)

    def get_weekly_adherence_report(
        self,
        end_date: str | None = None,
    ) -> dict[str, object]:
        """Compute a 7-day adherence summary ending on `end_date` (inclusive)."""
        valid_end = validate_iso_date(end_date) if end_date is not None else now_iso_date()
        end_dt = datetime.strptime(valid_end, "%Y-%m-%d").date()
        start_dt = end_dt - timedelta(days=6)
        start_str = start_dt.strftime("%Y-%m-%d")

        supplements = self._repo.list_supplements()
        logs = self._repo.list_intake_logs_in_date_range(start_str, valid_end)

        doses_by_supp: dict[int, int] = {}
        days_by_supp: dict[int, set[str]] = {}
        missed_by_supp: dict[int, int] = {}
        for log in logs:
            if log.status == "TAKEN":
                doses_by_supp[log.supplement_id] = doses_by_supp.get(log.supplement_id, 0) + log.dose_qty
                days_by_supp.setdefault(log.supplement_id, set()).add(log.taken_at[:10])
            elif log.status == "MISSED":
                missed_by_supp[log.supplement_id] = missed_by_supp.get(log.supplement_id, 0) + 1

        items: list[dict[str, object]] = []
        for supp in supplements:
            assert supp.id is not None
            expected = supp.daily_dose * 7
            taken = doses_by_supp.get(supp.id, 0)
            active_days = len(days_by_supp.get(supp.id, set()))
            adherence_pct = min(100.0, round((taken / expected) * 100.0, 1)) if expected > 0 else 0.0
            items.append(
                {
                    "name": supp.name,
                    "unit": supp.unit,
                    "daily_dose": supp.daily_dose,
                    "expected_7d": expected,
                    "taken_7d": taken,
                    "active_days": active_days,
                    "missed_logs_7d": missed_by_supp.get(supp.id, 0),
                    "adherence_pct": adherence_pct,
                    "stock_qty": supp.stock_qty,
                    "estimated_days_remaining": supp.estimated_days_remaining,
                }
            )

        return {
            "start_date": start_str,
            "end_date": valid_end,
            "total_logs": len(logs),
            "supplements": items,
        }

    def suggest_restock_qty(self, supplement: Supplement) -> int:
        """Compute default restock quantity for quick-action buttons."""
        return max(supplement.daily_dose * 10, supplement.low_stock_threshold * 2, 1)

    def skip_daily_dose(
        self,
        name: str,
        skipped_at: str | None = None,
        note: str | None = None,
    ) -> tuple[Outcome, str, IntakeLog | None]:
        """Mark today's dose as skipped (MISSED) without modifying stock."""
        existing = self._repo.get_supplement_by_name(name)
        if existing is None or existing.id is None:
            return Outcome.NOT_FOUND, f"'{name}' adlı takviye bulunamadı.", None

        try:
            ts = (
                validate_iso_datetime(skipped_at)
                if skipped_at is not None
                else now_iso_datetime()
            )
        except ValueError as exc:
            return Outcome.INVALID_INPUT, str(exc), None

        effective_note = note or "Kullanıcı tarafından atlandı (ntfy)"
        recorded = self._repo.record_missed_dose(existing.id, ts, note=effective_note)
        if recorded is None:
            return Outcome.NOT_FOUND, f"'{name}' adlı takviye bulunamadı.", None

        log_entry, created_now = recorded
        if created_now:
            return (
                Outcome.OK,
                f"'{existing.name}' için günlük doz atlandı (MISSED) olarak kaydedildi.",
                log_entry,
            )
        return (
            Outcome.OK,
            f"'{existing.name}' için bugüne ait MISSED kaydı zaten mevcut.",
            log_entry,
        )
