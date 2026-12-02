"""Minimal Flask web interface sharing the exact same SupplementService as cli.py.

Architecture notes:
- Web routes delegate all business rules to SupplementService (no raw SQL here).
- Named Outcome enum values map cleanly to HTTP status codes (200 / 201 / 400 / 404 / 409).
- Per-request SQLite connection via flask.g + teardown_appcontext.
- Simple multi-user login/sign-in using single-word usernames backed by users/<username>.db.
- Interactive ntfy.sh action webhook endpoints:
  POST /api/ntfy/take, /api/ntfy/snooze, /api/ntfy/skip, /api/ntfy/restock.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)

from database import connect, init_schema
from models import (
    Alert,
    ISO_DATETIME_FMT,
    Outcome,
    default_low_stock_threshold,
    parse_ingredients_spec,
    resolve_reference_datetime,
    resolve_user_db_path,
    validate_username,
)
from notifier import (
    DEFAULT_SNOOZE_MINUTES,
    NtfyNotice,
    resolve_user_ntfy_topic,
)
from repository import SqliteSupplementRepository
from service import SupplementService


OUTCOME_HTTP_STATUS: dict[Outcome, int] = {
    Outcome.OK: 200,
    Outcome.INVALID_INPUT: 400,
    Outcome.NOT_FOUND: 404,
    Outcome.INSUFFICIENT_STOCK: 409,
    Outcome.ALREADY_EXISTS: 409,
}

UNIT_CHOICES: list[tuple[str, str]] = [
    ("tablet", "Tablet"),
    ("capsule", "Kapsül"),
    ("softgel", "Softgel"),
    ("scoop", "Ölçek (Scoop)"),
    ("ml", "ml (Sıvı / Şurup)"),
    ("damla", "Damla"),
    ("saşe", "Saşe / Paket"),
    ("gram", "Gram"),
]

SCHEDULE_TIME_CHOICES: list[str] = [
    f"{hour:02d}:{minute:02d}"
    for hour in range(24)
    for minute in (0, 30)
]


LOGIN_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Sign In — Supplement &amp; Med Tracker</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 520px; margin: 4rem auto; padding: 0 1rem; color: #1f2937; }
    .card { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 10px; padding: 1.5rem; }
    h1 { margin-top: 0; font-size: 1.5rem; }
    label { display: flex; flex-direction: column; gap: 0.35rem; font-weight: 600; font-size: 0.9rem; }
    input[type=text] { padding: 0.55rem 0.65rem; border: 1px solid #cbd5e1; border-radius: 6px; font: inherit; background: #fff; }
    button.primary { margin-top: 0.9rem; padding: 0.55rem 1rem; border: 1px solid #2563eb; border-radius: 6px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }
    .note { margin-top: 0.6rem; font-size: 0.85rem; color: #4b5563; background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px; padding: 0.6rem 0.75rem; }
    .notice-err { background: #fff7ed; border: 1px solid #fb923c; color: #9a3412; border-radius: 6px; padding: 0.65rem 0.8rem; margin-bottom: 1rem; font-size: 0.9rem; }
    .user-chips { display: flex; flex-wrap: wrap; gap: 0.4rem; margin-top: 0.5rem; }
    .chip-btn { padding: 0.3rem 0.65rem; border: 1px solid #cbd5e1; border-radius: 999px; background: #fff; cursor: pointer; font-size: 0.84rem; }
    .muted { color: #6b7280; font-size: 0.85rem; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Supplement &amp; Med Tracker</h1>
    <p class="muted">Enter a username to open your personal SQLite inventory (<code>users/&lt;username&gt;.db</code>) or create a new one automatically.</p>

    {% if error_message %}
      <div class="notice-err">{{ error_message }}</div>
    {% endif %}

    <form method="post" action="{{ url_for('login_view') }}">
      <label>Username
        <input type="text" name="username" placeholder="e.g. baha" pattern="[a-zA-Z0-9_-]{2,24}" required autofocus>
      </label>
      <div class="note">
        Over-simplified for now (single-word username without spaces; no password required).
      </div>
      <button class="primary" type="submit">Continue</button>
    </form>

    {% if existing_users %}
      <div style="margin-top: 1.25rem;">
        <div class="muted">Existing local users:</div>
        <div class="user-chips">
          {% for uname in existing_users %}
            <form method="post" action="{{ url_for('login_view') }}" style="margin:0;">
              <input type="hidden" name="username" value="{{ uname }}">
              <button class="chip-btn" type="submit">{{ uname }}</button>
            </form>
          {% endfor %}
        </div>
      </div>
    {% endif %}
  </div>
</body>
</html>
"""


DASHBOARD_TEMPLATE = """<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <title>Supplement &amp; Med Tracker</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 1060px; margin: 2rem auto; padding: 0 1rem; color: #1f2937; }
    h1, h2 { margin-bottom: 0.5rem; }
    .topbar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.75rem; background: #f3f4f6; border: 1px solid #e5e7eb; border-radius: 8px; padding: 0.6rem 0.9rem; margin-bottom: 1rem; font-size: 0.88rem; }
    .topbar-meta { display: flex; gap: 0.9rem; flex-wrap: wrap; align-items: center; }
    table { width: 100%; border-collapse: collapse; margin: 0.8rem 0 2rem; font-size: 0.93rem; }
    th, td { border: 1px solid #d1d5db; padding: 0.5rem 0.65rem; text-align: left; vertical-align: middle; }
    th { background: #f3f4f6; }
    .badge { padding: 0.15rem 0.45rem; border-radius: 4px; font-size: 0.78rem; font-weight: 600; display: inline-block; }
    .ok { background: #dcfce7; color: #166534; }
    .low { background: #fef3c7; color: #92400e; }
    .out { background: #fee2e2; color: #991b1b; }
    .overdue { background: #fee2e2; color: #991b1b; }
    .pending { background: #e0f2fe; color: #075985; }
    .notice { padding: 0.75rem 1rem; border-radius: 6px; margin: 0.75rem 0; }
    .notice-ok { background: #eff6ff; border: 1px solid #93c5fd; }
    .notice-err { background: #fff7ed; border: 1px solid #fb923c; color: #9a3412; }
    .notice-alert { background: #fef2f2; border: 1px solid #f87171; color: #991b1b; }
    .card { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px; padding: 1rem; margin: 1rem 0 1.5rem; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 0.6rem; }
    label { display: flex; flex-direction: column; font-size: 0.82rem; font-weight: 600; gap: 0.25rem; }
    input[type=text], input[type=number], select { padding: 0.35rem 0.45rem; border: 1px solid #cbd5e1; border-radius: 4px; background: #fff; font: inherit; }
    form.inline { display: flex; gap: 0.35rem; align-items: center; margin-bottom: 0.3rem; flex-wrap: wrap; }
    form.inline input[type=number] { width: 3.6rem; }
    form.inline input[type=text] { width: 7.5rem; }
    button { padding: 0.35rem 0.65rem; border: 1px solid #cbd5e1; border-radius: 4px; background: #fff; cursor: pointer; font-weight: 500; }
    button.primary { background: #2563eb; color: #fff; border-color: #2563eb; }
    button.danger { background: #dc2626; color: #fff; border-color: #dc2626; }
    .muted { color: #6b7280; font-size: 0.85rem; }
    .missed-dates { font-size: 0.8rem; color: #991b1b; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="topbar-meta">
      {% if active_user %}
        <span>User: <strong>{{ active_user }}</strong></span>
      {% else %}
        <span>Mode: <strong>Local DB</strong></span>
      {% endif %}
      <span>ntfy Topic: <code>{{ ntfy_topic }}</code></span>
    </div>
    <div>
      {% if active_user %}
        <form method="post" action="{{ url_for('logout_view') }}" style="margin:0;">
          <button type="submit">Switch User / Logout</button>
        </form>
      {% else %}
        <a href="{{ url_for('login_view') }}"><button type="button">Switch User / Login</button></a>
      {% endif %}
    </div>
  </div>

  <h1>Supplement &amp; Med Tracker</h1>
  <p class="muted"><code>cli.py</code> ile aynı <code>SupplementService</code> ve SQLite veritabanını paylaşan dinamik Flask arayüzü.</p>

  {% if feedback_message %}
    <div class="notice {{ 'notice-err' if is_error else 'notice-ok' }}">{{ feedback_message }}</div>
  {% endif %}
  {% for alert in alerts %}
    <div class="notice notice-alert"><strong>{{ alert.kind }}</strong>: {{ alert.message }} <em>{{ alert.next_step }}</em></div>
  {% endfor %}

  <div class="card">
    <h2 style="margin-top:0;">Yeni Takviye Ekle</h2>
    <form method="post" action="/add">
      <div class="grid">
        <label>Ad *<input type="text" name="name" placeholder="Creatine" required></label>
        <label>Başlangıç Stoğu *<input id="stock_qty_input" type="number" name="stock_qty" min="0" value="30" required></label>
        <label>Birim
          <select name="unit">
            {% for value, label in unit_choices %}
              <option value="{{ value }}">{{ label }}</option>
            {% endfor %}
          </select>
        </label>
        <label>Günlük Doz<input type="number" name="daily_dose" min="1" value="1" required></label>
        <label>Kullanım Saati
          <select name="schedule_time">
            <option value="">Belirtilmedi</option>
            {% for slot in schedule_time_choices %}
              <option value="{{ slot }}">{{ slot }}</option>
            {% endfor %}
          </select>
        </label>
        <label>Kritik Stok Eşiği (%10 otomatik)
          <input id="threshold_input" type="number" name="low_stock_threshold" min="0" value="3" required>
        </label>
        <label>Etken Maddeler<input type="text" name="ingredients" placeholder="Creatine:5000:mg"></label>
        <label>Not<input type="text" name="notes" placeholder="Antrenman sonrası"></label>
      </div>
      <div style="margin-top: 0.75rem;">
        <button class="primary" type="submit">Envantere Ekle</button>
      </div>
    </form>
  </div>

  <h2>Envanter</h2>
  {% if statuses %}
  <table>
    <thead>
      <tr>
        <th>Takviye</th>
        <th>Stok &amp; Tahmini Gün</th>
        <th>Günlük Durum</th>
        <th>Etken Maddeler</th>
        <th>İşlemler</th>
      </tr>
    </thead>
    <tbody>
      {% for st in statuses %}
      {% set s = st.supplement %}
      <tr>
        <td>
          <strong><a href="{{ url_for('supplement_detail', name=s.name) }}">{{ s.name }}</a></strong><br>
          <span class="muted">Günlük: {{ s.daily_dose }} {{ s.unit }}{% if s.schedule_time %} · Saat: {{ s.schedule_time }}{% endif %}</span>
        </td>
        <td>
          {{ s.stock_qty }} {{ s.unit }} (~{{ "%g"|format(st.estimated_days_remaining) }} gün)<br>
          {% if s.stock_qty == 0 %}
            <span class="badge out">TÜKENDİ</span>
          {% elif s.is_low_stock %}
            <span class="badge low">KRİTİK (<= {{ s.low_stock_threshold }})</span>
          {% else %}
            <span class="badge ok">NORMAL</span>
          {% endif %}
        </td>
        <td>
          {{ st.taken_today }}/{{ s.daily_dose }}<br>
          {% if st.dose_status == 'COMPLETED' %}
            <span class="badge ok">TAMAMLANDI</span>
          {% elif st.dose_status == 'OVERDUE' %}
            <span class="badge overdue">GECİKMİŞ</span>
          {% else %}
            <span class="badge pending">BEKLİYOR</span>
          {% endif %}
        </td>
        <td>
          {% for ing in s.ingredients %}
            {{ ing.ingredient_name }} ({{ "%g"|format(ing.amount_per_unit) }} {{ ing.unit }}){% if not loop.last %}, {% endif %}
          {% else %}
            —
          {% endfor %}
        </td>
        <td>
          <form class="inline" method="post" action="/take">
            <input type="hidden" name="name" value="{{ s.name }}">
            <input type="number" name="qty" value="{{ s.daily_dose }}" min="1">
            <input type="text" name="note" placeholder="not (opsiyonel)">
            <button class="primary" type="submit">Aldım</button>
          </form>
          <form class="inline" method="post" action="/restock">
            <input type="hidden" name="name" value="{{ s.name }}">
            <input type="number" name="qty" value="30" min="1">
            <button type="submit">+ Stok Ekle</button>
          </form>
          <form class="inline" method="post" action="/remove">
            <input type="hidden" name="name" value="{{ s.name }}">
            <button class="danger" type="submit">Sil</button>
          </form>
        </td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
  {% else %}
    <p>Envanter şu an boş. Yukarıdaki formdan veya <code>python cli.py add</code> komutuyla istediğiniz takviyeyi ekleyebilirsiniz.</p>
  {% endif %}

  <h2>Kullanım İstatistikleri (Simülasyon &amp; Uyum Özeti)</h2>
  {% if stats %}
  <table>
    <thead>
      <tr>
        <th>Takviye</th>
        <th>Takip Edilen Gün</th>
        <th>Alınan (TAKEN)</th>
        <th>Kaçırılan (MISSED)</th>
        <th>Uyum (%)</th>
        <th>Pas Geçilen Tarihler</th>
      </tr>
    </thead>
    <tbody>
      {% for st in stats %}
      <tr>
        <td><strong>{{ st.supplement_name }}</strong></td>
        <td>{{ st.total_tracked_days }} gün</td>
        <td>{{ st.taken_logs }} kayıt ({{ st.taken_units }} {{ st.unit }})</td>
        <td>{{ st.missed_days }} gün</td>
        <td>
          {% if st.total_tracked_days == 0 %}
            <span class="muted">—</span>
          {% elif st.adherence_pct >= 80 %}
            <span class="badge ok">%{{ "%g"|format(st.adherence_pct) }}</span>
          {% elif st.adherence_pct >= 50 %}
            <span class="badge low">%{{ "%g"|format(st.adherence_pct) }}</span>
          {% else %}
            <span class="badge out">%{{ "%g"|format(st.adherence_pct) }}</span>
          {% endif %}
        </td>
        <td>
          {% if st.missed_dates %}
            <span class="missed-dates">{{ st.missed_dates|join(", ") }}</span>
          {% else %}
            <span class="muted">Yok</span>
          {% endif %}
        </td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
  {% else %}
    <p class="muted">Henüz istatistik hesaplanacak takviye yok.</p>
  {% endif %}

  <h2>Kullanım Geçmişi (Son 50 Kayıt)</h2>
  {% if logs %}
  <table>
    <thead>
      <tr><th>Tarih / Saat</th><th>Takviye</th><th>Durum</th><th>Miktar</th><th>Not</th></tr>
    </thead>
    <tbody>
      {% for log in logs %}
      <tr>
        <td>{{ log.taken_at }}</td>
        <td>{{ log.supplement_name }}</td>
        <td>
          {% if log.status == 'TAKEN' %}
            <span class="badge ok">ALINDI (TAKEN)</span>
          {% else %}
            <span class="badge out">ALINMADI (MISSED)</span>
          {% endif %}
        </td>
        <td>{{ log.dose_qty }}</td>
        <td>{{ log.note or "—" }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
  {% else %}
    <p>Henüz kullanım kaydı yok.</p>
  {% endif %}

  <script>
    (function () {
      const stockInput = document.getElementById("stock_qty_input");
      const thresholdInput = document.getElementById("threshold_input");
      if (!stockInput || !thresholdInput) return;

      let manuallyEdited = false;

      function calcTenPercent(stockVal) {
        const n = parseInt(stockVal, 10);
        if (isNaN(n) || n <= 0) return 0;
        return Math.max(1, Math.round(n * 0.10));
      }

      stockInput.addEventListener("input", function () {
        if (!manuallyEdited) {
          thresholdInput.value = calcTenPercent(stockInput.value);
        }
      });

      thresholdInput.addEventListener("input", function () {
        if (thresholdInput.value.trim() === "") {
          manuallyEdited = false;
        } else {
          manuallyEdited = true;
        }
      });
    })();
  </script>
</body>
</html>
"""


def _serialize_supplement(supp) -> dict:
    return {
        "id": supp.id,
        "name": supp.name,
        "unit": supp.unit,
        "stock_qty": supp.stock_qty,
        "daily_dose": supp.daily_dose,
        "schedule_time": supp.schedule_time,
        "low_stock_threshold": supp.low_stock_threshold,
        "is_low_stock": supp.is_low_stock,
        "estimated_days_remaining": supp.estimated_days_remaining,
        "notes": supp.notes,
        "ingredients": [
            {
                "ingredient_name": i.ingredient_name,
                "amount_per_unit": i.amount_per_unit,
                "unit": i.unit,
            }
            for i in supp.ingredients
        ],
    }


def _list_existing_users(users_dir: str | Path) -> list[str]:
    base = Path(users_dir)
    if not base.exists() or not base.is_dir():
        return []
    users: list[str] = []
    for db_file in sorted(base.glob("*.db")):
        stem = db_file.stem
        try:
            users.append(validate_username(stem))
        except ValueError:
            continue
    return users


def create_app(
    db_path: str | Path | None = None,
    users_dir: str | Path | None = None,
) -> Flask:
    """Application factory supporting both explicit single-DB mode and multi-user mode."""
    app = Flask(__name__)
    app.secret_key = os.environ.get("FLASK_SECRET_KEY", "supplement-tracker-local-dev-secret")

    explicit_db = db_path is not None or bool(os.environ.get("TRACKER_DB"))
    resolved_db = str(db_path or os.environ.get("TRACKER_DB", "tracker.db"))
    resolved_users_dir = str(users_dir or os.environ.get("TRACKER_USERS_DIR", "users"))

    app.config["DB_PATH"] = resolved_db
    app.config["USERS_DIR"] = resolved_users_dir
    app.config["MULTI_USER_MODE"] = not explicit_db
    app.config["SNOOZED_REMINDERS"] = {}
    app.config["_READY_DBS"] = set()

    def _active_username() -> str | None:
        raw = session.get("username")
        if not isinstance(raw, str) or not raw:
            return None
        try:
            return validate_username(raw)
        except ValueError:
            session.pop("username", None)
            return None

    def _resolve_active_db_path() -> str:
        active_user = _active_username()
        if active_user is not None:
            return str(resolve_user_db_path(active_user, app.config["USERS_DIR"]))
        return app.config["DB_PATH"]

    def _ensure_db_initialized(target_db: str):
        conn = connect(target_db)
        if target_db not in app.config["_READY_DBS"] or not Path(target_db).exists():
            init_schema(conn)
            app.config["_READY_DBS"].add(target_db)
        return conn

    def get_service() -> SupplementService:
        target_db = _resolve_active_db_path()
        if "db_conn" not in g or g.get("db_path") != target_db:
            old_conn = g.pop("db_conn", None)
            if old_conn is not None:
                old_conn.close()
            g.db_conn = _ensure_db_initialized(target_db)
            g.db_path = target_db
            g.service = SupplementService(SqliteSupplementRepository(g.db_conn))
        return g.service

    def _open_webhook_service(payload: dict) -> tuple[object, SupplementService, str | None]:
        raw_user = payload.get("user")
        if raw_user is not None and str(raw_user).strip() != "":
            valid_user = validate_username(str(raw_user))
            target_db = str(resolve_user_db_path(valid_user, app.config["USERS_DIR"]))
            conn = _ensure_db_initialized(target_db)
            return conn, SupplementService(SqliteSupplementRepository(conn)), valid_user

        active_user = _active_username()
        target_db = _resolve_active_db_path()
        conn = _ensure_db_initialized(target_db)
        return conn, SupplementService(SqliteSupplementRepository(conn)), active_user

    def render_dashboard(
        service: SupplementService,
        *,
        feedback_message: str | None = None,
        alerts: list | None = None,
        is_error: bool = False,
        status_code: int = 200,
    ):
        active_user = _active_username()
        return (
            render_template_string(
                DASHBOARD_TEMPLATE,
                statuses=service.get_inventory_status(),
                stats=service.get_adherence_stats(),
                logs=service.list_recent_logs(limit=50),
                feedback_message=feedback_message,
                alerts=alerts or [],
                is_error=is_error,
                unit_choices=UNIT_CHOICES,
                schedule_time_choices=SCHEDULE_TIME_CHOICES,
                active_user=active_user,
                ntfy_topic=resolve_user_ntfy_topic(active_user),
            ),
            status_code,
        )

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        conn = g.pop("db_conn", None)
        if conn is not None:
            conn.close()

    def _extract_payload():
        if request.is_json:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return True, None
            return True, data
        return False, request.form

    @app.route("/login", methods=["GET", "POST"])
    def login_view():
        """Simple single-word username login/sign-in creating users/<username>.db on demand."""
        existing_users = _list_existing_users(app.config["USERS_DIR"])
        if request.method == "GET":
            return (
                render_template_string(
                    LOGIN_TEMPLATE,
                    error_message=None,
                    existing_users=existing_users,
                ),
                200,
            )

        is_json, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        raw_username = str(payload.get("username") or "")
        try:
            valid_user = validate_username(raw_username)
        except ValueError as exc:
            if is_json:
                return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": str(exc)}), 400
            return (
                render_template_string(
                    LOGIN_TEMPLATE,
                    error_message=str(exc),
                    existing_users=existing_users,
                ),
                400,
            )

        user_db = str(resolve_user_db_path(valid_user, app.config["USERS_DIR"]))
        conn = _ensure_db_initialized(user_db)
        conn.close()
        session["username"] = valid_user

        if is_json:
            return (
                jsonify(
                    {
                        "outcome": Outcome.OK.value,
                        "username": valid_user,
                        "db_path": user_db,
                        "ntfy_topic": resolve_user_ntfy_topic(valid_user),
                    }
                ),
                200,
            )
        return redirect(url_for("index"))

    @app.route("/logout", methods=["GET", "POST"])
    def logout_view():
        """Clear active session user and return to the sign-in page."""
        session.pop("username", None)
        if request.is_json:
            return jsonify({"outcome": Outcome.OK.value, "message": "Çıkış yapıldı."}), 200
        return redirect(url_for("login_view"))

    @app.get("/")
    def index():
        if app.config["MULTI_USER_MODE"] and _active_username() is None:
            return redirect(url_for("login_view"))
        service = get_service()
        return render_dashboard(service)

    @app.get("/supplements/<path:name>")
    def supplement_detail(name: str):
        """Return supplement details as JSON (200 if found, 404 if missing)."""
        service = get_service()
        supp = service.get_supplement(name)
        if supp is None:
            return jsonify({"error": f"'{name}' adlı takviye bulunamadı."}), 404
        return jsonify(_serialize_supplement(supp)), 200

    @app.post("/add")
    def add_supplement_route():
        """Add a new supplement from the web form or JSON payload."""
        service = get_service()
        is_json, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        name = (payload.get("name") or "").strip()
        unit = (payload.get("unit") or "tablet").strip()
        schedule_time = (payload.get("schedule_time") or "").strip() or None
        notes = (payload.get("notes") or "").strip() or None
        raw_ingredients = payload.get("ingredients") or ""

        try:
            stock_qty = int(payload.get("stock_qty", -1))
            daily_dose = int(payload.get("daily_dose", 1))
            raw_threshold = payload.get("low_stock_threshold")
            if raw_threshold is None or str(raw_threshold).strip() == "":
                threshold = default_low_stock_threshold(stock_qty)
            else:
                threshold = int(raw_threshold)
            if isinstance(raw_ingredients, list):
                ingredients = [
                    (str(item["ingredient_name"]), float(item["amount_per_unit"]), str(item["unit"]))
                    for item in raw_ingredients
                ]
            else:
                ingredients = parse_ingredients_spec(str(raw_ingredients))
        except (TypeError, ValueError, KeyError) as exc:
            msg = f"Geçersiz girdi: {exc}"
            if is_json:
                return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": msg}), 400
            return render_dashboard(service, feedback_message=msg, is_error=True, status_code=400)

        outcome, message, created = service.add_supplement(
            name=name,
            stock_qty=stock_qty,
            unit=unit,
            daily_dose=daily_dose,
            schedule_time=schedule_time,
            low_stock_threshold=threshold,
            notes=notes,
            ingredients=ingredients,
        )
        status_code = 201 if (is_json and outcome == Outcome.OK) else OUTCOME_HTTP_STATUS.get(outcome, 400)

        if is_json:
            return (
                jsonify(
                    {
                        "outcome": outcome.value,
                        "message": message,
                        "supplement": _serialize_supplement(created) if created else None,
                    }
                ),
                status_code,
            )
        return render_dashboard(
            service,
            feedback_message=message,
            is_error=(outcome != Outcome.OK),
            status_code=status_code,
        )

    @app.post("/remove")
    def remove_supplement_route():
        """Permanently delete a supplement and its linked records inside one transaction."""
        service = get_service()
        is_json, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400
        name = (payload.get("name") or "").strip()

        outcome, message = service.remove_supplement(name)
        status_code = OUTCOME_HTTP_STATUS.get(outcome, 400)

        if is_json:
            return jsonify({"outcome": outcome.value, "message": message}), status_code
        return render_dashboard(
            service,
            feedback_message=message,
            is_error=(outcome != Outcome.OK),
            status_code=status_code,
        )

    @app.delete("/api/supplements/<path:name>")
    def api_delete_supplement(name: str):
        service = get_service()
        outcome, message = service.remove_supplement(name)
        status_code = OUTCOME_HTTP_STATUS.get(outcome, 400)
        return jsonify({"outcome": outcome.value, "message": message}), status_code

    @app.post("/restock")
    def restock_route():
        """Add stock quantity to an existing supplement."""
        service = get_service()
        is_json, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400
        name = (payload.get("name") or "").strip()
        try:
            qty = int(payload.get("qty", -1))
        except (TypeError, ValueError):
            qty = -1

        outcome, message, updated = service.restock_supplement(name, qty)
        status_code = OUTCOME_HTTP_STATUS.get(outcome, 400)

        if is_json:
            return (
                jsonify(
                    {
                        "outcome": outcome.value,
                        "message": message,
                        "supplement": _serialize_supplement(updated) if updated else None,
                    }
                ),
                status_code,
            )
        return render_dashboard(
            service,
            feedback_message=message,
            is_error=(outcome != Outcome.OK),
            status_code=status_code,
        )

    @app.post("/take")
    def take_dose():
        """Log a TAKEN dose via form or JSON using the shared SupplementService."""
        service = get_service()
        is_json, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        name = (payload.get("name") or "").strip()
        raw_qty = payload.get("qty")
        note = payload.get("note") or None
        taken_at = payload.get("taken_at") or None

        if raw_qty is None or str(raw_qty).strip() == "":
            qty = None
        else:
            try:
                qty = int(raw_qty)
            except (TypeError, ValueError):
                qty = -1

        result = service.take_supplement(name=name, dose_qty=qty, taken_at=taken_at, note=note)
        status_code = OUTCOME_HTTP_STATUS.get(result.outcome, 400)

        if is_json:
            return (
                jsonify(
                    {
                        "outcome": result.outcome.value,
                        "message": result.message,
                        "remaining_stock": result.supplement.stock_qty if result.supplement else None,
                        "alerts": [
                            {
                                "kind": a.kind,
                                "message": a.message,
                                "next_step": a.next_step,
                            }
                            for a in result.alerts
                        ],
                    }
                ),
                status_code,
            )

        return render_dashboard(
            service,
            feedback_message=result.message,
            alerts=result.alerts,
            is_error=(result.outcome != Outcome.OK),
            status_code=status_code,
        )

    # ------------------------------------------------------------------
    # Interactive ntfy.sh Action Webhooks
    # ------------------------------------------------------------------

    @app.post("/api/ntfy/take")
    def api_ntfy_take():
        """Webhook triggered by ntfy.sh 'Aldım' action button."""
        _, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        supp_name = str(payload.get("supplement_name") or payload.get("name") or "").strip()
        if not supp_name:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "supplement_name zorunludur."}), 400

        raw_qty = payload.get("qty")
        if raw_qty is None or str(raw_qty).strip() == "":
            qty = None
        else:
            try:
                qty = int(raw_qty)
            except (TypeError, ValueError):
                return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz doz miktarı."}), 400

        taken_at = payload.get("taken_at") or None
        try:
            conn, service, active_user = _open_webhook_service(payload)
        except ValueError as exc:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": str(exc)}), 400

        try:
            result = service.take_supplement(
                name=supp_name,
                dose_qty=qty,
                taken_at=taken_at,
                note="ntfy.sh aksiyon butonu ile alındı",
            )
            status_code = OUTCOME_HTTP_STATUS.get(result.outcome, 400)
            return (
                jsonify(
                    {
                        "outcome": result.outcome.value,
                        "message": result.message,
                        "user": active_user,
                        "supplement_name": supp_name,
                        "remaining_stock": result.supplement.stock_qty if result.supplement else None,
                        "alerts": [
                            {
                                "kind": a.kind,
                                "message": a.message,
                                "next_step": a.next_step,
                            }
                            for a in result.alerts
                        ],
                    }
                ),
                status_code,
            )
        finally:
            conn.close()

    @app.post("/api/ntfy/snooze")
    def api_ntfy_snooze():
        """Webhook triggered by ntfy.sh 'Daha Sonra Haber Ver' (15 min snooze) button."""
        _, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        supp_name = str(payload.get("supplement_name") or payload.get("name") or "").strip()
        if not supp_name:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "supplement_name zorunludur."}), 400

        raw_minutes = payload.get("minutes", DEFAULT_SNOOZE_MINUTES)
        try:
            minutes = int(raw_minutes)
        except (TypeError, ValueError):
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Erteleme süresi pozitif tam sayı olmalıdır."}), 400
        if minutes <= 0:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Erteleme süresi pozitif tam sayı olmalıdır."}), 400

        try:
            conn, service, active_user = _open_webhook_service(payload)
        except ValueError as exc:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": str(exc)}), 400

        try:
            supp = service.get_supplement(supp_name)
            if supp is None:
                return (
                    jsonify(
                        {
                            "outcome": Outcome.NOT_FOUND.value,
                            "message": f"'{supp_name}' adlı takviye bulunamadı.",
                        }
                    ),
                    404,
                )

            remind_at = (datetime.now() + timedelta(minutes=minutes)).strftime(ISO_DATETIME_FMT)
            snooze_record = {
                "user": active_user,
                "supplement_name": supp.name,
                "minutes": minutes,
                "remind_at": remind_at,
            }
            app.config["SNOOZED_REMINDERS"][(active_user or "_default", supp.name.casefold())] = snooze_record

            reminder_alert = Alert(
                kind="UPCOMING_DOSE",
                message=f"{supp.name} ertelenmiş doz hatırlatması ({supp.daily_dose} {supp.unit}).",
                next_step=f"Planlanan dozunuzu alın: '{supp.name}'.",
                supplement_id=supp.id,
                supplement_name=supp.name,
            )
            notice = NtfyNotice(
                user=active_user,
                restock_qty_resolver=lambda _: service.suggest_restock_qty(supp),
            )
            delivery_ack = notice.send(reminder_alert, extra_headers={"Delay": f"{minutes}m"})

            return (
                jsonify(
                    {
                        "outcome": Outcome.OK.value,
                        "message": f"'{supp.name}' hatırlatması {minutes} dakika ertelendi ({remind_at}).",
                        "user": active_user,
                        "supplement_name": supp.name,
                        "snooze_minutes": minutes,
                        "remind_at": remind_at,
                        "delivery_ack": delivery_ack,
                    }
                ),
                200,
            )
        finally:
            conn.close()

    @app.post("/api/ntfy/skip")
    def api_ntfy_skip():
        """Webhook triggered by ntfy.sh 'Almayacağım' button — logs daily dose as MISSED."""
        _, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        supp_name = str(payload.get("supplement_name") or payload.get("name") or "").strip()
        if not supp_name:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "supplement_name zorunludur."}), 400

        skipped_at = payload.get("skipped_at") or None
        note = payload.get("note") or None
        try:
            conn, service, active_user = _open_webhook_service(payload)
        except ValueError as exc:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": str(exc)}), 400

        try:
            outcome, message, log_entry = service.skip_daily_dose(
                name=supp_name,
                skipped_at=skipped_at,
                note=note,
            )
            status_code = OUTCOME_HTTP_STATUS.get(outcome, 400)
            return (
                jsonify(
                    {
                        "outcome": outcome.value,
                        "message": message,
                        "user": active_user,
                        "supplement_name": supp_name,
                        "status": log_entry.status if log_entry else None,
                        "log_id": log_entry.id if log_entry else None,
                    }
                ),
                status_code,
            )
        finally:
            conn.close()

    @app.post("/api/ntfy/restock")
    def api_ntfy_restock():
        """Webhook triggered by ntfy.sh 'Stok Ekle (+<qty>)' button."""
        _, payload = _extract_payload()
        if payload is None:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz JSON gövdesi."}), 400

        supp_name = str(payload.get("supplement_name") or payload.get("name") or "").strip()
        if not supp_name:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "supplement_name zorunludur."}), 400

        raw_qty = payload.get("qty")
        explicit_qty: int | None = None
        if raw_qty is not None and str(raw_qty).strip() != "":
            try:
                explicit_qty = int(raw_qty)
            except (TypeError, ValueError):
                return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": "Geçersiz stok miktarı."}), 400

        try:
            conn, service, active_user = _open_webhook_service(payload)
        except ValueError as exc:
            return jsonify({"outcome": Outcome.INVALID_INPUT.value, "message": str(exc)}), 400

        try:
            supp = service.get_supplement(supp_name)
            if supp is None:
                return (
                    jsonify(
                        {
                            "outcome": Outcome.NOT_FOUND.value,
                            "message": f"'{supp_name}' adlı takviye bulunamadı.",
                        }
                    ),
                    404,
                )

            qty = explicit_qty if explicit_qty is not None else service.suggest_restock_qty(supp)
            outcome, message, updated = service.restock_supplement(supp.name, qty)
            status_code = OUTCOME_HTTP_STATUS.get(outcome, 400)
            return (
                jsonify(
                    {
                        "outcome": outcome.value,
                        "message": message,
                        "user": active_user,
                        "supplement_name": supp.name,
                        "added_qty": qty if outcome == Outcome.OK else None,
                        "remaining_stock": updated.stock_qty if updated else None,
                        "supplement": _serialize_supplement(updated) if updated else None,
                    }
                ),
                status_code,
            )
        finally:
            conn.close()

    @app.get("/api/supplements")
    def api_list_supplements():
        service = get_service()
        return jsonify([_serialize_supplement(s) for s in service.list_supplements()])

    @app.get("/api/stats")
    def api_stats():
        """Return TAKEN/MISSED adherence statistics for all supplements (or ?supplement=...)."""
        service = get_service()
        supp_name = request.args.get("supplement")
        items = service.get_adherence_stats(supplement_name=supp_name)
        return jsonify(
            [
                {
                    "supplement_name": st.supplement_name,
                    "unit": st.unit,
                    "daily_dose": st.daily_dose,
                    "taken_logs": st.taken_logs,
                    "taken_units": st.taken_units,
                    "missed_days": st.missed_days,
                    "total_tracked_days": st.total_tracked_days,
                    "adherence_pct": st.adherence_pct,
                    "missed_dates": st.missed_dates,
                    "remaining_stock": st.remaining_stock,
                    "estimated_days_remaining": st.estimated_days_remaining,
                }
                for st in items
            ]
        )

    @app.get("/api/check")
    def api_check_alerts():
        service = get_service()
        date_arg = request.args.get("date")
        at_arg = request.args.get("at")
        try:
            ref_at = resolve_reference_datetime(
                date_arg,
                at_arg,
                default_time_for_date="23:59:00",
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        _, alerts, _ = service.check_alerts(reference_at=ref_at, notify=False)
        return jsonify(
            {
                "reference_at": ref_at,
                "alert_count": len(alerts),
                "alerts": [
                    {
                        "kind": a.kind,
                        "message": a.message,
                        "next_step": a.next_step,
                        "supplement_name": a.supplement_name,
                    }
                    for a in alerts
                ],
            }
        )

    @app.get("/api/lookup/<path:term>")
    def api_lookup(term: str):
        service = get_service()
        info = service.lookup_term(term)
        supp = info["as_supplement"]
        containing = info["as_ingredient_in"]
        if supp is None and not containing:
            return jsonify({"error": f"'{term}' için eşleşme bulunamadı."}), 404
        return jsonify(
            {
                "term": info["term"],
                "as_supplement": _serialize_supplement(supp) if supp is not None else None,
                "as_ingredient_in": [
                    {"supplement": s_name, "amount_per_unit": amt, "unit": u}
                    for s_name, amt, u in containing
                ],
            }
        )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
