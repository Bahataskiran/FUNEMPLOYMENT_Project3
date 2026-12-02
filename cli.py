"""Command-Line Interface (CLI) for Supplement & Med Tracker (COE203).

Features:
- Strictly argparse-driven (zero interactive `input()` loops)
- Clean empty initialization (`init`) with zero hard-coded products
- Full dynamic inventory management: `add`, `remove` (`delete`), `restock`, `update`
- Hour-based time simulation (`sim-step --at "YYYY-MM-DD HH:MM"`)
- Automated 30-day simulation & statistics report (`demo-30d`)
- Polymorphic alert dispatch through notifier.py (NtfyNotice + ConsoleNotice fallback)
- Daily/weekly reports (`report [--weekly]`) and online backup / SQL dump (`backup [--sql]`)
- Strict zero-traceback error handling with clean Turkish messages and safe exit code 1
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from typing import NoReturn

from database import backup_database, connect, dump_database_sql, init_schema
from models import (
    Outcome,
    default_low_stock_threshold,
    now_iso_date,
    parse_ingredients_spec,
    resolve_reference_datetime,
    resolve_user_db_path,
    validate_iso_date,
    validate_iso_datetime,
    validate_username,
)
from notifier import build_notice_channels
from repository import SqliteSupplementRepository, UNSET
from service import SupplementService


class _CliInputError(Exception):
    """Internal exception used to convert argparse errors into clean exit code 1."""


class StrictArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that emits concise Turkish errors without tracebacks."""

    def error(self, message: str) -> NoReturn:
        raise _CliInputError(f"Geçersiz komut veya parametre: {message}")


def _parse_positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"'{raw}' geçerli bir tam sayı değil."
        ) from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(
            f"Pozitif bir tam sayı girilmelidir (girilen: {value})."
        )
    return value


def _parse_non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"'{raw}' geçerli bir tam sayı değil."
        ) from exc
    if value < 0:
        raise argparse.ArgumentTypeError(
            f"0 veya pozitif bir tam sayı girilmelidir (girilen: {value})."
        )
    return value


def _parse_adherence_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"'{raw}' geçerli bir ondalık sayı değil (örn. 0.8)."
        ) from exc
    if not (0.0 <= value <= 1.0):
        raise argparse.ArgumentTypeError(
            f"Uyum oranı 0.0 ile 1.0 arasında olmalıdır (girilen: {value})."
        )
    return value


def build_parser() -> StrictArgumentParser:
    parser = StrictArgumentParser(
        prog="cli.py",
        description="Supplement & Med Tracker CLI (COE203)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite veritabanı dosya yolu (varsayılan: tracker.db)",
    )
    parser.add_argument(
        "--user",
        default=None,
        help="Tek kelimelik kullanıcı adı; users/<username>.db dosyasını açar/oluşturur",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init (always starts completely empty)
    sub.add_parser(
        "init",
        help="Boş STRICT SQLite tablolarını (FOREIGN KEY aktif) oluşturur",
    )

    # add
    p_add = sub.add_parser("add", help="Envantere yeni takviye ekler")
    p_add.add_argument("name", help="Benzersiz takviye adı (örn. Creatine)")
    p_add.add_argument(
        "--stock",
        type=_parse_non_negative_int,
        required=True,
        help="Başlangıç stok miktarı (0 veya pozitif tam sayı)",
    )
    p_add.add_argument("--unit", default="tablet", help="Birim (tablet, capsule, scoop, gram...)")
    p_add.add_argument(
        "--daily-dose",
        "--dose",
        dest="daily_dose",
        type=_parse_positive_int,
        default=1,
        help="Günlük planlanan doz miktarı (varsayılan: 1)",
    )
    p_add.add_argument(
        "--time",
        dest="schedule_time",
        default=None,
        help="Opsiyonel günlük kullanım saati (HH:MM, örn. 20:00)",
    )
    p_add.add_argument(
        "--threshold",
        type=_parse_non_negative_int,
        default=None,
        help="Kritik stok uyarı eşiği (belirtilmezse başlangıç stoğunun %%10'u otomatik hesaplanır)",
    )
    p_add.add_argument("--notes", default=None, help="Opsiyonel not")
    p_add.add_argument(
        "--ingredients",
        default="",
        help="Virgülle ayrılmış 'Ad:Miktar:Birim' (örn. 'Creatine:5000:mg')",
    )

    # remove / delete
    p_remove = sub.add_parser(
        "remove",
        aliases=["delete"],
        help="Bir takviyeyi ve bağlı tüm kayıtlarını tek transaction içinde siler",
    )
    p_remove.add_argument("name", help="Silinecek takviye adı")

    # restock
    p_restock = sub.add_parser("restock", help="Mevcut bir takviyenin stoğuna miktar ekler")
    p_restock.add_argument("name", help="Takviye adı")
    p_restock.add_argument(
        "qty",
        type=_parse_positive_int,
        help="Eklenecek miktar (pozitif tam sayı)",
    )

    # update
    p_update = sub.add_parser("update", help="Mevcut takviyenin günlük doz/saat/eşik bilgisini günceller")
    p_update.add_argument("name", help="Takviye adı")
    p_update.add_argument(
        "--daily-dose",
        "--dose",
        dest="daily_dose",
        type=_parse_positive_int,
        default=None,
        help="Yeni günlük doz (pozitif tam sayı)",
    )
    p_update.add_argument(
        "--time",
        dest="schedule_time",
        default=None,
        help="Yeni kullanım saati (HH:MM)",
    )
    p_update.add_argument(
        "--clear-time",
        action="store_true",
        help="Kullanım saatini temizler",
    )
    p_update.add_argument(
        "--threshold",
        type=_parse_non_negative_int,
        default=None,
        help="Yeni kritik stok eşiği",
    )
    p_update.add_argument("--unit", default=None, help="Yeni birim adı")
    p_update.add_argument("--notes", default=None, help="Yeni not")

    # take
    p_take = sub.add_parser("take", help="TAKEN doz kaydı ekler, stok düşer ve uyarıları bildirir")
    p_take.add_argument("name", help="Takviye adı")
    p_take.add_argument(
        "qty",
        type=_parse_positive_int,
        nargs="?",
        default=None,
        help="Alınan doz miktarı (belirtilmezse ürünün günlük dozu kullanılır)",
    )
    p_take.add_argument("--date", default=None, help="Simülasyon tarihi (YYYY-MM-DD)")
    p_take.add_argument("--at", default=None, help="Simülasyon tarih/saati (YYYY-MM-DD HH:MM)")
    p_take.add_argument("--note", default=None, help="Opsiyonel kullanım notu")

    # sim-step (hour-based time simulation)
    p_sim = sub.add_parser(
        "sim-step",
        help="Verilen saate göre yaklaşan (1 saat öncesi) veya kaçırılan (MISSED) dozları analiz edip bildirir",
    )
    p_sim.add_argument(
        "--at",
        required=True,
        help="Simüle edilen tarih ve saat (YYYY-MM-DD HH:MM)",
    )
    p_sim.add_argument(
        "--supplement",
        default=None,
        help="Opsiyonel: yalnızca belirli bir takviyeyi kontrol et",
    )

    # demo-30d (single-command multi-day simulation + statistics)
    p_demo = sub.add_parser(
        "demo-30d",
        help="İnteraktif bekleme olmadan çok günlük (varsayılan 30 gün) kullanım simülasyonu ve istatistik raporu üretir",
    )
    p_demo.add_argument(
        "--supplement",
        required=True,
        help="Simüle edilecek mevcut takviyenin adı (örn. Creatine)",
    )
    p_demo.add_argument(
        "--days",
        type=_parse_positive_int,
        default=30,
        help="Simüle edilecek gün sayısı (varsayılan: 30)",
    )
    p_demo.add_argument(
        "--adherence",
        type=_parse_adherence_float,
        default=0.80,
        help="Hedef kullanım uyum oranı, 0.0–1.0 arası (varsayılan: 0.80)",
    )
    p_demo.add_argument(
        "--start-date",
        default=None,
        help="Opsiyonel başlangıç tarihi (YYYY-MM-DD; varsayılan: bugün - (gün - 1))",
    )
    p_demo.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Opsiyonel rastgelelik tohumu (tekrarlanabilir sunum/test için)",
    )

    # status
    p_status = sub.add_parser("status", help="Envanteri, tahmini kalan günleri ve son kayıtları gösterir")
    p_status.add_argument("--date", default=None, help="Simülasyon tarihi (YYYY-MM-DD)")
    p_status.add_argument("--at", default=None, help="Simülasyon tarih/saati (YYYY-MM-DD HH:MM)")
    p_status.add_argument(
        "--limit",
        type=_parse_positive_int,
        default=10,
        help="Gösterilecek son kayıt sayısı (varsayılan: 10)",
    )

    # check
    p_check = sub.add_parser(
        "check",
        help="Kritik stok, geciken doz ve üst limit uyarılarını kontrol edip notifier üzerinden bildirir",
    )
    p_check.add_argument("--date", default=None, help="Simülasyon tarihi (YYYY-MM-DD)")
    p_check.add_argument("--at", default=None, help="Simülasyon tarih/saati (YYYY-MM-DD HH:MM)")
    p_check.add_argument(
        "--notify",
        action="store_true",
        help="Bildirimleri NtfyNotice (ağ hatasında ConsoleNotice fallback) üzerinden gönderir (varsayılan olarak etkindir)",
    )

    # lookup
    p_lookup = sub.add_parser("lookup", help="Takviye veya etken madde çift yönlü araması")
    p_lookup.add_argument("term", help="Takviye veya etken madde adı")

    # report
    p_report = sub.add_parser("report", help="Günlük etken madde / eksik doz veya 7 günlük uyum raporu")
    p_report.add_argument(
        "--date",
        default=None,
        help="Hedef tarih (YYYY-MM-DD, varsayılan: bugün)",
    )
    p_report.add_argument(
        "--weekly",
        action="store_true",
        help="Son 7 günlük uyum özet raporunu gösterir",
    )

    # backup
    p_backup = sub.add_parser("backup", help="Çevrimiçi SQLite yedeği veya SQL dump oluşturur")
    p_backup.add_argument("dest", help="Hedef yedek dosya yolu (.db veya --sql ile .sql)")
    p_backup.add_argument(
        "--sql",
        action="store_true",
        help="conn.iterdump() kullanarak okunabilir .sql dökümü oluşturur",
    )

    return parser


def _run_command(args: argparse.Namespace) -> int:
    if args.db is not None and args.user is not None:
        raise ValueError(
            "--db ve --user parametreleri aynı anda kullanılamaz; lütfen yalnızca birini belirtin."
        )
    active_user: str | None = None
    if args.user is not None:
        active_user = validate_username(args.user)
        db_target = str(resolve_user_db_path(active_user))
    else:
        db_target = args.db if args.db is not None else "tracker.db"

    conn = connect(db_target)
    try:
        if args.command == "init":
            init_schema(conn)
            print(f"Temiz veritabanı şeması oluşturuldu (STRICT + FOREIGN KEY): '{db_target}'.")
            return 0

        init_schema(conn)
        repo = SqliteSupplementRepository(conn)
        service = SupplementService(repo=repo)

        def _restock_qty_for(supp_name: str) -> int | None:
            supp = service.get_supplement(supp_name)
            return service.suggest_restock_qty(supp) if supp is not None else None

        def _channels():
            return build_notice_channels(
                use_ntfy=True,
                stream=sys.stdout,
                user=active_user,
                restock_qty_resolver=_restock_qty_for,
            )

        if args.command == "add":
            ingredients = parse_ingredients_spec(args.ingredients)
            threshold = (
                args.threshold
                if args.threshold is not None
                else default_low_stock_threshold(args.stock)
            )
            outcome, message, _ = service.add_supplement(
                name=args.name,
                stock_qty=args.stock,
                unit=args.unit,
                daily_dose=args.daily_dose,
                schedule_time=args.schedule_time,
                low_stock_threshold=threshold,
                notes=args.notes,
                ingredients=ingredients,
            )
            print(message)
            return 0 if outcome == Outcome.OK else 1

        if args.command in ("remove", "delete"):
            outcome, message = service.remove_supplement(args.name)
            print(message)
            return 0 if outcome == Outcome.OK else 1

        if args.command == "restock":
            outcome, message, _ = service.restock_supplement(args.name, args.qty)
            print(message)
            return 0 if outcome == Outcome.OK else 1

        if args.command == "update":
            if args.clear_time and args.schedule_time is not None:
                raise ValueError("--time ve --clear-time parametreleri aynı anda kullanılamaz.")
            if (
                args.daily_dose is None
                and args.schedule_time is None
                and not args.clear_time
                and args.threshold is None
                and args.unit is None
                and args.notes is None
            ):
                raise ValueError(
                    "Güncellemek için en az bir alan belirtmelisiniz (--dose, --time, --clear-time, --threshold, --unit, --notes)."
                )
            sched_arg = (
                None
                if args.clear_time
                else (args.schedule_time if args.schedule_time is not None else UNSET)
            )
            outcome, message, _ = service.update_supplement(
                args.name,
                daily_dose=args.daily_dose if args.daily_dose is not None else UNSET,
                schedule_time=sched_arg,
                low_stock_threshold=args.threshold if args.threshold is not None else UNSET,
                unit=args.unit if args.unit is not None else UNSET,
                notes=args.notes if args.notes is not None else UNSET,
            )
            print(message)
            return 0 if outcome == Outcome.OK else 1

        if args.command == "take":
            taken_at = resolve_reference_datetime(args.date, args.at)
            result = service.take_supplement(
                name=args.name,
                dose_qty=args.qty,
                taken_at=taken_at,
                note=args.note,
            )
            print(result.message)
            if result.alerts:
                channels = _channels()
                acks = service.dispatch_alerts(result.alerts, channels=channels)
                for ack in acks:
                    if ack.startswith("NTFY "):
                        print(f"[ntfy.sh] {ack[5:]}")
            return 0 if result.outcome == Outcome.OK else 1

        if args.command == "sim-step":
            ref_at = validate_iso_datetime(args.at)
            channels = _channels()
            outcome, items, alerts, acks = service.run_sim_step(
                reference_at=ref_at,
                supplement_name=args.supplement,
                notify=True,
                channels=channels,
            )
            for ack in acks:
                if ack.startswith("NTFY "):
                    print(f"[ntfy.sh] {ack[5:]}")
            if outcome == Outcome.NOT_FOUND:
                print(f"'{args.supplement}' adlı takviye bulunamadı.", file=sys.stderr)
                return 1
            if not items:
                print("Envanterde simüle edilecek takviye yok. Önce `add` ile takviye ekleyin.")
                return 0

            action_labels = {
                "COMPLETED": "TAMAMLANDI (TAKEN)",
                "UPCOMING": "YAKLAŞAN DOZ (1 saat içi)",
                "MISSED_RECORDED": "KAÇIRILDI (MISSED kaydedildi)",
                "MISSED_ALREADY_RECORDED": "KAÇIRILDI (MISSED zaten mevcut)",
                "PENDING": "BEKLİYOR",
                "UNSCHEDULED": "SAAT TANIMSIZ",
            }
            print(f"=== ZAMAN SİMÜLASYONU ADIMI ({ref_at}) ===")
            for item in items:
                supp = item.supplement
                sched = supp.schedule_time or "-"
                label = action_labels.get(item.action, item.action)
                print(
                    f"  - {supp.name} (plan: {sched}, bugün: {item.taken_today}/{supp.daily_dose} "
                    f"{supp.unit}, stok: {supp.stock_qty}) -> {label}"
                )
            if not alerts:
                print("Bu saat için tetiklenen uyarı yok.")
            else:
                print(f"Toplam {len(alerts)} bildirim tetiklendi.")
            return 0

        if args.command == "demo-30d":
            channels = _channels()
            outcome, msg, rep = service.run_demo_simulation(
                supplement_name=args.supplement,
                days=args.days,
                adherence=args.adherence,
                start_date=args.start_date,
                seed=args.seed,
                notify=True,
                channels=channels,
            )
            if outcome != Outcome.OK or rep is None:
                print(f"Hata: {msg}", file=sys.stderr)
                return 1

            print(f"\n=== {rep.days_simulated} GÜNLÜK SİMÜLASYON İSTATİSTİK ÖZETİ ===")
            print(f"Takviye               : {rep.supplement_name} (günlük doz: {rep.daily_dose} {rep.unit})")
            print(f"Simülasyon Dönemi     : {rep.start_date} .. {rep.end_date} ({rep.days_simulated} gün)")
            print(f"Toplam Planlanan Doz  : {rep.days_simulated} gün ({rep.planned_total_units} {rep.unit})")
            print(f"Alınan Doz (TAKEN)    : {rep.taken_days} gün ({rep.taken_total_units} {rep.unit})")
            print(f"Kaçırılan Gün (MISSED): {rep.missed_days} gün (stok yetersizliği kaynaklı: {rep.stockout_days} gün)")
            if rep.missed_dates:
                print(f"Pas Geçilen Tarihler  : {', '.join(rep.missed_dates)}")
            else:
                print("Pas Geçilen Tarihler  : Yok")
            print(f"Uyum Yüzdesi          : %{rep.adherence_pct:g}")
            stock_state = (
                "TÜKENDİ"
                if rep.remaining_stock == 0
                else ("KRİTİK" if rep.remaining_stock <= rep.low_stock_threshold else "NORMAL")
            )
            print(
                f"Kalan Stok            : {rep.remaining_stock} {rep.unit} "
                f"(kritik eşik <= {rep.low_stock_threshold}) [{stock_state}]"
            )
            if rep.alerts:
                print(f"Uyarı Özeti           : {len(rep.alerts)} kritik/stok uyarısı üretildi.")
            else:
                print("Uyarı Özeti           : Kritik stok uyarısı oluşmadı.")
            return 0

        if args.command == "status":
            ref_at = resolve_reference_datetime(
                args.date,
                args.at,
                default_time_for_date="23:59:00",
            )
            statuses = service.get_inventory_status(ref_at)
            if not statuses:
                print("Envanterde henüz takviye yok. 'add' komutuyla yeni takviye ekleyebilirsiniz.")
                return 0

            print(f"=== ENVANTER DURUMU ({ref_at}) ===")
            for st in statuses:
                supp = st.supplement
                stock_flag = "TÜKENDİ" if supp.stock_qty == 0 else ("KRİTİK" if supp.is_low_stock else "NORMAL")
                dose_map = {
                    "COMPLETED": "TAMAMLANDI",
                    "PENDING": "BEKLİYOR",
                    "OVERDUE": "GECİKMİŞ",
                }
                dose_label = dose_map.get(st.dose_status, st.dose_status)
                sched_text = f", saat: {supp.schedule_time}" if supp.schedule_time else ""
                gap_text = (
                    f", son alım: {st.last_taken_at} ({st.days_since_last_intake} gün önce)"
                    if st.last_taken_at
                    else ", son alım: yok"
                )
                ing_text = ", ".join(
                    f"{i.ingredient_name} {i.amount_per_unit:g} {i.unit}"
                    for i in supp.ingredients
                ) or "belirtilmedi"
                print(
                    f"[{supp.id}] {supp.name}: {supp.stock_qty} {supp.unit} "
                    f"(günlük: {supp.daily_dose}, ~{st.estimated_days_remaining:g} gün, "
                    f"eşik <= {supp.low_stock_threshold}) [{stock_flag}]"
                )
                print(
                    f"    Bugün: {st.taken_today}/{supp.daily_dose} [{dose_label}]{sched_text}{gap_text}"
                )
                print(f"    İçerik: {ing_text}")

            logs = service.list_recent_logs(limit=args.limit)
            print("\n=== SON KULLANIM KAYITLARI ===")
            if not logs:
                print("  (henüz kullanım kaydı yok)")
            else:
                for log in logs:
                    note_suffix = f" | not: {log.note}" if log.note else ""
                    qty_text = f"x{log.dose_qty}" if log.status == "TAKEN" else "x0"
                    print(
                        f"  #{log.id} [{log.status}] {log.taken_at} — {log.supplement_name} {qty_text}{note_suffix}"
                    )
            return 0

        if args.command == "check":
            ref_at = resolve_reference_datetime(
                args.date,
                args.at,
                default_time_for_date="23:59:00",
            )
            channels = _channels()
            statuses, alerts, acks = service.check_alerts(
                reference_at=ref_at,
                notify=True,
                channels=channels,
            )
            for ack in acks:
                if ack.startswith("NTFY "):
                    print(f"[ntfy.sh] {ack[5:]}")
            if not statuses:
                print("Envanterde kontrol edilecek takviye yok.")
                return 0
            if not alerts:
                print(f"Kontrol tamamlandı ({ref_at}): Uyarı yok; tüm stok ve dozlar güncel.")
                return 0
            print(f"Toplam {len(alerts)} uyarı tespit edildi ({ref_at}).")
            return 0

        if args.command == "lookup":
            info = service.lookup_term(args.term)
            supp = info["as_supplement"]
            containing = info["as_ingredient_in"]

            if supp is None and not containing:
                print(f"'{args.term}' ile eşleşen takviye veya etken madde bulunamadı.")
                return 1

            if supp is not None:
                print(f"Takviye '{supp.name}' ({supp.stock_qty} {supp.unit}, günlük doz: {supp.daily_dose}):")
                if supp.ingredients:
                    for ing in supp.ingredients:
                        print(f"  - {ing.ingredient_name}: {ing.amount_per_unit:g} {ing.unit}")
                else:
                    print("  - (etken madde kaydı yok)")

            if containing:
                print(f"'{info['term']}' içeren takviyeler:")
                for supp_name, amount, unit in containing:
                    print(f"  - {supp_name} (birim başına {amount:g} {unit})")
            return 0

        if args.command == "report":
            target_date = validate_iso_date(args.date) if args.date is not None else now_iso_date()
            if args.weekly:
                rep = service.get_weekly_adherence_report(target_date)
                print(f"=== HAFTALIK UYUM RAPORU ({rep['start_date']} .. {rep['end_date']}) ===")
                print(f"Toplam kayıt: {rep['total_logs']}")
                supps = rep["supplements"]
                if not supps:
                    print("Envanterde takviye bulunamadı.")
                    return 0
                for item in supps:
                    print(
                        f"  - {item['name']}: {item['taken_7d']}/{item['expected_7d']} {item['unit']} "
                        f"({item['active_days']}/7 gün alındı, {item['missed_logs_7d']} MISSED, "
                        f"uyum: %{item['adherence_pct']:g}, kalan stok: {item['stock_qty']} ~{item['estimated_days_remaining']:g} gün)"
                    )
                return 0

            print(f"=== GÜNLÜK RAPOR ({target_date}) ===")
            rows = service.get_daily_ingredient_summary(target_date)
            if not rows:
                print("Etken madde alımı: Bu tarihte kayıtlı alım yok.")
            else:
                print("Etken Madde Özeti:")
                for row in rows:
                    if row["upper_limit"] is not None:
                        print(
                            f"  - {row['ingredient_name']}: {row['total_amount']:g} / "
                            f"{row['upper_limit']:g} {row['unit']} (%{row['percent_of_limit']:g}) [{row['status']}]"
                        )
                    else:
                        print(
                            f"  - {row['ingredient_name']}: {row['total_amount']:g} {row['unit']} [LİMİT TANIMSIZ]"
                        )

            missing = service.get_missing_daily_supplements(target_date)
            print("Eksik Kalan Günlük Takviyeler:", ", ".join(missing) if missing else "Yok (tümü tamamlandı)")
            return 0

        if args.command == "backup":
            if args.sql:
                dest = dump_database_sql(conn, args.dest)
                print(f"SQL dökümü oluşturuldu: '{dest}'.")
            else:
                dest = backup_database(conn, args.dest)
                print(f"Çevrimiçi SQLite yedeği oluşturuldu: '{dest}'.")
            return 0

        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    """Entry point with strict zero-traceback error handling."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return _run_command(args)
    except KeyboardInterrupt:
        print("\nİşlem kullanıcı tarafından iptal edildi.", file=sys.stderr)
        return 1
    except _CliInputError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Geçersiz girdi: {exc}", file=sys.stderr)
        return 1
    except (FileNotFoundError, IsADirectoryError, PermissionError, OSError) as exc:
        print(f"Dosya/dizin hatası: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"Veritabanı hatası: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - strict zero-traceback guarantee
        print(f"Beklenmeyen hata: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
