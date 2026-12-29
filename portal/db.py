"""Database, settings, users and sessions for the school portal.

Stdlib-only (sqlite3) so the portal runs on any plain Python 3.9+ server
next to the Galene binary, with no pip installs required.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except Exception:  # tzdata missing: Iran has no DST since 2022
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30), "Asia/Tehran")

ROLE_LABELS = {"admin": "مدیر", "teacher": "دبیر", "student": "دانش‌آموز"}

DEFAULT_SETTINGS = {
    # --- Branding (edited in the admin panel) ---
    "school_name": "مدرسه من",
    "school_subtitle": "پورتال آموزش آنلاین",
    "welcome_text": "به پورتال مدرسه خوش آمدید. از اینجا وارد کلاس‌های آنلاین شوید، کتاب‌های درسی را ببینید و در تخته تعاملی مشارکت کنید.",
    "primary_color": "#173a65",
    "accent_color": "#2f6fb2",
    "logo_text": "م",
    "term_name": "سال تحصیلی ۱۴۰۵-۱۴۰۶",
    # --- Galene integration ---
    "galene_base_url": "https://localhost:8443",
    "portal_public_url": "http://localhost:8000",
    "galene_sync_mode": "groups-dir",  # groups-dir | api | off
    "galene_groups_dir": "galene/groups",
    "galene_admin_username": "admin",
    "galene_admin_password": "",
    "galene_jwt_kid": "school-portal-1",
    # --- Whiteboard / attendance ---
    "whiteboard_enabled": "1",
    "allow_student_draw": "0",
    "heartbeat_seconds": "15",
    # --- Recording render queue (delayed, off-peak rendering) ---
    "recording_delay_minutes": "30",
    "recording_offpeak_start": "",   # HH:MM, empty = no window restriction
    "recording_offpeak_end": "",     # HH:MM
    "recording_only_when_no_class": "1",
    "recording_render_mode": "copy",  # copy (fast remux) | transcode (ffmpeg)
    "max_upload_mb": "200",
    # --- Messenger bots (Bale/Telegram/Rubika); tokens live only on the server ---
    "bot_bale_token": "",
    "bot_telegram_token": "",
    "bot_rubika_token": "",
    "telegram_api_base": "",  # optional relay base (mirrors the school site)
    "bot_attendance_enabled": "0",
    "bot_attendance_template": "گزارش حضور کلاس {title} ({slug})\nتاریخ: {date}\nحاضر: {present}\nغایب: {absent}",
    "bot_send_chunk_mb": "45",  # messenger APIs cap files at 50 MB; send in 45 MB parts
    # --- School-site (Baci PHP) sync compatibility ---
    "sync_api_token": "",
    "sync_bridge_path": "/plugins/class-bridge.php",
    "sync_bridge_key": "",  # 64-hex shared secret with the site plugin (both directions)
    "sync_bells": "",  # JSON {period: {start, end}} synced from the site plugin
    "sync_site_url": "",       # school site (Baci) base URL, for plugin sync pull
    "sync_enabled": "0",       # master switch for site <-> portal sync APIs
    "sync_bot_from_site": "1", # pull bot tokens/settings from the school site
    "sync_last_run": "",
    "sync_last_result": "",
    # --- Optional learning features (admin-toggleable) ---
    "feature_quiz_enabled": "0",
    "feature_homework_enabled": "0",
    # --- Monitoring capacity assumptions (admin-tunable) ---
    "capacity_bandwidth_mbps": "100",
    "capacity_viewer_mbps": "1.2",
    "capacity_class_size": "30",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','teacher','student')),
    full_name TEXT NOT NULL DEFAULT '',
    student_code TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    class_label TEXT NOT NULL DEFAULT '',
    national_id TEXT NOT NULL DEFAULT '',
    site_id TEXT NOT NULL DEFAULT '',
    serial_proofs TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT '',
    tenant_id INTEGER NOT NULL DEFAULT 1,
    is_platform_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL DEFAULT '',
    grade TEXT NOT NULL DEFAULT '',
    teacher_id INTEGER REFERENCES users(id),
    schedule_text TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    galene_group TEXT NOT NULL DEFAULT '',
    galene_join_code TEXT NOT NULL DEFAULT '',
    site_id INTEGER NOT NULL DEFAULT 0,
    schedules TEXT NOT NULL DEFAULT '',
    live_started_at TEXT NOT NULL DEFAULT '',
    live_ends_at TEXT NOT NULL DEFAULT '',
    live_by INTEGER,
    live_period INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    tenant_id INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS class_members (
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY(class_id, user_id)
);
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    first_seen TEXT NOT NULL DEFAULT '',
    last_seen TEXT NOT NULL DEFAULT '',
    manual_status TEXT NOT NULL DEFAULT '',
    presence_seconds INTEGER NOT NULL DEFAULT 0,
    UNIQUE(class_id, user_id, date)
);
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    grade TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'pdf',
    original_name TEXT NOT NULL DEFAULT '',
    stored_name TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    class_id INTEGER REFERENCES classes(id),
    uploaded_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT '',
    tenant_id INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS whiteboards (
    class_id INTEGER PRIMARY KEY REFERENCES classes(id) ON DELETE CASCADE,
    background_book_id INTEGER REFERENCES books(id),
    strokes_json TEXT NOT NULL DEFAULT '[]',
    background_version INTEGER NOT NULL DEFAULT 0,
    stroke_gen INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS whiteboard_strokes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    color TEXT NOT NULL DEFAULT '#dc2626',
    width INTEGER NOT NULL DEFAULT 3,
    erase INTEGER NOT NULL DEFAULT 0,
    uid TEXT NOT NULL DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,
    points_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_wb_strokes_class ON whiteboard_strokes(class_id, seq);
CREATE TABLE IF NOT EXISTS whiteboard_tombstones (
    uid TEXT PRIMARY KEY,
    class_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER REFERENCES classes(id),
    title TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled',
    delay_minutes INTEGER NOT NULL DEFAULT 30,
    scheduled_at TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    render_mode TEXT NOT NULL DEFAULT 'copy',
    log TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    tenant_id INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS class_bot_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    platform TEXT NOT NULL DEFAULT 'bale',  -- bale | telegram | rubika (Baci naming)
    chat_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(class_id, platform, chat_id)
);
CREATE TABLE IF NOT EXISTS bot_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT '',  -- bale | telegram | rubika
    chat_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(platform, chat_id)
);
CREATE TABLE IF NOT EXISTS bot_send_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT '',  -- attendance | recording
    recording_id INTEGER,
    class_id INTEGER,
    platform TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',  -- ok | error
    parts INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bridge_nonces (
    nonce TEXT PRIMARY KEY,
    expires INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT '',
    expires_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tenant_settings (
    tenant_id INTEGER NOT NULL DEFAULT 1,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(tenant_id, key)
);
CREATE TABLE IF NOT EXISTS system_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL DEFAULT 'info',
    source TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    user_id INTEGER,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_system_logs_created ON system_logs(id);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    success INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_lookup ON login_attempts(username, ip, created_at);
CREATE TABLE IF NOT EXISTS quizzes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    class_id INTEGER REFERENCES classes(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id),
    tenant_id INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS quiz_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    text TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    correct_index INTEGER NOT NULL DEFAULT 0,
    points INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS quiz_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    answers_json TEXT NOT NULL DEFAULT '{}',
    score INTEGER NOT NULL DEFAULT 0,
    max_score INTEGER NOT NULL DEFAULT 0,
    percent REAL NOT NULL DEFAULT 0,
    submitted_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS homeworks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    class_id INTEGER REFERENCES classes(id) ON DELETE CASCADE,
    due_date TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    tenant_id INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS homework_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    homework_id INTEGER NOT NULL REFERENCES homeworks(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body_text TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    stored_name TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    grade TEXT NOT NULL DEFAULT '',
    comment TEXT NOT NULL DEFAULT '',
    graded_by INTEGER,
    submitted_at TEXT NOT NULL DEFAULT '',
    graded_at TEXT NOT NULL DEFAULT '',
    UNIQUE(homework_id, user_id)
);
"""


def tehran_now() -> datetime:
    """Current time in Asia/Tehran (the platform's official timezone)."""
    return datetime.now(TEHRAN_TZ)


def now_iso() -> str:
    return tehran_now().isoformat(timespec="seconds")


def today_str() -> str:
    return tehran_now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- Jalali

_TO_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa_digits(value) -> str:
    return str(value).translate(_TO_FA_DIGITS)


_JALALI_LEAPS = (1, 5, 9, 13, 17, 22, 26, 30)  # 33-year arithmetic cycle
_JALALI_ANCHOR = None  # (gregorian date, jalali year of its 01-01)


def _jalali_leap(jy: int) -> bool:
    return (jy % 33) in _JALALI_LEAPS


def gregorian_to_jalali(gy: int, gm: int, gd: int):
    """Gregorian -> Jalali (year, month, day). Anchor: 2024-03-20 = 1403-01-01."""
    from datetime import date as _date
    delta = (_date(gy, gm, gd) - _date(2024, 3, 20)).days
    jy = 1403
    while True:
        yl = 366 if _jalali_leap(jy) else 365
        if delta >= yl:
            delta -= yl; jy += 1
        elif delta < 0:
            jy -= 1
            delta += 366 if _jalali_leap(jy) else 365
        else:
            break
    for i, ml in enumerate((31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30)):
        if delta < ml:
            return jy, i + 1, delta + 1
        delta -= ml
    return jy, 12, delta + 1


def jalali_str(dt: datetime) -> str:
    """'۱۴۰۵/۱۰/۰۸' for a datetime (converted to Tehran first)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TEHRAN_TZ)
    dt = dt.astimezone(TEHRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    return fa_digits(f"{jy}/{jm:02d}/{jd:02d}")


def _parse_iso_dt(iso_text: str):
    try:
        dt = datetime.fromisoformat(str(iso_text or "").replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TEHRAN_TZ)
    return dt.astimezone(TEHRAN_TZ)


def fa_date_str(iso_text: str) -> str:
    """Jalali date for a stored ISO timestamp ('' when unparseable)."""
    dt = _parse_iso_dt(iso_text)
    return jalali_str(dt) if dt else ""


def fa_datetime_str(iso_text: str) -> str:
    """'۱۴۰۵/۱۰/۰۸ · ۰۵:۳۲' (Tehran, Jalali) for a stored ISO timestamp."""
    dt = _parse_iso_dt(iso_text)
    if not dt:
        return esc_fallback(iso_text)
    return f"{jalali_str(dt)} · {fa_digits(dt.strftime('%H:%M'))}"


def esc_fallback(iso_text: str) -> str:
    return str(iso_text or "")[:16].replace("T", " ")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 220_000)
    return f"pbkdf2_sha256$220000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if stored.startswith(("$2a$", "$2b$", "$2y$")):
        # Site-synced (Baci/PHP) bcrypt hashes. Optional dependency: when the
        # `bcrypt` module is unavailable these accounts keep working with an
        # admin-set portal password instead.
        try:
            import bcrypt
        except Exception:
            return False
        try:
            h = ("$2b$" + stored[4:]) if stored.startswith("$2y$") else stored
            return bcrypt.checkpw(password.encode("utf-8"), h.encode("ascii"))
        except Exception:
            return False
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_serial(value) -> str:
    """Persian/Arabic digits to Latin, digits only, leading zeros stripped
    (mirrors baciSerialProof() in the site plugin)."""
    digits = "".join(ch for ch in str(value or "").translate(_FA_DIGITS) if ch.isdigit())
    return digits.lstrip("0")


def verify_serial_proof(bridge_key: str, site_student_id: int, serial_input: str,
                        proofs_json: str) -> bool:
    """Students synced from the school site can sign in with national_id +
    report-card serial number; the site sends HMAC proofs, never serials."""
    digits = normalize_serial(serial_input)
    if len(digits) < 4 or not bridge_key or len(bridge_key) != 64:
        return False
    try:
        proofs = json.loads(proofs_json or "[]")
        sid = int(site_student_id)
    except Exception:
        return False
    mac = hmac.new(str(bridge_key).encode("utf-8"),
                   f"portal-serial-v1:{sid}:{digits}".encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(mac, str(p).lower()) for p in proofs)


class DB:
    """SQLite wrapper with a connection per thread.

    The HTTP server is threaded: giving each thread its own connection
    (WAL + busy_timeout) lets portal requests run in parallel instead of
    serialising on one shared connection. ``:memory:`` databases keep a
    single shared connection (per-thread connections would each see a
    different empty database), and the server serialises those itself.
    """

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            os.makedirs(directory, exist_ok=True)
        self._main_conn = self._connect()
        self._local.conn = self._main_conn
        self._main_conn.executescript(SCHEMA)
        self._migrate_whiteboards()
        self._migrate_sync_columns()
        self._migrate_v12_columns()
        self._migrate_v14_columns()
        self._apply_env_settings()
        self._migrate_galene_base_url()
        self._seed_defaults()

    def _connect(self):
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @property
    def conn(self):
        if self.path == ":memory:":
            return self._main_conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    @conn.setter
    def conn(self, value):
        self._local.conn = value

    def _migrate_sync_columns(self):
        """Columns for school-site sync + accumulated presence seconds."""
        def cols(table):
            return {r[1] for r in self._main_conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
        u = cols("users")
        if "national_id" not in u:
            self._main_conn.execute(
                "ALTER TABLE users ADD COLUMN national_id TEXT NOT NULL DEFAULT ''")
        if "site_id" not in u:
            self._main_conn.execute(
                "ALTER TABLE users ADD COLUMN site_id TEXT NOT NULL DEFAULT ''")
        if "serial_proofs" not in u:
            self._main_conn.execute(
                "ALTER TABLE users ADD COLUMN serial_proofs TEXT NOT NULL DEFAULT ''")
        if "site_id" not in cols("classes"):
            self._main_conn.execute(
                "ALTER TABLE classes ADD COLUMN site_id INTEGER NOT NULL DEFAULT 0")
        c = cols("classes")
        for col, ddl in (
            ("schedules", "TEXT NOT NULL DEFAULT ''"),
            ("live_started_at", "TEXT NOT NULL DEFAULT ''"),
            ("live_ends_at", "TEXT NOT NULL DEFAULT ''"),
            ("live_by", "INTEGER"),
            ("live_period", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in c:
                self._main_conn.execute(f"ALTER TABLE classes ADD COLUMN {col} {ddl}")
        if "erase" not in cols("whiteboard_strokes"):
            self._main_conn.execute(
                "ALTER TABLE whiteboard_strokes ADD COLUMN erase INTEGER NOT NULL DEFAULT 0")
        for _col, _ddl in (("uid", "TEXT NOT NULL DEFAULT ''"), ("hidden", "INTEGER NOT NULL DEFAULT 0")):
            if _col not in cols("whiteboard_strokes"):
                self._main_conn.execute(f"ALTER TABLE whiteboard_strokes ADD COLUMN {_col} {_ddl}")
        if "presence_seconds" not in cols("attendance"):
            self._main_conn.execute(
                "ALTER TABLE attendance ADD COLUMN presence_seconds INTEGER NOT NULL DEFAULT 0")
        # Multi-school (SaaS) foundation: existing rows belong to the
        # default tenant (id=1) until tenant scoping is switched on
        # module by module. Plain DEFAULT 1 columns (no FK) upgrade old
        # DBs in place without table rebuilds.
        _tables = {r[0] for r in self._main_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for _tbl in ("users", "classes", "books", "recordings"):
            if _tbl in _tables and "tenant_id" not in cols(_tbl):
                self._main_conn.execute(
                    f"ALTER TABLE {_tbl} ADD COLUMN tenant_id INTEGER NOT NULL DEFAULT 1")
        if "is_platform_admin" not in cols("users"):
            self._main_conn.execute(
                "ALTER TABLE users ADD COLUMN is_platform_admin INTEGER NOT NULL DEFAULT 0")
            # Legacy single-school installs: their admins operated the
            # whole server, so they become platform admins of tenant 1.
            try:
                self._main_conn.execute(
                    "UPDATE users SET is_platform_admin=1 WHERE role='admin'")
            except Exception:
                pass
        if "recordings" in _tables and "tracks_json" not in cols("recordings"):
            self._main_conn.execute(
                "ALTER TABLE recordings ADD COLUMN tracks_json TEXT NOT NULL DEFAULT ''")
        try:
            if not self._main_conn.execute("SELECT id FROM tenants WHERE id=1").fetchone():
                self._main_conn.execute(
                    "INSERT OR IGNORE INTO tenants(id,name,slug,created_at) "
                    "VALUES(1,'default-school','default',?)", (now_iso(),))
        except Exception:
            pass
        # Session tokens are stored hashed (sha256 hex = 64 chars):
        # legacy plaintext rows are dropped; users sign in once more.
        try:
            self._main_conn.execute("DELETE FROM sessions WHERE length(token) != 64")
        except Exception:
            pass
        self._main_conn.commit()


    def _migrate_v12_columns(self):
        """v12: per-period books with 14-day expiry for in-class uploads;
        synced whiteboard view (zoom/pan/PDF page) shared with students."""
        def cols(table):
            return {r[1] for r in self._main_conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
        b = cols("books")
        if "period" not in b:
            self._main_conn.execute(
                "ALTER TABLE books ADD COLUMN period INTEGER NOT NULL DEFAULT 0")
        if "expires_at" not in b:
            self._main_conn.execute(
                "ALTER TABLE books ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''")
        w = cols("whiteboards")
        for col, ddl in (
            ("view_json", "TEXT NOT NULL DEFAULT ''"),
            ("view_version", "INTEGER NOT NULL DEFAULT 0"),
            ("bg_page", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if col not in w:
                self._main_conn.execute(f"ALTER TABLE whiteboards ADD COLUMN {col} {ddl}")

    def _migrate_v14_columns(self):
        """v14: per-class access switches (mic/camera/chat/raisehand,
        all-on by default) and per-user grants overriding them."""
        def cols(table):
            return {r[1] for r in self._main_conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
        c = cols("classes")
        for col in ("acc_mic", "acc_camera", "acc_chat", "acc_raisehand"):
            if col not in c:
                self._main_conn.execute(
                    f"ALTER TABLE classes ADD COLUMN {col} INTEGER NOT NULL DEFAULT 1")
        self._main_conn.execute(
            "CREATE TABLE IF NOT EXISTS class_user_access ("
            "class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,"
            "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            "mic INTEGER NOT NULL DEFAULT 1,"
            "camera INTEGER NOT NULL DEFAULT 1,"
            "chat INTEGER NOT NULL DEFAULT 1,"
            "raisehand INTEGER NOT NULL DEFAULT 1,"
            "PRIMARY KEY(class_id, user_id))")

    def _migrate_whiteboards(self):
        """Add delta-sync columns to older DBs; move blob strokes to rows."""
        conn = self._main_conn
        cols = {r[1] for r in conn.execute("PRAGMA table_info(whiteboards)")}
        if cols and "background_version" not in cols:
            conn.execute("ALTER TABLE whiteboards ADD COLUMN background_version INTEGER NOT NULL DEFAULT 0")
        if cols and "stroke_gen" not in cols:
            conn.execute("ALTER TABLE whiteboards ADD COLUMN stroke_gen INTEGER NOT NULL DEFAULT 0")
        for wb in conn.execute("SELECT class_id, strokes_json FROM whiteboards").fetchall():
            try:
                blob = json.loads(wb["strokes_json"] or "[]")
            except Exception:
                blob = []
            if not blob:
                continue
            count = conn.execute(
                "SELECT COUNT(*) c FROM whiteboard_strokes WHERE class_id=?", (wb["class_id"],)
            ).fetchone()["c"]
            if count == 0:
                for s in blob:
                    conn.execute(
                        "INSERT INTO whiteboard_strokes(class_id,color,width,points_json) VALUES(?,?,?,?)",
                        (wb["class_id"], str(s.get("color", "#dc2626"))[:16],
                         int(s.get("width", 3) or 3),
                         json.dumps(s.get("points") or [])),
                    )
            # Blob is now replaced by rows; clear it so a later restart
            # (with an emptied strokes table after a board clear) does not
            # resurrect old strokes.
            conn.execute("UPDATE whiteboards SET strokes_json='[]' WHERE class_id=?",
                         (wb["class_id"],))
        conn.commit()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
        if self.path == ":memory:":
            return
        local = getattr(self._local, "conn", None)
        if local is not None and local is not self._main_conn:
            self._local.conn = None

    # -- settings ---------------------------------------------------------
    def get_settings(self, tenant_id=None) -> dict:
        out = dict(DEFAULT_SETTINGS)
        for row in self.conn.execute("SELECT key, value FROM settings"):
            out[row["key"]] = row["value"]
        if tenant_id is not None:
            try:
                out.update(self.get_tenant_settings(int(tenant_id)))
            except Exception:
                pass
        return out

    def set_setting(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    def set_settings(self, mapping: dict):
        for k, v in mapping.items():
            if k in DEFAULT_SETTINGS:  # never store arbitrary keys from forms
                self.set_setting(k, v)
        self.conn.commit()

    def _apply_env_settings(self):
        """Seed settings from environment on first run (Docker/systemd).

        Only keys not already stored in the DB are set, so values later
        changed in the admin panel are never overwritten on restart.
        """
        env_map = {
            "PORTAL_PUBLIC_URL": "portal_public_url",
            "GALENE_BASE_URL": "galene_base_url",
            "GALENE_GROUPS_DIR": "galene_groups_dir",
            "GALENE_SYNC_MODE": "galene_sync_mode",
        }
        for env_key, setting_key in env_map.items():
            value = os.environ.get(env_key)
            if not value:
                continue
            exists = self.conn.execute(
                "SELECT 1 FROM settings WHERE key=?", (setting_key,)
            ).fetchone()
            if not exists:
                self.conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?)", (setting_key, value)
                )
        self.conn.commit()

    def _migrate_galene_base_url(self):
        """Drop the raw :8443 Galene port from stored public URLs.

        Public traffic goes through the reverse proxy on 443
        (https://media.example.org), not Galene's self-signed :8443.
        Localhost dev URLs keep their port.
        """
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key='galene_base_url'").fetchone()
        if not row:
            return
        value = (row["value"] or "").rstrip("/")
        if value.endswith(":8443") and "localhost" not in value and "127.0.0.1" not in value:
            self.conn.execute(
                "UPDATE settings SET value=? WHERE key='galene_base_url'",
                (value[: -len(":8443")],))
            self.conn.commit()

    def _seed_defaults(self):
        self.conn.commit()
        count = self.conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        if count:
            return
        stamp = now_iso()
        seed = [
            (os.environ.get("PORTAL_ADMIN_USER", "admin"),
             os.environ.get("PORTAL_ADMIN_PASSWORD", "admin123"),
             "admin", "مدیر مدرسه"),
            ("teacher", os.environ.get("PORTAL_TEACHER_PASSWORD", "teacher123"),
             "teacher", "دبیر نمونه"),
            ("student", os.environ.get("PORTAL_STUDENT_PASSWORD", "student123"),
             "student", "دانش‌آموز نمونه"),
        ]
        for username, password, role, name in seed:
            self.conn.execute(
                "INSERT OR IGNORE INTO users(username,password_hash,role,full_name,created_at,is_platform_admin) "
                "VALUES(?,?,?,?,?,?)",
                (username, hash_password(password), role, name, stamp,
                 1 if role == "admin" else 0),
            )
        self.conn.commit()

    # -- users ------------------------------------------------------------
    def get_user(self, user_id: int):
        return self.conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

    def get_user_by_username(self, username: str):
        return self.conn.execute(
            "SELECT * FROM users WHERE lower(username)=lower(?)", (username,)
        ).fetchone()

    def create_user(self, username, password, role, full_name="",
                    student_code="", phone="", class_label="",
                    tenant_id=1, is_platform_admin=0):
        cur = self.conn.execute(
            "INSERT INTO users(username,password_hash,role,full_name,student_code,phone,class_label,created_at,tenant_id,is_platform_admin) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (username.strip(), hash_password(password), role, full_name.strip(),
             student_code.strip(), phone.strip(), class_label.strip(), now_iso(),
             int(tenant_id or 1), 1 if is_platform_admin else 0),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_users(self, role=None):
        if role:
            return self.conn.execute(
                "SELECT * FROM users WHERE role=? ORDER BY full_name, username", (role,)
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM users ORDER BY role, full_name, username"
        ).fetchall()

    # -- sessions ---------------------------------------------------------
    @staticmethod
    def _hash_session_token(token: str) -> str:
        return hashlib.sha256((token or "").encode("utf-8")).hexdigest()

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        expires = int(time.time()) + 12 * 3600
        self.conn.execute(
            "INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (self._hash_session_token(token), user_id, now_iso(), expires),
        )
        self.conn.commit()
        return token

    def user_for_session(self, token: str):
        if not token:
            return None
        row = self.conn.execute(
            "SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token=?",
            (self._hash_session_token(token),),
        ).fetchone()
        if not row or row["expires_at"] < int(time.time()) or not row["is_active"]:
            return None
        return row

    def delete_session(self, token: str):
        self.conn.execute("DELETE FROM sessions WHERE token=?",
                          (self._hash_session_token(token),))
        self.conn.commit()

    # -- system log / tenant settings --------------------------------------
    def log_event(self, level: str, source: str, message: str, user_id=None):
        try:
            self.execute(
                "INSERT INTO system_logs(level,source,message,user_id,created_at) "
                "VALUES(?,?,?,?,?)",
                (level or "info", source or "", str(message)[:2000], user_id, now_iso()))
        except Exception:
            pass
        try:
            _log = logging.getLogger("portal")
            if level in ("warning", "error", "critical"):
                _log.warning("[%s] %s", source, message)
            else:
                _log.info("[%s] %s", source, message)
        except Exception:
            pass

    def get_tenant_settings(self, tenant_id: int) -> dict:
        try:
            return {r["key"]: r["value"] for r in self.conn.execute(
                "SELECT key,value FROM tenant_settings WHERE tenant_id=?",
                (int(tenant_id),)).fetchall()}
        except Exception:
            return {}

    def set_tenant_setting(self, tenant_id: int, key: str, value: str):
        self.execute(
            "INSERT INTO tenant_settings(tenant_id,key,value) VALUES(?,?,?) "
            "ON CONFLICT(tenant_id,key) DO UPDATE SET value=excluded.value",
            (int(tenant_id), key, value))

    # -- helpers ----------------------------------------------------------
    def execute(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur
