"""Unit and integration tests for Supplement & Med Tracker (COE203).

Covers:
- Identical business rules on InMemorySupplementRepository and SqliteSupplementRepository
- Dynamic inventory management (empty init, add with --dose, restock, update, transactional remove)
- Hour-based time simulation (`sim-step`: 19:00 upcoming alert, 19:30 take, 21:00 MISSED + no duplicates)
- 30-day automated simulation (`demo-30d`) statistics accuracy (sufficient & insufficient stock)
- Polymorphic Notice channels: ConsoleNotice and NtfyNotice (ntfy.sh push + offline fallback)
- Zero-traceback CLI rigor on negative/zero/non-numeric/bad-date/bad-adherence/bad-path inputs
- SQLite STRICT, PRAGMA foreign_keys = ON, explicit ROLLBACK, conn.backup(), conn.iterdump()
- Flask web routes (add, take, restock, remove, check, stats, 30-day history display)
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

import cli
from database import backup_database, connect, dump_database_sql, init_schema, transaction
from models import Alert, Outcome
from notifier import (
    ConsoleNotice,
    DEFAULT_NTFY_SERVER,
    DEFAULT_NTFY_TOPIC,
    Notice,
    NtfyNotice,
    build_notifier,
)
from repository import InMemorySupplementRepository, SqliteSupplementRepository
from service import SupplementService
from web import create_app


class SharedServiceRulesMixin:
    """Runs identical business-rule assertions on ANY SupplementRepository."""

    def make_service(self, notices: list[Notice] | None = None) -> SupplementService:
        raise NotImplementedError

    def test_dynamic_inventory_add_update_restock_remove(self) -> None:
        service = self.make_service()
        self.assertEqual(service.list_supplements(), [])

        outcome, _, created = service.add_supplement(
            name="Creatine",
            stock_qty=150,
            unit="gram",
            daily_dose=5,
            schedule_time="20:00",
            low_stock_threshold=15,
            ingredients=[("Creatine", 1000.0, "mg")],
        )
        self.assertEqual(outcome, Outcome.OK)
        self.assertIsNotNone(created)
        self.assertEqual(created.estimated_days_remaining, 30.0)

        # Duplicate name rejected cleanly (case-insensitive)
        dup_outcome, _, _ = service.add_supplement(name="creatine", stock_qty=50)
        self.assertEqual(dup_outcome, Outcome.ALREADY_EXISTS)

        # Restock +50 -> 200 (40.0 days)
        r_out, _, restocked = service.restock_supplement("Creatine", 50)
        self.assertEqual(r_out, Outcome.OK)
        self.assertEqual(restocked.stock_qty, 200)
        self.assertEqual(restocked.estimated_days_remaining, 40.0)

        # Update daily_dose -> 10, schedule_time -> 18:30
        u_out, _, updated = service.update_supplement(
            "Creatine", daily_dose=10, schedule_time="18:30"
        )
        self.assertEqual(u_out, Outcome.OK)
        self.assertEqual(updated.daily_dose, 10)
        self.assertEqual(updated.schedule_time, "18:30")
        self.assertEqual(updated.estimated_days_remaining, 20.0)

        # Take without explicit qty defaults to daily_dose (10)
        take_res = service.take_supplement("Creatine", taken_at="2026-11-30 18:35")
        self.assertEqual(take_res.outcome, Outcome.OK)
        self.assertEqual(take_res.supplement.stock_qty, 190)
        self.assertEqual(take_res.intake_log.status, "TAKEN")

        # Delete supplement cleanly (including linked logs & ingredients)
        del_out, _ = service.remove_supplement("Creatine")
        self.assertEqual(del_out, Outcome.OK)
        self.assertIsNone(service.get_supplement("Creatine"))
        self.assertEqual(service.list_recent_logs(), [])

    def test_sim_step_upcoming_missed_no_duplicate_and_taken_flow(self) -> None:
        buf = StringIO()
        service = self.make_service([ConsoleNotice(buf)])
        service.add_supplement(
            name="Creatine",
            stock_qty=150,
            unit="gram",
            daily_dose=5,
            schedule_time="20:00",
            low_stock_threshold=15,
        )

        # 1) 19:00 -> within 1h before 20:00 => UPCOMING_DOSE alert, no MISSED log written
        out1, items1, alerts1, _ = service.run_sim_step("2026-11-30 19:00", notify=True)
        self.assertEqual(out1, Outcome.OK)
        self.assertEqual(items1[0].action, "UPCOMING")
        self.assertIn("UPCOMING_DOSE", [a.kind for a in alerts1])
        self.assertEqual(service.list_recent_logs("Creatine"), [])
        self.assertIn("YAKLAŞAN DOZ UYARISI", buf.getvalue())

        # 2) 21:00 -> past 20:00 and not taken => MISSED_DOSE alert + 1 MISSED log written
        out2, items2, alerts2, _ = service.run_sim_step("2026-11-30 21:00", notify=True)
        self.assertEqual(out2, Outcome.OK)
        self.assertEqual(items2[0].action, "MISSED_RECORDED")
        self.assertIn("MISSED_DOSE", [a.kind for a in alerts2])
        logs_after_21 = service.list_recent_logs("Creatine")
        self.assertEqual(len(logs_after_21), 1)
        self.assertEqual(logs_after_21[0].status, "MISSED")
        self.assertEqual(logs_after_21[0].dose_qty, 0)

        # 3) 21:30 same day -> must NOT insert duplicate MISSED row!
        _, items3, _, _ = service.run_sim_step("2026-11-30 21:30", notify=True)
        self.assertEqual(items3[0].action, "MISSED_ALREADY_RECORDED")
        self.assertEqual(len(service.list_recent_logs("Creatine")), 1)

        # 4) Next day: take at 19:30 -> deducts 5, logs TAKEN -> 21:00 sim-step sees COMPLETED!
        take_res = service.take_supplement("Creatine", taken_at="2026-12-01 19:30")
        self.assertEqual(take_res.outcome, Outcome.OK)
        self.assertEqual(take_res.supplement.stock_qty, 145)
        _, items4, alerts4, _ = service.run_sim_step("2026-12-01 21:00", notify=True)
        self.assertEqual(items4[0].action, "COMPLETED")
        self.assertEqual(alerts4, [])

    def test_demo_30d_simulation_sufficient_and_insufficient_stock(self) -> None:
        buf = StringIO()
        service = self.make_service([ConsoleNotice(buf)])
        service.add_supplement(
            name="Creatine",
            stock_qty=150,
            unit="gram",
            daily_dose=5,
            schedule_time="20:00",
            low_stock_threshold=15,
        )

        outcome, _, rep = service.run_demo_simulation(
            supplement_name="Creatine",
            days=30,
            adherence=0.80,
            start_date="2026-11-01",
            seed=42,
            notify=True,
        )
        self.assertEqual(outcome, Outcome.OK)
        self.assertIsNotNone(rep)
        self.assertEqual(rep.days_simulated, 30)
        self.assertEqual(rep.planned_total_units, 150)
        self.assertEqual(rep.taken_days, 24)
        self.assertEqual(rep.taken_total_units, 120)
        self.assertEqual(rep.missed_days, 6)
        self.assertEqual(rep.stockout_days, 0)
        self.assertEqual(len(rep.missed_dates), 6)
        self.assertEqual(rep.adherence_pct, 80.0)
        self.assertEqual(rep.remaining_stock, 30)

        stats = service.get_adherence_stats("Creatine")[0]
        self.assertEqual(stats.taken_logs, 24)
        self.assertEqual(stats.missed_days, 6)
        self.assertEqual(stats.adherence_pct, 80.0)
        self.assertEqual(stats.missed_dates, sorted(rep.missed_dates))

        # Now test stock exhaustion during 30-day simulation
        service.add_supplement(
            name="ShortStock",
            stock_qty=50,
            unit="gram",
            daily_dose=5,
            schedule_time="20:00",
            low_stock_threshold=10,
        )
        out_short, _, rep_short = service.run_demo_simulation(
            supplement_name="ShortStock",
            days=30,
            adherence=0.80,
            start_date="2026-11-01",
            seed=42,
            notify=True,
        )
        self.assertEqual(out_short, Outcome.OK)
        self.assertEqual(rep_short.taken_days, 10)
        self.assertEqual(rep_short.taken_total_units, 50)
        self.assertEqual(rep_short.remaining_stock, 0)
        self.assertEqual(rep_short.stockout_days, 14)
        self.assertEqual(rep_short.missed_days, 20)
        alert_kinds = {a.kind for a in rep_short.alerts}
        self.assertTrue(bool(alert_kinds & {"OUT_OF_STOCK", "INSUFFICIENT_STOCK"}))

    def test_stock_deduction_low_stock_and_insufficient_refusal(self) -> None:
        buf = StringIO()
        service = self.make_service([ConsoleNotice(buf)])
        service.add_supplement(
            name="Vitamin C",
            stock_qty=4,
            unit="tablet",
            daily_dose=1,
            low_stock_threshold=2,
            ingredients=[("Vitamin C", 500.0, "mg")],
        )

        res1 = service.take_supplement("Vitamin C", dose_qty=2, taken_at="2026-11-30 09:00:00")
        self.assertEqual(res1.outcome, Outcome.OK)
        self.assertEqual(res1.supplement.stock_qty, 2)
        self.assertEqual([a.kind for a in res1.alerts], ["LOW_STOCK"])
        self.assertIn("ALERT [LOW_STOCK]", buf.getvalue())

        res2 = service.take_supplement("Vitamin C", dose_qty=3, taken_at="2026-11-30 10:00:00")
        self.assertEqual(res2.outcome, Outcome.INSUFFICIENT_STOCK)
        self.assertEqual(service.get_supplement("Vitamin C").stock_qty, 2)
        self.assertEqual(len(service.list_recent_logs("Vitamin C")), 1)

    def test_cross_supplement_daily_upper_limit_alert_keeps_record(self) -> None:
        service = self.make_service()
        service.add_supplement(
            name="Stack A",
            stock_qty=10,
            unit="tablet",
            low_stock_threshold=2,
            ingredients=[("Zinc", 15.0, "mg")],
        )
        service.add_supplement(
            name="Stack B",
            stock_qty=4,
            unit="capsule",
            low_stock_threshold=3,
            ingredients=[("Zinc", 30.0, "mg")],
        )

        r1 = service.take_supplement("Stack A", dose_qty=1, taken_at="2026-11-30 08:30:00")
        self.assertEqual(r1.outcome, Outcome.OK)
        self.assertNotIn("UPPER_LIMIT", [a.kind for a in r1.alerts])

        r2 = service.take_supplement("Stack B", dose_qty=1, taken_at="2026-11-30 13:00:00")
        self.assertEqual(r2.outcome, Outcome.OK)
        kinds = [a.kind for a in r2.alerts]
        self.assertIn("UPPER_LIMIT", kinds)
        self.assertIn("LOW_STOCK", kinds)
        self.assertEqual(service.get_supplement("Stack B").stock_qty, 3)

    def test_case_insensitive_unit_triggers_upper_limit_and_historical_last_intake(self) -> None:
        service = self.make_service()
        service.add_supplement("VitD Low", 10, ingredients=[("Vitamin D", 2500.0, "iu")])
        service.add_supplement("VitD Up", 10, ingredients=[("Vitamin D", 2500.0, "IU")])

        service.take_supplement("VitD Low", 1, taken_at="2026-12-01 09:00:00")
        res = service.take_supplement("VitD Up", 1, taken_at="2026-12-01 10:00:00")
        self.assertIn("UPPER_LIMIT", [a.kind for a in res.alerts])

        # Historical status before the Dec 1 intake must not report Dec 1 as last_taken_at
        statuses_past = service.get_inventory_status("2026-11-28 23:59:00")
        by_name = {s.supplement.name: s for s in statuses_past}
        self.assertIsNone(by_name["VitD Low"].last_taken_at)

    def test_daily_and_weekly_reports(self) -> None:
        service = self.make_service()
        service.add_supplement(
            name="Zinc",
            stock_qty=20,
            unit="capsule",
            daily_dose=1,
            ingredients=[("Zinc", 25.0, "mg")],
        )
        service.add_supplement(
            name="Magnesium",
            stock_qty=20,
            unit="tablet",
            daily_dose=1,
            ingredients=[("Magnesium", 200.0, "mg")],
        )

        service.take_supplement("Zinc", 1, taken_at="2026-11-29 09:00:00")
        service.take_supplement("Zinc", 2, taken_at="2026-11-30 09:00:00")  # 50 mg > 40 mg UL

        daily = service.get_daily_ingredient_summary("2026-11-30")
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0]["ingredient_name"], "Zinc")
        self.assertEqual(daily[0]["total_amount"], 50.0)
        self.assertEqual(daily[0]["status"], "EXCEEDED")

        missing = service.get_missing_daily_supplements("2026-11-30")
        self.assertEqual(missing, ["Magnesium"])

        weekly = service.get_weekly_adherence_report("2026-11-30")
        self.assertEqual(weekly["start_date"], "2026-11-24")
        self.assertEqual(weekly["end_date"], "2026-11-30")
        self.assertEqual(weekly["total_logs"], 2)


class TestInMemoryRepositoryService(SharedServiceRulesMixin, unittest.TestCase):
    def make_service(self, notices: list[Notice] | None = None) -> SupplementService:
        return SupplementService(InMemorySupplementRepository(), notices=notices)


class TestSqliteRepositoryService(SharedServiceRulesMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect(":memory:")
        init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def make_service(self, notices: list[Notice] | None = None) -> SupplementService:
        return SupplementService(SqliteSupplementRepository(self.conn), notices=notices)


class TestSqliteConstraintsBackupsAndTransactions(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect(":memory:")
        init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_init_schema_creates_empty_tables(self) -> None:
        count = self.conn.execute("SELECT COUNT(*) FROM supplements").fetchone()[0]
        self.assertEqual(count, 0)

    def test_strict_table_rejects_wrong_type(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO supplements (name, unit, stock_qty, daily_dose, low_stock_threshold) VALUES (?, ?, ?, ?, ?)",
                ("Omega 3", "softgel", "ten", 1, 5),
            )

    def test_foreign_key_rejects_missing_parent(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status) VALUES (?, ?, ?, ?)",
                (99, 1, "2026-11-30 09:00:00", "TAKEN"),
            )

    def test_unique_partial_index_blocks_duplicate_missed_same_day(self) -> None:
        self.conn.execute(
            "INSERT INTO supplements (id, name, unit, stock_qty, daily_dose, low_stock_threshold) "
            "VALUES (1, 'Creatine', 'gram', 100, 5, 10)"
        )
        self.conn.execute(
            "INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status) "
            "VALUES (1, 0, '2026-11-30 21:00:00', 'MISSED')"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status) "
                "VALUES (1, 0, '2026-11-30 22:00:00', 'MISSED')"
            )

    def test_explicit_transaction_rolls_back_on_error(self) -> None:
        self.conn.execute(
            "INSERT INTO supplements (id, name, unit, stock_qty, daily_dose, low_stock_threshold) "
            "VALUES (1, 'Iron', 'tablet', 10, 1, 3)"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            with transaction(self.conn):
                self.conn.execute("UPDATE supplements SET stock_qty = 5 WHERE id = 1")
                self.conn.execute(
                    "INSERT INTO intake_logs (supplement_id, dose_qty, taken_at, status) "
                    "VALUES (999, 1, '2026-11-30 09:00:00', 'TAKEN')"
                )
        qty = self.conn.execute("SELECT stock_qty FROM supplements WHERE id = 1").fetchone()[0]
        self.assertEqual(qty, 10)

    def test_backup_and_sql_dump_restore(self) -> None:
        repo = SqliteSupplementRepository(self.conn)
        service = SupplementService(repo)
        service.add_supplement("Creatine", 30, unit="scoop", ingredients=[("Creatine", 5000.0, "mg")])
        service.take_supplement("Creatine", 1, taken_at="2026-11-30 09:00:00")

        with tempfile.TemporaryDirectory() as tmp:
            backup_path = Path(tmp) / "backup.db"
            sql_path = Path(tmp) / "dump.sql"

            backup_database(self.conn, backup_path)
            bconn = connect(backup_path)
            try:
                self.assertEqual(bconn.execute("SELECT COUNT(*) FROM supplements").fetchone()[0], 1)
                self.assertEqual(bconn.execute("SELECT COUNT(*) FROM intake_logs").fetchone()[0], 1)
            finally:
                bconn.close()

            dump_database_sql(self.conn, sql_path)
            restored = connect(":memory:")
            try:
                restored.executescript(sql_path.read_text(encoding="utf-8"))
                self.assertEqual(restored.execute("SELECT name, stock_qty FROM supplements").fetchone(), ("Creatine", 29))
            finally:
                restored.close()

    def test_backup_rejects_same_source_and_destination_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "live.db"
            file_conn = connect(db_file)
            try:
                init_schema(file_conn)
                with self.assertRaises(ValueError):
                    backup_database(file_conn, db_file)
                with self.assertRaises(ValueError):
                    dump_database_sql(file_conn, db_file)
            finally:
                file_conn.close()


class TestPolymorphicNotices(unittest.TestCase):
    def test_ntfy_notice_sends_push_with_default_and_env_config(self) -> None:
        alert = Alert(
            kind="UPCOMING_DOSE",
            message="Creatine için yaklaşan doz.",
            next_step="Saat 20:00'de 5 gram Creatine alın.",
            supplement_id=7,
            supplement_name="Creatine",
        )

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NTFY_TOPIC", None)
            os.environ.pop("NTFY_SERVER", None)
            with patch("notifier.requests.post", return_value=mock_resp) as mock_post:
                notice = build_notifier()
                self.assertIsInstance(notice, NtfyNotice)
                ack = notice.send(alert)
                self.assertTrue(ack.startswith("NTFY "))
                mock_post.assert_called_once()
                call_args, call_kwargs = mock_post.call_args
                self.assertEqual(call_args[0], f"{DEFAULT_NTFY_SERVER}/{DEFAULT_NTFY_TOPIC}")
                self.assertEqual(call_kwargs["timeout"], 5.0)
                self.assertEqual(call_kwargs["headers"]["Title"], "Supplement Tracker [UPCOMING_DOSE]")
                self.assertEqual(call_kwargs["headers"]["Priority"], "default")
                self.assertIn(b"ALERT [UPCOMING_DOSE]", call_kwargs["data"])

        # Custom NTFY_TOPIC & NTFY_SERVER from environment
        with patch.dict(
            os.environ,
            {"NTFY_TOPIC": "custom-topic-42", "NTFY_SERVER": "https://ntfy.example.org/"},
            clear=False,
        ):
            with patch("notifier.requests.post", return_value=mock_resp) as mock_post:
                custom_notice = NtfyNotice()
                self.assertEqual(custom_notice.endpoint, "https://ntfy.example.org/custom-topic-42")
                custom_notice.send(alert)
                self.assertEqual(
                    mock_post.call_args[0][0],
                    "https://ntfy.example.org/custom-topic-42",
                )

    def test_ntfy_notice_falls_back_to_console_on_network_timeout_or_http_error(self) -> None:
        alert = Alert(
            kind="MISSED_DOSE",
            message="Creatine günlük dozu kaçırıldı.",
            next_step="Yarınki dozu zamanında alın.",
            supplement_id=1,
            supplement_name="Creatine",
        )

        # Case 1: Network timeout / connection error
        out_buf = StringIO()
        warn_buf = StringIO()
        with patch("notifier.requests.post", side_effect=requests.Timeout("timed out")):
            notice = NtfyNotice(
                fallback=ConsoleNotice(out_buf),
                warning_stream=warn_buf,
            )
            ack1 = notice.send(alert)
            self.assertTrue(ack1.startswith("FALLBACK->CONSOLE "))
            self.assertIn("ALERT [MISSED_DOSE]", out_buf.getvalue())
            self.assertIn("ConsoleNotice", warn_buf.getvalue())

        # Case 2: HTTP 500 error via raise_for_status()
        out_buf2 = StringIO()
        warn_buf2 = StringIO()
        bad_resp = MagicMock()
        bad_resp.raise_for_status.side_effect = requests.HTTPError("500 Server Error")
        with patch("notifier.requests.post", return_value=bad_resp):
            notice2 = NtfyNotice(
                fallback=ConsoleNotice(out_buf2),
                warning_stream=warn_buf2,
            )
            ack2 = notice2.send(alert)
            self.assertTrue(ack2.startswith("FALLBACK->CONSOLE "))
            self.assertIn("ALERT [MISSED_DOSE]", out_buf2.getvalue())


class TestCliRigorSimStepAndDemo30d(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = StringIO(), StringIO()
        with (
            patch("notifier.requests.post", side_effect=requests.ConnectionError("offline test")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_zero_traceback_on_invalid_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "rigor.db")
            self._run_cli(["--db", db, "init"])
            self._run_cli(["--db", db, "add", "Creatine", "--stock", "150", "--dose", "5", "--time", "20:00"])

            bad_invocations = [
                ["--db", db, "add", "Bad1", "--stock", "-5"],
                ["--db", db, "add", "Bad2", "--stock", "abc"],
                ["--db", db, "add", "Bad3", "--stock", "10", "--dose", "0"],
                ["--db", db, "restock", "Creatine", "0"],
                ["--db", db, "restock", "Creatine", "-3"],
                ["--db", db, "take", "Creatine", "--date", "30-11-2026"],
                ["--db", db, "sim-step", "--at", "2026-99-99 99:99"],
                ["--db", db, "demo-30d", "--supplement", "Creatine", "--days", "0"],
                ["--db", db, "demo-30d", "--supplement", "Creatine", "--adherence", "-0.2"],
                ["--db", db, "demo-30d", "--supplement", "Creatine", "--adherence", "1.5"],
                ["--db", db, "demo-30d", "--supplement", "Creatine", "--adherence", "abc"],
                ["--db", db, "demo-30d", "--supplement", "UnknownProduct"],
                ["--db", db, "update", "Creatine", "--time", "09:00", "--clear-time"],
                ["--db", db, "backup", db],
                ["--db", str(Path(tmp) / "nonexistent_dir_xyz" / "a.db"), "init"],
                ["--db", db, "backup", str(Path(tmp) / "no_dir_xyz" / "out.db")],
            ]
            for argv in bad_invocations:
                code, out, err = self._run_cli(argv)
                self.assertEqual(code, 1, f"Expected exit 1 for {argv}, got {code} (out={out}, err={err})")
                self.assertNotIn("Traceback", out + err, f"Traceback leaked for {argv}")

    def test_cli_sim_step_and_demo_30d_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "e2e.db")

            # Clean init -> empty
            code, _, _ = self._run_cli(["--db", db, "init"])
            self.assertEqual(code, 0)

            # Dynamic add with --dose alias & auto 10% threshold (150 -> 15)
            code, out, _ = self._run_cli([
                "--db", db, "add", "Creatine",
                "--stock", "150", "--unit", "gram",
                "--dose", "5", "--time", "20:00",
                "--ingredients", "Creatine:1000:mg",
            ])
            self.assertEqual(code, 0)
            self.assertIn("eşik <= 15", out)

            # sim-step at 19:00 -> UPCOMING_DOSE alert
            code, out, _ = self._run_cli(["--db", db, "sim-step", "--at", "2026-11-30 19:00"])
            self.assertEqual(code, 0)
            self.assertIn("ALERT [UPCOMING_DOSE]", out)

            # sim-step at 21:00 -> MISSED_DOSE alert + MISSED logged
            code, out, _ = self._run_cli(["--db", db, "sim-step", "--at", "2026-11-30 21:00"])
            self.assertEqual(code, 0)
            self.assertIn("ALERT [MISSED_DOSE]", out)
            self.assertIn("MISSED kaydedildi", out)

            # demo-30d on fresh supplement
            self._run_cli([
                "--db", db, "add", "Omega3",
                "--stock", "60", "--unit", "softgel",
                "--dose", "2", "--time", "09:00",
            ])
            code, out, _ = self._run_cli([
                "--db", db, "demo-30d",
                "--supplement", "Omega3",
                "--days", "30",
                "--adherence", "0.8",
                "--start-date", "2026-10-01",
                "--seed", "42",
            ])
            self.assertEqual(code, 0)
            self.assertIn("30 GÜNLÜK SİMÜLASYON İSTATİSTİK ÖZETİ", out)
            self.assertIn("Alınan Doz (TAKEN)    : 24 gün (48 softgel)", out)
            self.assertIn("Kaçırılan Gün (MISSED): 6 gün", out)
            self.assertIn("%80", out)

            # Dynamic remove cleans everything without FK errors
            code, out, _ = self._run_cli(["--db", db, "remove", "Omega3"])
            self.assertEqual(code, 0)
            self.assertIn("Silindi", out)


class TestFlaskWebLayer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "web_test.db"
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_web_dynamic_crud_and_30d_stats_display(self) -> None:
        self.assertEqual(self.client.get("/api/supplements").get_json(), [])

        # Add Creatine via API (omitting low_stock_threshold -> auto 10% = 15)
        add_resp = self.client.post(
            "/add",
            json={
                "name": "Creatine",
                "stock_qty": 150,
                "unit": "gram",
                "daily_dose": 5,
                "schedule_time": "20:00",
            },
        )
        self.assertEqual(add_resp.status_code, 201)
        self.assertEqual(add_resp.get_json()["supplement"]["low_stock_threshold"], 15)

        # Run 30-day simulation through the shared service on the same SQLite DB
        conn = connect(self.db_path)
        try:
            svc = SupplementService(SqliteSupplementRepository(conn))
            svc.run_demo_simulation(
                "Creatine",
                days=30,
                adherence=0.8,
                start_date="2026-10-01",
                seed=42,
                notify=False,
            )
        finally:
            conn.close()

        # Verify Flask dashboard & /api/stats display the 30-day history & adherence stats
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("Kullanım İstatistikleri", html)
        self.assertIn("ALINDI (TAKEN)", html)
        self.assertIn("ALINMADI (MISSED)", html)
        self.assertIn("%80", html)

        stats_resp = self.client.get("/api/stats")
        self.assertEqual(stats_resp.status_code, 200)
        stats_data = stats_resp.get_json()
        self.assertEqual(len(stats_data), 1)
        self.assertEqual(stats_data[0]["taken_logs"], 24)
        self.assertEqual(stats_data[0]["missed_days"], 6)
        self.assertEqual(stats_data[0]["adherence_pct"], 80.0)

        # Delete Creatine cleanly from web API
        del_resp = self.client.delete("/api/supplements/Creatine")
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(self.client.get("/supplements/Creatine").status_code, 404)

    def test_web_malformed_json_returns_400_and_slash_name_works(self) -> None:
        for ep in ("/add", "/take", "/restock", "/remove"):
            resp = self.client.post(ep, data="{bad json", content_type="application/json")
            self.assertEqual(resp.status_code, 400, f"Expected 400 for malformed JSON on {ep}")

        add_resp = self.client.post("/add", json={"name": "A/B Complex", "stock_qty": 10})
        self.assertEqual(add_resp.status_code, 201)
        self.assertEqual(self.client.get("/supplements/A/B Complex").status_code, 200)
        self.assertEqual(self.client.delete("/api/supplements/A/B Complex").status_code, 200)


if __name__ == "__main__":
    unittest.main()
