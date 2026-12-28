"""School portal for Galene — role-based portal, whiteboard, book bank,
real-time attendance and delayed recording renders.

Run:
    python3 -m portal.app --host 0.0.0.0 --port 8000
Stdlib only. See README.md for deployment (systemd / Docker + Galene).
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import mimetypes
import os
import re
import hashlib
import hmac
import secrets
import shutil
import time
import sys
import tempfile
import threading
import traceback
import urllib.parse
import urllib.request
import urllib.error
from contextlib import nullcontext
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("font/ttf", ".ttf")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from portal.db import (  # noqa: E402
    DB, ROLE_LABELS, verify_password, verify_serial_proof, now_iso, today_str,
)
from portal.excel_import import parse_spreadsheet, rows_to_dicts  # noqa: E402
from portal.galene_sync import (  # noqa: E402
    get_or_create_secret, make_jwt, permissions_for_role,
    sync_class_to_galene, group_url, sync_school_branding,
)
from portal.recording_worker import queue_recording  # noqa: E402
from portal.bot_sender import (  # noqa: E402
    CHUNK_BYTES, PLATFORM_LABELS, BotSendError, send_recording, send_text,
)
from portal.site_sync import (  # noqa: E402
    SiteSyncError, bridge_call, bridge_configured, bridge_mac, run_site_sync,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LOCK = threading.RLock()
DB_INSTANCE: DB | None = None
UPLOADS_DIR = os.environ.get("PORTAL_UPLOADS", os.path.join(BASE_DIR, "data", "uploads"))
RECORDING_EXTS = {".webm", ".mkv", ".mp4", ".mov"}
BOOK_EXTS = {".pdf", ".mp4", ".webm", ".mov", ".mkv", ".jpg", ".jpeg", ".png",
             ".webp", ".gif", ".txt"}


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def slugify_ascii(text: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = re.sub(r"-+", "-", slug)[:60].strip("-")
    if slug:
        return slug
    if text:
        # Persian (non-Latin) titles: stable distinct slug from a short hash
        import hashlib
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:6]
        return f"{fallback}-{digest}"
    return fallback


def unique_slug(db, base_text: str, fallback_prefix="class") -> str:
    base = slugify_ascii(base_text, fallback_prefix)
    slug, n = base, 1
    while db.conn.execute("SELECT 1 FROM classes WHERE slug=?", (slug,)).fetchone():
        n += 1
        slug = f"{base}-{n}"
    return slug


# --------------------------------------------------------------------------
# Domain helpers
# --------------------------------------------------------------------------

def visible_classes(db, user):
    if user["role"] == "admin":
        return db.conn.execute("SELECT * FROM classes ORDER BY title").fetchall()
    if user["role"] == "teacher":
        return db.conn.execute(
            "SELECT DISTINCT c.* FROM classes c LEFT JOIN class_members m ON m.class_id=c.id "
            "WHERE c.teacher_id=? OR m.user_id=? ORDER BY c.title",
            (user["id"], user["id"])).fetchall()
    return db.conn.execute(
        "SELECT c.* FROM classes c JOIN class_members m ON m.class_id=c.id "
        "WHERE m.user_id=? ORDER BY c.title", (user["id"],)).fetchall()


def class_members(db, class_id):
    return db.conn.execute(
        "SELECT u.* FROM users u JOIN class_members m ON m.user_id=u.id "
        "WHERE m.class_id=? ORDER BY u.role, u.full_name", (class_id,)).fetchall()


def get_class(db, class_id):
    return db.conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()


def can_manage_class(user, cls) -> bool:
    return user["role"] == "admin" or (cls is not None and cls["teacher_id"] == user["id"])


def can_enter_class(user, cls) -> bool:
    if cls is None:
        return False
    if user["role"] == "admin" or cls["teacher_id"] == user["id"]:
        return True
    row = DB_INSTANCE.conn.execute(
        "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
        (cls["id"], user["id"])).fetchone()
    return row is not None


def book_visible_to(book, user, db) -> bool:
    if user["role"] in ("admin", "teacher"):
        return True
    if book["class_id"] is None:
        return True
    row = db.conn.execute(
        "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
        (book["class_id"], user["id"])).fetchone()
    return row is not None


def ensure_whiteboard(db, class_id):
    db.execute("INSERT OR IGNORE INTO whiteboards(class_id) VALUES(?)", (class_id,))


def stroke_rows(db, class_id, since_seq=None):
    """Whiteboard strokes as dicts, optionally only those after since_seq."""
    if since_seq is None:
        rows = db.conn.execute(
            "SELECT seq,color,width,erase,uid,points_json FROM whiteboard_strokes "
            "WHERE class_id=? AND hidden=0 ORDER BY seq", (class_id,)).fetchall()
    else:
        rows = db.conn.execute(
            "SELECT seq,color,width,erase,uid,points_json FROM whiteboard_strokes "
            "WHERE class_id=? AND hidden=0 AND seq>? ORDER BY seq", (class_id, int(since_seq))).fetchall()
    out = []
    for r in rows:
        try:
            points = json.loads(r["points_json"] or "[]")
        except Exception:
            points = []
        out.append({"seq": r["seq"], "color": r["color"], "width": r["width"],
                    "erase": r["erase"], "uid": r["uid"], "points": points})
    return out


def whiteboard_state(db, class_id):
    """(background_version, stroke_gen, max_seq) for delta synchronisation."""
    wb = db.conn.execute(
        "SELECT background_version, stroke_gen FROM whiteboards WHERE class_id=?",
        (class_id,)).fetchone()
    row = db.conn.execute(
        "SELECT COALESCE(MAX(seq),0) m FROM whiteboard_strokes WHERE class_id=?",
        (class_id,)).fetchone()
    return (wb["background_version"] or 0, wb["stroke_gen"] or 0, row["m"] or 0) if wb else (0, 0, 0)


def _svg_icon(name, size=19):
    """Inline SVG icon (same paths as classroom.js ICONS) so toolbar
    buttons render even before/without JS."""
    paths = {
        "pen": '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
        "eraser": '<path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/>',
        "laser": '<circle cx="12" cy="12" r="7"/><line x1="12" y1="1" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="1" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="23" y2="12"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
        "mouse": '<path d="M4 3l7.5 18 2.4-7.4L21 11z"/><path d="M13.5 12.6L20 19"/>',
        "plus": '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
        "minus": '<line x1="5" y1="12" x2="19" y2="12"/>',
        "frame": '<path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>',
        "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    }
    return ('<svg class="ic" width="%d" height="%d" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            'stroke-linejoin="round" aria-hidden="true">%s</svg>'
            % (size, size, paths.get(name, "")))


def book_background_html(db, book) -> str:
    if book is None:
        return '<div style="display:flex;align-items:center;justify-content:center;height:100%;' \
               'color:#a8bdd8;padding:30px;text-align:center">تخته سفید خالی<br>' \
               'دبیر می‌تواند یک کتاب/فایل از بانک کتاب روی تخته قرار دهد.</div>'
    url = f"/files/books/{book['id']}"
    if book["kind"] == "pdf":
        return f'<iframe src="{url}" title="{esc(book["title"])}"></iframe>'
    if book["kind"] == "image":
        return f'<img src="{url}" alt="{esc(book["title"])}">'
    if book["kind"] == "video":
        return f'<video src="{url}" controls></video>'
    return f'<div style="padding:30px;text-align:center"><a href="{url}">دانلود فایل: {esc(book["title"])}</a></div>'


def kind_for_filename(filename: str) -> str | None:
    ext = os.path.splitext(filename.lower())[1]
    if ext not in BOOK_EXTS:
        return None
    if ext == ".pdf":
        return "pdf"
    if ext in (".mp4", ".webm", ".mov", ".mkv"):
        return "video"
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        return "image"
    return "other"


def import_student_records(db, records, default_class: str = "") -> dict:
    stats = {"created": 0, "updated": 0, "classes_created": 0, "enrolled": 0, "skipped": 0}
    for rec in records:
        username = (rec.get("username") or "").strip()
        code = (rec.get("student_code") or "").strip()
        if not username:
            username = code or f"student{secrets.randbelow(900000) + 100000}"
        username = re.sub(r"\s+", ".", username)
        role = (rec.get("role") or "student").strip()
        if role not in ("admin", "teacher", "student"):
            role = "student"
        full_name = rec.get("full_name", "")
        phone = rec.get("phone", "")
        class_label = (rec.get("class_label") or default_class or "").strip()
        existing = db.get_user_by_username(username)
        if existing:
            db.execute(
                "UPDATE users SET full_name=?, student_code=?, phone=?, class_label=? WHERE id=?",
                (full_name or existing["full_name"], code or existing["student_code"],
                 phone or existing["phone"], class_label or existing["class_label"], existing["id"]))
            user_id = existing["id"]
            stats["updated"] += 1
        else:
            password = (rec.get("password") or "").strip() or code or "123456"
            try:
                user_id = db.create_user(username, password, role, full_name,
                                         student_code=code, phone=phone, class_label=class_label)
                stats["created"] += 1
            except Exception:
                stats["skipped"] += 1
                continue
        if class_label:
            cls = db.conn.execute(
                "SELECT * FROM classes WHERE title=? OR slug=? OR galene_group=? LIMIT 1",
                (class_label, class_label, class_label)).fetchone()
            if cls is None:
                slug = unique_slug(db, class_label)
                cur = db.execute(
                    "INSERT INTO classes(title,slug,galene_group,grade) VALUES(?,?,?,?)",
                    (class_label, slug, slug, rec.get("grade", "")))
                class_id = cur.lastrowid
                stats["classes_created"] += 1
            else:
                class_id = cls["id"]
                if role == "teacher" and cls["teacher_id"] is None:
                    db.execute("UPDATE classes SET teacher_id=? WHERE id=?", (user_id, class_id))
            db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                       (class_id, user_id))
            stats["enrolled"] += 1
    return stats


def parse_multipart(body: bytes, content_type: str):
    """Minimal multipart/form-data parser -> (fields, files)."""
    fields, files = {}, {}
    m = re.search(r"boundary=([^;]+)", content_type or "")
    if not m:
        return fields, files
    boundary = m.group(1).strip().strip('"').encode()
    delimiter = b"--" + boundary
    for part in body.split(delimiter):
        if part in (b"", b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = head.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]+)"', headers)
        if not name_m:
            continue
        name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', headers)
        if file_m:
            files[name] = {"filename": file_m.group(1), "data": data}
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


# --------------------------------------------------------------------------
# HTML layout
# --------------------------------------------------------------------------

PORTAL_ICONS = {
    "/dashboard": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    "/classes": '<rect x="2" y="5" width="13" height="14" rx="2"/><path d="M15 10l7-4v12l-7-4"/>',
    "/admin/users": '<circle cx="9" cy="8" r="3.5"/><path d="M3 20c1.2-3.2 3.4-4.5 6-4.5s4.8 1.3 6 4.5"/><path d="M16 5.5a3.5 3.5 0 0 1 0 6.5M17.5 15.7c1.9.6 3 2 3.5 4.3"/>',
    "/admin/import": '<path d="M12 3v12M7 8l5-5 5 5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    "/books": '<path d="M5 3h13a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H6a2 2 0 0 1-2-2V6a3 3 0 0 1 3-3z"/><path d="M8 7h7M8 11h5"/>',
    "/recordings": '<circle cx="12" cy="12" r="9"/><path d="M10 8.5l6 3.5-6 3.5z"/>',
    "/admin/settings": '<path d="M4 6h7M15 6h5M4 12h3M11 12h9M4 18h9M17 18h3"/><circle cx="13" cy="6" r="2.2"/><circle cx="9" cy="12" r="2.2"/><circle cx="15" cy="18" r="2.2"/>',
    "/reports": '<path d="M5 20v-7M11 20V5M17 20v-10"/><path d="M3 20h18"/>',
    "/profile": '<circle cx="12" cy="8" r="3.6"/><path d="M5 20c1.4-3.4 4-5 7-5s5.6 1.6 7 5"/>',
}


def portal_icon(url: str) -> str:
    """Inline SVG icon for a portal nav link (Baci-aligned stroke style)."""
    d = PORTAL_ICONS.get(url, PORTAL_ICONS["/dashboard"])
    return ('<svg class="nav-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{d}</svg>')


def fmt_size(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        n = 0.0
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def build_attendance_text(db, cls, settings, date_str=None) -> str:
    """Attendance report from today's live presence, rendered through the
    admin template (same placeholders the school bot uses)."""
    tmpl = settings.get("bot_attendance_template") or ""
    att = {r["user_id"]: r for r in db.conn.execute(
        "SELECT * FROM attendance WHERE class_id=? AND date=?",
        (cls["id"], date_str or today_str())).fetchall()}
    present_names, absent_names = [], []
    for m in class_members(db, cls["id"]):
        a = att.get(m["id"])
        name = m["full_name"] or m["username"]
        if a and (a["last_seen"] or a["manual_status"]):
            present_names.append(name)
        else:
            absent_names.append(name)
    values = {"title": cls["title"], "slug": cls["slug"], "date": date_str or today_str(),
              "present": len(present_names), "absent": len(absent_names),
              "present_names": "، ".join(present_names) or "—",
              "absent_names": "، ".join(absent_names) or "—"}
    try:
        return tmpl.format(**values)
    except Exception:
        return (f"گزارش حضور کلاس {cls['title']} ({cls['slug']})\nتاریخ: {date_str or today_str()}\n"
                f"حاضر: {len(present_names)}\nغایب: {len(absent_names)}")


def _log_bot_send(db, kind, recording_id, class_id, group, status, parts, message):
    try:
        db.execute(
            "INSERT INTO bot_send_log(kind,recording_id,class_id,platform,chat_id,status,parts,message,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (kind, recording_id, class_id, group.get("platform", ""),
             str(group.get("chat_id", "")), status, parts, message, now_iso()))
    except Exception:
        pass


def send_attendance_report(db, cls, date_str, settings) -> bool:
    """Send one class+date attendance report through the SCHOOL
    notification bot: the finished lesson is pushed to the site bridge
    and the site plugin notifies students via its own bot providers.
    No portal group assignment is required. Returns True on success."""
    if not bridge_configured(settings) or settings.get("sync_enabled") != "1":
        return False
    eff_date = date_str or today_str()
    try:
        bridge_call(settings, "attendance", _bridge_lesson(db, cls, eff_date))
    except Exception as exc:  # noqa: BLE001
        _log_bot_send(db, "attendance-bridge", None, cls["id"],
                      {"platform": "site", "chat_id": ""}, "error", 0, str(exc)[:300])
        return False
    _log_bot_send(db, "attendance-bridge", None, cls["id"],
                  {"platform": "site", "chat_id": ""}, "ok", 0, "")
    return True


def _bridge_lesson(db, cls, date_str) -> dict:
    """Lesson payload for the site bridge 'attendance' action: roster and
    per-student seconds keyed by site student identity (student-<site id>)."""
    att = {r["user_id"]: r for r in db.conn.execute(
        "SELECT * FROM attendance WHERE class_id=? AND date=?",
        (cls["id"], date_str)).fetchall()}
    roster, seconds, firsts = {}, {}, []
    for m in class_members(db, cls["id"]):
        sid = m["site_id"] or ""
        if not sid.startswith("students:"):
            continue
        num = sid.split(":", 1)[1]
        if not num.isdigit() or int(num) < 1:
            continue
        ident = f"student-{int(num)}"
        roster[ident] = m["full_name"] or m["username"]
        a = att.get(m["id"])
        secs = 0
        if a:
            secs = int(a["presence_seconds"] or 0)
            if not secs and a["first_seen"] and a["last_seen"]:
                try:
                    secs = max(0, int((datetime.fromisoformat(a["last_seen"])
                                       - datetime.fromisoformat(a["first_seen"])).total_seconds()))
                except Exception:
                    secs = 0
            if a["first_seen"]:
                firsts.append(a["first_seen"])
        seconds[ident] = secs
    now_ts = int(datetime.now().astimezone().timestamp())
    started = now_ts
    if firsts:
        try:
            started = int(datetime.fromisoformat(min(firsts)).timestamp())
        except Exception:
            started = now_ts
    return {
        "id": hashlib.md5(f"{cls['id']}:{date_str}".encode("utf-8")).hexdigest(),
        "phase": "finished",
        "class_id": cls["site_id"] or cls["id"],
        "class_name": cls["title"],
        "subject": cls["subject"],
        "date": date_str,
        "period": "",
        "started": started,
        "ended": now_ts,
        "active_seconds": max(seconds.values()) if seconds else 0,
        "seconds": seconds,
        "roster": roster,
    }


def recording_caption(db, rec) -> str:
    """Messenger caption for a recording: class + subject, date, period
    and teacher, so clips are identifiable outside the portal."""
    cls = get_class(db, rec["class_id"]) if rec.get("class_id") else None
    lines = []
    if cls:
        lines.append(cls["title"] + (f" — {cls['subject']}" if cls["subject"] else ""))
    if rec.get("title") and (not cls or rec["title"] not in cls["title"]):
        lines.append(rec["title"])
    if not lines:
        lines.append("ضبط کلاس")
    meta = []
    created = rec.get("created_at") or ""
    if len(created) >= 10:
        meta.append("تاریخ: " + created[:10].replace("-", "/"))
    period = 0
    hhmm = created[11:16] if len(created) >= 16 else ""
    if hhmm:
        for per, s_, e_ in _parse_bells(db.get_settings().get("sync_bells", "")):
            if s_ <= hhmm < e_:
                period = per
                break
    if not period and cls is not None and "live_period" in cls.keys():
        period = int(cls["live_period"] or 0)
    if period:
        meta.append(f"زنگ: {period}")
    if cls is not None and cls["teacher_id"]:
        tu = db.get_user(cls["teacher_id"])
        if tu and (tu["full_name"] or tu["username"]):
            meta.append("دبیر: " + (tu["full_name"] or tu["username"]))
    if meta:
        lines.append(" | ".join(meta))
    return "\n".join(lines)


def _send_recording_job(settings, rec, class_title, group, db_path):
    """Background sender: chunks are <=45 MB so messenger API caps hold.
    Runs on its own DB connection (thread-local) and logs the result."""
    tdb = DB(db_path) if db_path and db_path != ":memory:" else DB_INSTANCE
    workdir = tempfile.mkdtemp(prefix="botsend-")
    try:
        chunk_mb = int(settings.get("bot_send_chunk_mb") or 45)
    except (TypeError, ValueError):
        chunk_mb = 45
    chunk_bytes = max(1, min(chunk_mb, 49)) * 1024 * 1024
    try:
        res = send_recording(group["platform"],
                             settings.get("bot_" + group["platform"] + "_token", ""),
                             group["chat_id"], rec["output_path"],
                             recording_caption(tdb, rec) or class_title, settings, workdir,
                             chunk_bytes=chunk_bytes)
        _log_bot_send(tdb, "recording", rec.get("id"), rec.get("class_id"), group,
                      "ok", res.get("parts", 0), "")
    except Exception as exc:  # noqa: BLE001
        _log_bot_send(tdb, "recording", rec.get("id"), rec.get("class_id"), group,
                      "error", 0, str(exc)[:300])
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


FA_WEEKDAYS = {5: "شنبه", 6: "یکشنبه", 0: "دوشنبه", 1: "سه‌شنبه",
               2: "چهارشنبه", 3: "پنج‌شنبه", 4: "جمعه"}


def _parse_bells(raw):
    """sync_bells JSON -> [(period, 'HH:MM', 'HH:MM')] sorted by period.
    The site plugin sends {period: {start, end}} (periods 1-4)."""
    try:
        data = json.loads(raw or "null")
    except Exception:
        return []
    if isinstance(data, dict):
        items = list(data.items())
    elif isinstance(data, list):
        items = [(i + 1, v) for i, v in enumerate(data)]
    else:
        return []
    out = []
    for key, v in items:
        if not isinstance(v, dict):
            continue
        try:
            period = int(key)
        except Exception:
            continue
        start, end = str(v.get("start") or ""), str(v.get("end") or "")
        if len(start) == 5 and len(end) == 5 and start[2] == ":" and end[2] == ":":
            out.append((period, start, end))
    return sorted(out)


def _class_schedules(cls):
    try:
        rows = json.loads((cls["schedules"] if "schedules" in cls.keys() else "") or "[]")
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def current_lesson(db, cls, now=None):
    """Today's lesson for a class from the synced weekly schedule + bells.
    Returns {period, subject, teacher_name, start, end, state} with state
    'now' | 'next' | 'done' | 'today', or None when nothing is scheduled."""
    now = now or datetime.now().astimezone()
    day = FA_WEEKDAYS.get(now.weekday(), "")
    rows = [r for r in _class_schedules(cls) if str(r.get("day") or "") == day]
    bells = {per: (s, e) for per, s, e in _parse_bells(db.get_settings().get("sync_bells", ""))}
    if class_is_live(cls):
        per = int(cls["live_period"] or 0) if "live_period" in cls.keys() else 0
        if per:
            for r in rows:
                if int(r.get("period") or 0) == per:
                    item = dict(r)
                    bell = bells.get(per)
                    item["start"] = bell[0] if bell else ""
                    item["end"] = bell[1] if bell else ""
                    item["state"] = "now"
                    return item
            bell = bells.get(per)
            if bell:
                return {"period": per, "subject": "", "teacher_name": "",
                        "start": bell[0], "end": bell[1], "state": "now"}
    if not rows:
        return None
    hhmm = now.strftime("%H:%M")
    rows.sort(key=lambda r: int(r.get("period") or 0))
    for r in rows:
        period = int(r.get("period") or 0)
        bell = bells.get(period)
        item = dict(r)
        item["start"] = bell[0] if bell else ""
        item["end"] = bell[1] if bell else ""
        if bell and bell[0] <= hhmm < bell[1]:
            item["state"] = "now"
            return item
        if bell and hhmm < bell[0]:
            item["state"] = "next"
            return item
    last = dict(rows[-1])
    bell = bells.get(int(last.get("period") or 0))
    last["start"] = bell[0] if bell else ""
    last["end"] = bell[1] if bell else ""
    last["state"] = "done" if bell else "today"
    return last


def class_is_live(cls, now=None) -> bool:
    if cls is None or not cls["live_ends_at"]:
        return False
    now = now or datetime.now().astimezone()
    try:
        return datetime.fromisoformat(cls["live_ends_at"]) > now
    except Exception:
        return False


def refresh_class_live(db, cls):
    """Auto-close a live class whose activating teacher has been offline
    for more than 5 minutes; returns the (possibly fresh) class row."""
    if cls is None or not class_is_live(cls):
        return cls
    now = datetime.now().astimezone()
    starter = cls["live_by"] or cls["teacher_id"]
    if not starter:
        return cls
    row = db.conn.execute(
        "SELECT last_seen FROM attendance WHERE class_id=? AND user_id=? AND date=?",
        (cls["id"], starter, today_str())).fetchone()
    stamps = []
    if row and row["last_seen"]:
        try:
            stamps.append(datetime.fromisoformat(row["last_seen"]))
        except Exception:
            pass
    if cls["live_started_at"]:
        try:
            stamps.append(datetime.fromisoformat(cls["live_started_at"]))
        except Exception:
            pass
    ref = max(stamps) if stamps else None
    if ref is not None and (now - ref).total_seconds() > 300:
        db.execute("UPDATE classes SET live_ends_at=? WHERE id=?", (now_iso(), cls["id"]))
        return get_class(db, cls["id"])
    return cls


def activate_class(db, cls, user, period=None, now=None):
    """Start (or switch) the live period chosen by the teacher: students
    may join until that bell ends (or a bounded 2h window if unknown)."""
    now = now or datetime.now().astimezone()
    try:
        period = int(period or 0)
    except Exception:
        period = 0
    if not period:
        lesson = current_lesson(db, cls, now)
        if lesson:
            period = int(lesson.get("period") or 0)
    bells = {per: (s, e) for per, s, e in _parse_bells(db.get_settings().get("sync_bells", ""))}
    end = None
    bell = bells.get(period)
    if bell:
        try:
            end = datetime.combine(now.date(),
                                   datetime.strptime(bell[1], "%H:%M").time()).astimezone()
        except Exception:
            end = None
    if not end or end <= now:
        end = now + timedelta(hours=2)
    db.execute(
        "UPDATE classes SET live_started_at=?, live_ends_at=?, live_by=?, live_period=? WHERE id=?",
        (now_iso(), end.isoformat(timespec="seconds"), user["id"], period, cls["id"]))


def layout(db, user, title, content, settings=None, extra_head=""):
    settings = settings or db.get_settings()
    primary = settings.get("primary_color") or "#2563eb"
    accent = settings.get("accent_color") or "#0ea5e9"
    school = esc(settings.get("school_name") or "مدرسه")
    logo = esc((settings.get("logo_text") or school[:1]))
    if user:
        if user["role"] == "admin":
            links = [("/dashboard", "داشبورد"), ("/classes", "کلاس‌ها"),
                     ("/admin/users", "کاربران"), ("/admin/import", "ورود از اکسل"),
                     ("/books", "بانک کتاب"), ("/recordings", "ضبط و رندر"),
                     ("/reports", "گزارشات"), ("/admin/settings", "تنظیمات و برندینگ"), ("/profile", "حساب من")]
        elif user["role"] == "teacher":
            links = [("/dashboard", "داشبورد"), ("/classes", "کلاس‌های من"),
                     ("/books", "بانک کتاب"), ("/recordings", "ضبط کلاس‌ها"),
                     ("/reports", "گزارشات"), ("/profile", "حساب من")]
        else:
            links = [("/dashboard", "داشبورد من"), ("/classes", "کلاس‌های من"),
                     ("/books", "کتاب‌های درسی"), ("/profile", "حساب من")]
        nav = (f'<span class="role-pill">{esc(user["full_name"] or user["username"])}'
               f' · {esc(ROLE_LABELS.get(user["role"], user["role"]))}</span>'
               f'<a href="/logout">خروج</a>')
        topnav = '<nav class="topnav">' + "".join(
            f'<a href="{u}">{esc(t)}</a>' for u, t in links) + "</nav>"
        bottomnav = '<nav class="bottomnav">' + "".join(
            f'<a href="{u}">{portal_icon(u)}<span>{esc(t)}</span></a>' for u, t in links[:4])
        bottomnav += ('<button type="button" class="bottomnav-btn" id="menuToggle" aria-label="منوی کامل">'
                      '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
                      'stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg>'
                      '<span>منو</span></button></nav>')
        sidebar = '<div class="sidebar">' + "".join(
            f'<a href="{u}">{portal_icon(u)}<span>{esc(t)}</span></a>' for u, t in links) + "</div>"
    else:
        nav = '<a href="/login">ورود</a>'
        sidebar = ""
        topnav = ""
        bottomnav = ""
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} | {school}</title>
<link rel="stylesheet" href="/static/style.css?v=9">
<link rel="preload" as="font" type="font/woff2" crossorigin href="/static/fonts/Shabnam-FD.woff2">
<style>:root{{--primary:{esc(primary)};--accent:{esc(accent)}}}</style>
{extra_head}
</head>
<body>
<header class="topbar">
  <a class="logo" href="/"><span class="logo-badge">{logo}</span><span>{school}</span></a>
  {topnav}<nav>{nav}</nav>
</header>
<div class="layout">{sidebar}<main class="main">{content}</main></div>
{bottomnav}
<footer>طراحی و توسعه : سید مهدی بیات</footer>
<script>
(function(){{var t=document.getElementById('menuToggle'),sb=document.querySelector('.sidebar');
if(t&&sb){{t.addEventListener('click',function(e){{e.stopPropagation();sb.classList.toggle('open');}});}}
if(sb){{sb.addEventListener('click',function(e){{if(e.target.closest('a'))sb.classList.remove('open');}});}}
document.addEventListener('click',function(e){{if(sb&&!sb.contains(e.target)&&e.target.id!=='menuToggle'&&!e.target.closest('#menuToggle'))sb.classList.remove('open');}});
document.querySelectorAll('.topnav a,.bottomnav a,.sidebar a').forEach(function(a){{if(a.getAttribute('href')===location.pathname)a.classList.add('active');}});
}})();
</script>
</body></html>"""


def flash(query) -> str:
    out = ""
    if query.get("msg"):
        out += f'<div class="alert ok">{esc(query["msg"][0])}</div>'
    if query.get("err"):
        out += f'<div class="alert err">{esc(query["err"][0])}</div>'
    return out


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

def landing_page(db):
    s = db.get_settings()

    def _ic(paths, size=26):
        return ('<svg width="%d" height="%d" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">%s</svg>'
                % (size, size, paths))

    features = [
        ('<polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2"/>',
         "کلاس آنلاین زنده", "صدا، تصویر، اشتراک صفحه و گفت‌وگو برای هر کلاس، بدون نیاز به نرم‌افزار اضافه."),
        ('<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
         "تخته تعاملی", "قلم، پاک‌کن و اشاره‌گر لیزری روی کتاب و فایل درسی؛ مناسب موبایل و تبلت."),
        ('<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>',
         "بانک کتاب و فایل", "کتاب‌های درسی PDF، فیلم و تصویر برای تدریس روی تخته و مطالعه دانش‌آموزان."),
        ('<path d="M22 11.1V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>',
         "حضور و غیاب لحظه‌ای", "حضور دانش‌آموزان به‌صورت خودکار ثبت می‌شود؛ غایب‌ها همان لحظه مشخص‌اند."),
        ('<path d="M5 20v-7M11 20V5M17 20v-10"/><path d="M3 20h18"/>',
         "گزارش‌های دقیق", "مدت حضور هر دانش‌آموز به دقیقه و درصد، برای هر جلسه و هر کلاس."),
        ('<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 13.5"/>',
         "ضبط و آرشیو کلاس", "فیلم کلاس‌ها ضبط و پس از رندر در صف، برای مرور دوباره در دسترس قرار می‌گیرد."),
    ]
    feature_cards = "".join(
        f'<div class="card feature-card"><span class="feature-ic">{_ic(p)}</span><h3>{esc(t)}</h3><p>{esc(d)}</p></div>'
        for p, t, d in features)
    content = f"""
    <div class="landing-hero">
      <span class="hero-chip">پورتال آموزش آنلاین مدرسه</span>
      <h1>{esc(s.get("school_name"))} — {esc(s.get("school_subtitle"))}</h1>
      <p>{esc(s.get("welcome_text"))}</p>
      <div class="hero-actions">
        <a class="btn" href="/login">ورود به پورتال</a>
        <a class="btn btn-ghost" href="/login">ورود دانش‌آموزان و دبیران</a>
      </div>
    </div>
    <div class="grid" style="margin:18px 0">{feature_cards}</div>
    <h2 style="margin:26px 0 12px">شروع کار در سه گام</h2>
    <div class="steps">
      <div class="step-box"><span class="step-num">۱</span><div><b>ورود با حساب مدرسه</b><p>مدیر، دبیر یا دانش‌آموز با نام کاربری مدرسه وارد پورتال می‌شود.</p></div></div>
      <div class="step-box"><span class="step-num">۲</span><div><b>انتخاب کلاس و زنگ</b><p>دبیر زنگ موردنظر را انتخاب می‌کند و کلاس همان زنگ شروع به کار می‌کند.</p></div></div>
      <div class="step-box"><span class="step-num">۳</span><div><b>تدریس و پیگیری</b><p>تدریس روی تخته تعاملی، حضور و غیاب خودکار و گزارش کامل جلسه.</p></div></div>
    </div>"""
    return layout(db, None, "پورتال مدرسه", content, s)


def login_page(db, query):
    s = db.get_settings()
    nxt = esc(query.get("next", ["/dashboard"])[0])
    content = f"""<div class="login-wrap"><div class="card">
      <h1>ورود به پورتال {esc(s.get("school_name"))}</h1>{flash(query)}
      <form method="post" action="/login">
        <input type="hidden" name="next" value="{nxt}">
        <label>نام کاربری</label><input name="username" required autofocus>
        <label>رمز عبور</label><input name="password" type="password" required>
        <p><button class="btn" style="width:100%">ورود</button></p>
      </form>
    </div></div>"""
    return layout(db, None, "ورود", content, s)


def dashboard_page(db, user):
    s = db.get_settings()
    classes = visible_classes(db, user)
    books = db.conn.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
    recordings = db.conn.execute(
        "SELECT COUNT(*) c FROM recordings WHERE status IN ('scheduled','rendering')"
    ).fetchone()["c"]
    today_att = db.conn.execute(
        "SELECT COUNT(*) c FROM attendance WHERE date=? AND last_seen<>''", (today_str(),)
    ).fetchone()["c"]
    role_titles = {"admin": "داشبورد مدیر مدرسه", "teacher": "داشبورد دبیر", "student": "داشبورد دانش‌آموز"}
    cards = ""
    for cls in classes[:6]:
        cards += (f'<div class="card class-card"><h3>{esc(cls["title"])}</h3>'
                  f'<p class="muted">{esc(cls["subject"])} · {esc(cls["grade"])}</p>'
                  '<div class="flex">' + f'<a class="btn small" href="/classroom/{cls["id"]}">ورود به کلاس</a>'
                  + ('' if user["role"] == "student" else f'<a class="btn small secondary" href="/classes/{cls["id"]}">جزئیات</a>')
                  + '</div></div>')
    content = f"""
    <h1>{esc(role_titles.get(user["role"], "داشبورد"))}</h1>
    <p class="muted">سلام {esc(user["full_name"] or user["username"])} عزیز! {esc(s.get("term_name",""))}</p>
    <div class="grid" style="margin-bottom:18px">
      <div class="stat"><b>{len(classes)}</b><span>کلاس در دسترس</span></div>
      <div class="stat"><b>{books}</b><span>کتاب/فایل در بانک کتاب</span></div>
      <div class="stat"><b>{today_att}</b><span>حضور ثبت‌شده امروز</span></div>
      <div class="stat"><b>{recordings}</b><span>ضبط در صف رندر</span></div>
    </div>
    <h2>کلاس‌های من</h2>
    <div class="grid">{cards or '<div class="card">هنوز کلاسی برای شما ثبت نشده است.</div>'}</div>
    """
    return layout(db, user, "داشبورد", content, s)


def settings_page(db, user, query):
    s = db.get_settings()
    def field(key, label, **kw):
        attrs = "".join(f' {k}="{esc(v)}"' for k, v in kw.items())
        return (f'<div><label>{label}</label>'
                f'<input name="{key}" value="{esc(s.get(key,""))}"{attrs}></div>')
    def select_field(key, label, options):
        opts = "".join(
            f'<option value="{esc(v)}"{" selected" if s.get(key)==v else ""}>{esc(t)}</option>'
            for v, t in options)
        return f'<div><label>{label}</label><select name="{key}">{opts}</select></div>'
    content = f"""
    <h1>تنظیمات و برندینگ پورتال</h1>{flash(query)}
    <form method="post" action="/admin/settings" class="card">
      <h2 style="margin-top:0">برندینگ</h2>
      <div class="field-row">
        {field("school_name","نام مدرسه")} {field("school_subtitle","زیرعنوان")}
        {field("logo_text","حرف/متن لوگوتایپ")} {field("term_name","سال تحصیلی")}
        {field("primary_color","رنگ اصلی (HEX)", type="color")}
        {field("accent_color","رنگ accent (HEX)", type="color")}
      </div>
      <label>متن خوش‌آمد لندینگ/پورتال</label>
      <textarea name="welcome_text" rows="3">{esc(s.get("welcome_text",""))}</textarea>

      <h2>اتصال به Galene</h2>
      <div class="field-row">
        {field("galene_base_url","آدرس سرور کلاس آنلاین (رسانه)")}
        {field("portal_public_url","آدرس عمومی پورتال (برای SSO)")}
        {field("galene_groups_dir","پوشه groups گالنه")}
        {field("galene_admin_username","کاربر ادمین گالنه (حالت API)")}
        {field("galene_admin_password","رمز ادمین گالنه (حالت API)")}
        {select_field("galene_sync_mode","روش همگام‌سازی گروه‌ها",
            [("groups-dir","نوشتن فایل گروه (همان سرور)"),("api","Galene Admin API"),("off","خاموش")])}
      </div>
      <p class="muted">برای ورود بدون رمز دوم (SSO) یک کلید محرک به‌صورت خودکار ساخته و در دیتابیس
      پورتال نگه‌داری می‌شود؛ در فایل گروه گالنه همان کلید عمومی JWK قرار می‌گیرد.
      پوشه groups را فقط روی سرور نگه دارید و پشتیبان بگیرید.</p>

      <h2>تخته تعاملی و حضورغیاب</h2>
      <div class="field-row">
        {select_field("whiteboard_enabled","تخته تعاملی",[("1","فعال"),("0","غیرفعال")])}
        {select_field("allow_student_draw","دانش‌آموز هم روی تخته بنویسد؟",[("0","خیر (فقط دبیر)"),("1","بله")])}
        {field("heartbeat_seconds","فاصله heartbeat حضور (ثانیه)")}
      </div>

      <h2>ضبط و رندر با تأخیر (Delay)</h2>
      <p class="muted">ضبط‌ها بلافاصله رندر نمی‌شوند تا کلاس‌ها کند نشوند. بعد از تأخیر زیر
      (و در صورت فعال بودن، فقط خارج از ساعت کلاس / در بازه کم‌ترافیک) صف رندر فعال می‌شود.</p>
      <div class="field-row">
        {field("recording_delay_minutes","تأخیر شروع رندر (دقیقه)")}
        {select_field("recording_render_mode","حالت رندر",[("copy","Copy سریع بدون تبدیل"),("transcode","تبدیل با ffmpeg به MP4")])}
        {field("recording_offpeak_start","شروع بازه کم‌ترافیک (HH:MM)")}
        {field("recording_offpeak_end","پایان بازه کم‌ترافیک (HH:MM)")}
        {select_field("recording_only_when_no_class","رندر فقط وقتی کلاسی زنده نیست",[("1","بله"),("0","خیر")])}
        {field("max_upload_mb","حداکثر حجم آپلود (MB)")}
      </div>
      <h2>همگام‌سازی با سایت مدرسه (پلاگین کلاس سایت)</h2>
      <p class="muted">اتصال با پلاگین «کلاس مجازی • ارتباط با سرور» سایت مدرسه از طریق bridge رمزنگاری‌شده انجام می‌شود.
      در مدیر افزونه‌های سایت برای همین پلاگین: «نشانی پرتال کلاس» را وارد کنید، گزینه‌های «اجازهٔ دریافت اطلاعات مدرسه»
      و «اجازهٔ همگام‌سازی رمزگذاری‌شدهٔ توکن ربات‌ها و گروه‌های مدرسه با سرور کلاس» را فعال کنید و «کلید مشترک» را
      دقیقاً در فیلد زیر وارد کنید. مسیر bridge روی سایت پیش‌فرض <span dir="ltr">/plugins/class-bridge.php</span> است.
      دانش‌آموز همگام‌شده با کد ملی + شماره سریال شناسنامه وارد می‌شود (رمز سایت او هم در صورت نصب
      <span dir="ltr">python3-bcrypt</span> روی سرور کار می‌کند). توکن <span dir="ltr">/api/sync/*</span> خروجی پورتال جداست.</p>
      <div class="field-row">
        {field("sync_site_url","آدرس سایت مدرسه", dir="ltr")}
        {field("sync_bridge_path","مسیر bridge پلاگین روی سایت", dir="ltr")}
        {field("sync_bridge_key","کلید مشترک bridge (۶۴ کاراکتر)", type="password", dir="ltr")}
        {field("sync_api_token","توکن همگام‌سازی (مشترک با سایت)", type="password", dir="ltr")}
        {select_field("sync_enabled","همگام‌سازی فعال باشد؟",[("0","خاموش"),("1","روشن")])}
        {select_field("sync_bot_from_site","دریافت توکن بات‌ها از سایت مدرسه",[("1","بله — از سایت دریافت شود"),("0","خیر — دستی در فرم بات‌ها")])}
      </div>
      <p class="muted">آخرین همگام‌سازی: {esc(s.get("sync_last_run") or "—")} {esc(s.get("sync_last_result") or "")}</p>

      <h2>بات‌های پیام‌رسان مدرسه (بله، تلگرام، روبیکا)</h2>
      <p class="muted">توکن بات‌ها فقط روی سرور نگه‌داری می‌شود و در هیچ خروجی عمومی نمایش داده نمی‌شود.
      گروه هر کلاس از صفحه «ضبط و رندر» به آن کلاس اختصاص داده می‌شود؛ فیلم‌های آماده به‌صورت قطعه‌های
      حداکثر ۴۵ مگابایتی ارسال می‌شوند چون سقف API پیام‌رسان‌ها ۵۰ مگابایت است.</p>
      <div class="field-row">
        {field("bot_bale_token","توکن بات بله", type="password", dir="ltr")}
        {field("bot_telegram_token","توکن بات تلگرام", type="password", dir="ltr")}
        {field("bot_rubika_token","توکن بات روبیکا", type="password", dir="ltr")}
        {field("telegram_api_base","آدرس پایه API تلگرام (اختیاری)", dir="ltr")}
        {field("bot_send_chunk_mb","حداکثر حجم هر قطعه فیلم (MB)")}
        {select_field("bot_attendance_enabled","ارسال خودکار گزارش حضور به گروه‌ها",[("0","خاموش"),("1","روشن")])}
      </div>
      <label>قالب پیام حضور و غیاب (کلیدهای مجاز: title, slug, date, present, absent, present_names, absent_names)</label>
      <textarea name="bot_attendance_template" rows="3">{esc(s.get("bot_attendance_template",""))}</textarea>
      <p><button class="btn">ذخیره تنظیمات</button></p>
    </form>
    <form method="post" action="/admin/sync/run" class="card">
      <h2 style="margin-top:0">اجرای همگام‌سازی اکنون</h2>
      <p class="muted">کلاس‌ها، دانش‌آموزان، دبیران و مدیران از سایت مدرسه خوانده و در همین پورتال ذخیره می‌شوند؛
      توکن بات‌ها نیز در صورت فعال بودن گزینه «دریافت توکن بات‌ها از سایت مدرسه» از سایت دریافت می‌شود.</p>
      <p><button class="btn">دانلود و همگام‌سازی از سایت مدرسه</button></p>
    </form>"""
    return layout(db, user, "تنظیمات", content, s)


def users_page(db, user, query):
    rows = db.conn.execute("SELECT * FROM users ORDER BY role, full_name").fetchall()
    body_rows = "".join(
        f'<tr><td>{esc(r["username"])}</td><td>{esc(r["full_name"])}</td>'
        f'<td><span class="badge">{esc(ROLE_LABELS.get(r["role"], r["role"]))}</span></td>'
        f'<td>{esc(r["student_code"])}</td><td>{esc(r["class_label"])}</td>'
        f'<td>{"فعال" if r["is_active"] else "غیرفعال"}</td>'
        f'<td><form method="post" action="/admin/users/{r["id"]}/toggle">'
        f'<button class="btn small secondary">فعال/غیرفعال</button></form></td></tr>'
        for r in rows)
    content = f"""
    <h1>کاربران</h1>{flash(query)}
    <form method="post" action="/admin/users/create" class="card">
      <h2 style="margin-top:0">افزودن کاربر</h2>
      <div class="field-row">
        <div><label>نام کاربری</label><input name="username" required></div>
        <div><label>رمز عبور</label><input name="password" required></div>
        <div><label>نام و نام خانوادگی</label><input name="full_name"></div>
        <div><label>نقش</label><select name="role">
          <option value="student">دانش‌آموز</option><option value="teacher">دبیر</option>
          <option value="admin">مدیر</option></select></div>
        <div><label>کد دانش‌آموزی/ملی</label><input name="student_code"></div>
        <div><label>موبایل</label><input name="phone"></div>
        <div><label>کلاس (برچسب)</label><input name="class_label"></div>
      </div>
      <p><button class="btn">افزودن</button></p>
    </form>
    <div class="card"><table><tr><th>نام کاربری</th><th>نام</th><th>نقش</th><th>کد</th>
    <th>کلاس</th><th>وضعیت</th><th></th></tr>{body_rows}</table></div>"""
    return layout(db, user, "کاربران", content)


def import_page(db, user, query, stats=None):
    stats_html = ""
    if stats:
        stats_html = ('<div class="alert ok">ایمپورت انجام شد — ایجاد: '
                      f'{stats["created"]} · به‌روزرسانی: {stats["updated"]} · '
                      f'کلاس جدید: {stats["classes_created"]} · عضویت: {stats["enrolled"]} · '
                      f'ردشده: {stats["skipped"]}</div>')
    content = f"""
    <h1>ورود دانش‌آموزان از فایل اکسل</h1>{flash(query)}{stats_html}
    <div class="card">
      <p>فایل <b>.xlsx</b> یا <b>.csv</b> را انتخاب کنید. ستون‌ها می‌توانند فارسی یا انگلیسی باشند:
      نام کاربری، نام و نام خانوادگی (یا نام/نام خانوادگی جدا)، کد دانش‌آموزی/کد ملی، کلاس، پایه، موبایل، رمز عبور.</p>
      <p class="muted">اگر رمز عبور در فایل نباشد، رمز اولیه همان کد دانش‌آموزی می‌شود (یا 123456).
      دانش‌آموزان رمز را بعد از اولین ورود از «حساب من» تغییر دهند.
      اگر ستون «کلاس» مقدار جدیدی داشته باشد، کلاس و اتاق گالنه آن به‌صورت خودکار ساخته می‌شود.</p>
      <form method="post" action="/admin/import" enctype="multipart/form-data">
        <label>فایل اکسل/CSV دانش‌آموزان</label>
        <input type="file" name="students_file" accept=".xlsx,.csv" required>
        <label>کلاس پیش‌فرض (اختیاری، اگر ستون کلاس در فایل نبود)</label>
        <input name="default_class">
        <p><button class="btn">ایمپورت دانش‌آموزان</button></p>
      </form>
      <h3>قالب نمونه</h3>
      <p><a href="/samples/students.csv">دانلود فایل نمونه CSV</a> — همین ساختار را در Excel ذخیره و آپلود کنید.</p>
    </div>"""
    return layout(db, user, "ورود از اکسل", content)


def classes_page(db, user, query):
    classes = visible_classes(db, user)
    teachers = {(t["id"]): t for t in db.list_users("teacher")}
    cards = ""
    for cls in classes:
        teacher = teachers.get(cls["teacher_id"])
        teacher_name = (teacher["full_name"] if teacher else "—")
        cards += f"""<div class="card class-card"><h3>{esc(cls["title"])}</h3>
          <p class="muted">{esc(cls["subject"])} · پایه {esc(cls["grade"])} · دبیر: {esc(teacher_name)}<br>
          گروه گالنه: <code dir="ltr">{esc(cls["galene_group"] or cls["slug"])}</code></p>
          <div class="flex"><a class="btn small" href="/classroom/{cls["id"]}">ورود به کلاس</a>
          {'' if user["role"] == "student" else f'<a class="btn small secondary" href="/classes/{cls["id"]}">مدیریت کلاس</a>'}</div></div>"""
    create_form = ""
    if user["role"] in ("admin", "teacher"):
        teacher_opts = "".join(
            f'<option value="{t["id"]}"{" selected" if t["id"]==user["id"] else ""}>{esc(t["full_name"] or t["username"])}</option>'
            for t in db.list_users("teacher"))
        if user["role"] == "admin":
            teacher_opts += "".join(
                f'<option value="{t["id"]}">{esc(t["full_name"] or t["username"])} (مدیر)</option>'
                for t in db.list_users("admin") if t["id"] != user["id"])
        create_form = f"""
        <form method="post" action="/classes" class="card">
          <h2 style="margin-top:0">ساخت اتاق کلاس جدید</h2>
          <div class="field-row">
            <div><label>عنوان کلاس</label><input name="title" required placeholder="مثال: ریاضی هفتم - ساعت ۱"></div>
            <div><label>دبیر</label><select name="teacher_id">{teacher_opts}</select></div>
            <div><label>درس</label><input name="subject"></div>
            <div><label>پایه</label><input name="grade"></div>
            <div><label>زمان/برنامه کلاس</label><input name="schedule_text" placeholder="شنبه و دوشنبه ۸ تا ۹"></div>
            <div><label>شناسه گروه گالنه (خالی = خودکار)</label><input name="galene_group" dir="ltr"></div>
          </div>
          <label>توضیحات</label><textarea name="description" rows="2"></textarea>
          <p><button class="btn">ساخت کلاس و اتاق گالنه</button></p>
        </form>"""
    content = f"<h1>کلاس‌ها</h1>{flash(query)}{create_form}<div class='grid'>{cards or '<div class=card>کلاسی یافت نشد.</div>'}</div>"
    return layout(db, user, "کلاس‌ها", content)


def class_detail_page(db, user, cls, query):
    members = class_members(db, cls["id"])
    member_ids = {m["id"] for m in members}
    teacher = db.get_user(cls["teacher_id"]) if cls["teacher_id"] else None
    member_rows = "".join(
        f'<tr><td>{esc(m["full_name"] or m["username"])}</td><td>{esc(m["username"])}</td>'
        f'<td>{esc(ROLE_LABELS.get(m["role"], m["role"]))}</td><td>{esc(m["student_code"])}</td>'
        f'<td><form method="post" action="/classes/{cls["id"]}/members/remove">'
        f'<input type="hidden" name="user_id" value="{m["id"]}"><button class="btn small danger">حذف از کلاس</button></form></td></tr>'
        for m in members)
    candidates = [u for u in db.list_users() if u["id"] not in member_ids and u["id"] != cls["teacher_id"]]
    cand_opts = "".join(f'<option value="{u["id"]}">{esc(u["full_name"] or u["username"])} ({esc(u["username"])} — {esc(ROLE_LABELS.get(u["role"], u["role"]))})</option>' for u in candidates)
    # today's attendance
    att_rows = db.conn.execute(
        "SELECT a.*, u.full_name, u.username, u.role FROM attendance a JOIN users u ON u.id=a.user_id "
        "WHERE a.class_id=? AND a.date=? ORDER BY u.full_name", (cls["id"], today_str())).fetchall()
    att_html = "".join(
        f'<tr><td>{esc(r["full_name"] or r["username"])}</td><td>{esc(r["manual_status"] or "حاضر (آنلاین)")}</td>'
        f'<td dir="ltr">{esc((r["last_seen"] or "")[11:19])}</td></tr>' for r in att_rows)
    books = db.conn.execute(
        "SELECT * FROM books WHERE class_id=? ORDER BY title", (cls["id"],)).fetchall()
    book_html = "".join(f'<li><a href="/files/books/{b["id"]}">{esc(b["title"])}</a> <span class="muted">({esc(b["kind"])})</span></li>' for b in books)
    manage = can_manage_class(user, cls)
    cls = refresh_class_live(db, cls)
    live_now = class_is_live(cls)
    bells_map = {per: (s, e) for per, s, e in _parse_bells(db.get_settings().get("sync_bells", ""))}
    today_name = FA_WEEKDAYS.get(datetime.now().astimezone().weekday(), "")
    today_rows = [r for r in _class_schedules(cls) if str(r.get("day") or "") == today_name]
    today_rows.sort(key=lambda r: int(r.get("period") or 0))
    lesson_now = current_lesson(db, cls)
    lesson_rows = ""
    for r in today_rows:
        per = int(r.get("period") or 0)
        bell = bells_map.get(per)
        badge = ""
        if lesson_now and int(lesson_now.get("period") or 0) == per:
            badge = ('<span class="badge on">زنگ جاری</span>' if lesson_now.get("state") == "now"
                     else '<span class="badge wait">زنگ بعدی</span>')
        tname = r.get("teacher_name") or ""
        if r.get("teacher_id"):
            tu = db.get_user(r["teacher_id"])
            if tu:
                tname = tu["full_name"] or tname
        lesson_rows += (f'<tr><td>زنگ {per}</td><td>{esc(r.get("subject") or "—")}</td>'
                        f'<td>{esc(tname or "—")}</td>'
                        f'<td dir="ltr">{esc(bell[0] if bell else "—")}–{esc(bell[1] if bell else "—")}</td>'
                        f'<td>{badge}</td></tr>')
    _live_per = int(cls["live_period"] or 0) if "live_period" in cls.keys() else 0
    live_line = (f'<span class="badge on">کلاس فعال است'
                 + (f' — زنگ {esc(_live_per)}' if _live_per else '')
                 + f' تا ساعت {esc((cls["live_ends_at"] or "")[11:16])}</span>'
                 if live_now else '<span class="badge off">کلاس فعال نیست — با ورود دبیر و انتخاب زنگ شروع می‌شود</span>')
    activate_forms = ""
    if manage:
        activate_forms = (f'<form method="post" action="/classes/{cls["id"]}/end-class"><button class="btn small danger">اتمام کلاس برای همه</button></form>'
                          if live_now else
                          '<p class="muted">با ورود دبیر/مدیر به کلاس و انتخاب زنگ، کلاس به‌صورت خودکار شروع می‌شود.</p>')
    lesson_card = f"""
    <div class="card"><h2>برنامه امروز ({esc(today_name)}) و وضعیت زنگ</h2>
      <p>{live_line}</p>
      {"<table><tr><th>زنگ</th><th>درس</th><th>دبیر</th><th>ساعت</th><th></th></tr>" + lesson_rows + "</table>" if lesson_rows else '<p class="muted">برای امروز برنامه‌ای همگام نشده است؛ با همگام‌سازی برنامه هفتگی از سایت، زنگ‌های امروز اینجا نمایش داده می‌شود.</p>'}
      {activate_forms}
    </div>"""
    content = f"""
    <h1>{esc(cls["title"])}</h1>{flash(query)}
    <div class="card">
      <p class="muted">{esc(cls["subject"])} · پایه {esc(cls["grade"])} · دبیر: {esc((teacher["full_name"] if teacher else "—") or "")}</p>
      <p>{esc(cls["description"])}</p>
      <div class="flex">
        <a class="btn" href="/classroom/{cls['id']}">{portal_icon("/classes")} ورود به کلاس زنده</a>
        <a class="btn secondary" href="/classes/{cls['id']}/attendance.csv">دانلود حضورغیاب امروز (CSV)</a>
      </div>
      <p class="muted">کلاس آنلاین، گفت‌وگو و تخته همه در صفحه‌ی کلاسِ همین پورتال برگزار می‌شود؛ ورود جداگانه‌ای لازم نیست.</p>
      {f'<form method="post" action="/classes/{cls["id"]}/sync"><button class="btn secondary">همگام‌سازی اتاق با Galene</button></form>' if manage else ""}
    </div>
    {lesson_card}
    <div class="card"><h2>اعضای کلاس ({len(members)})</h2>
      <table><tr><th>نام</th><th>نام کاربری</th><th>نقش</th><th>کد</th><th></th></tr>{member_rows}</table>
      {f'''<form method="post" action="/classes/{cls["id"]}/members/add" class="flex" style="margin-top:14px">
        <select name="user_id" style="max-width:420px">{cand_opts}</select>
        <button class="btn small">افزودن به کلاس</button></form>''' if manage else ""}
    </div>
    <div class="card"><h2>حضور و غیاب امروز</h2>
      {"<table><tr><th>دانش‌آموز</th><th>وضعیت</th><th>آخرین حضور</th></tr>"+att_html+"</table>" if att_html else '<p class="muted">هنوز برای امروز حضوری ثبت نشده است.</p>'}
      {'''<form method="post" action="/classes/''' + str(cls["id"]) + '''/attendance/manual" class="flex" style="margin-top:14px">
        <select name="user_id" style="max-width:300px">''' + "".join(f'<option value="{m["id"]}">{esc(m["full_name"] or m["username"])}</option>' for m in members) + '''</select>
        <select name="status" style="max-width:180px"><option>حاضر</option><option>غایب</option><option>دیر آمده</option><option>مرخصی</option></select>
        <button class="btn small secondary">ثبت دستی وضعیت</button></form>''' if manage else ""}
    </div>
    <div class="card"><h2>کتاب‌های این کلاس</h2><ul>{book_html or '<li class="muted">کتابی برای این کلاس در بانک کتاب ثبت نشده است.</li>'}</ul>
    <a href="/books">مشاهده بانک کتاب</a></div>"""
    return layout(db, user, cls["title"], content)


def classroom_page(db, user, cls):
    """Integrated live classroom: our own UI on top of the Galene media
    protocol (audio/video/chat/recording stay inside the portal).

    Rendered as a standalone fullscreen page: ONLY classroom elements
    are shown — no portal header, sidebar, menus or legacy presence
    cards. Participants + chat live in one tabbed side panel, and the
    live attendance count appears as a pill in the stage head.
    """
    s = db.get_settings()
    cls = refresh_class_live(db, cls)
    lesson_now = current_lesson(db, cls)
    live_now = class_is_live(cls)
    ensure_whiteboard(db, cls["id"])
    wb = db.conn.execute("SELECT * FROM whiteboards WHERE class_id=?", (cls["id"],)).fetchone()
    bg_book = db.conn.execute("SELECT * FROM books WHERE id=?", (wb["background_book_id"],)).fetchone() if wb and wb["background_book_id"] else None
    can_draw = can_manage_class(user, cls) or (s.get("allow_student_draw") == "1" and user["role"] == "student")
    books = [b for b in db.conn.execute("SELECT * FROM books ORDER BY title").fetchall()
             if book_visible_to(b, user, db)]
    book_opts = '<option value="">— تخته خالی —</option>' + "".join(
        f'<option value="{b["id"]}"{" selected" if bg_book and bg_book["id"]==b["id"] else ""}>{esc(b["title"])} ({esc(b["kind"])})</option>' for b in books)
    board_tools = ""
    if s.get("whiteboard_enabled") == "1":
        manage_cls = can_manage_class(user, cls)
        book_row = ""
        if manage_cls:
            book_row = f"""
            <div class="board-book-row">
              <select id="backgroundBook" style="max-width:320px">{book_opts}</select>
              <button class="btn small" id="setBackground" type="button">قرار دادن روی تخته</button>
              <input type="file" id="boardUpload" accept=".pdf,image/*,video/*" style="max-width:220px">
              <button class="btn small secondary" id="boardUploadBtn" type="button">بارگذاری فایل روی تخته</button>
            </div>"""
        toolbar_html = ""
        if can_draw:
            toolbar_html = f"""
            <div class="board-toolbar" id="boardToolbar">
              <button class="wbtn active" id="wbToolPen" type="button" title="قلم" aria-label="قلم">{_svg_icon('pen', 19)}</button>
              <button class="wbtn" id="wbToolErase" type="button" title="پاک‌کن" aria-label="پاک‌کن">{_svg_icon('eraser', 19)}</button>
              <button class="wbtn" id="wbToolLaser" type="button" title="اشاره‌گر لیزری" aria-label="اشاره‌گر لیزری">{_svg_icon('laser', 19)}</button>
              <button class="wbtn" id="wbToolHand" type="button" title="تعامل با فایل (اسکرول و کنترل فیلم)" aria-label="تعامل با فایل">{_svg_icon('mouse', 19)}</button>
              <span class="wsep"></span>
              <input type="color" id="brushColor" value="#facc15" title="رنگ قلم" aria-label="رنگ قلم">
              <input type="range" id="brushSize" min="1" max="14" value="4" title="ضخامت قلم" aria-label="ضخامت قلم">
              <span class="wsep"></span>
              <button class="wbtn" id="wbZoomOut" type="button" title="کوچک‌نمایی" aria-label="کوچک‌نمایی">{_svg_icon('minus', 18)}</button>
              <span class="zoom-label" id="wbZoomLabel">۱۰۰٪</span>
              <button class="wbtn" id="wbZoomIn" type="button" title="بزرگ‌نمایی" aria-label="بزرگ‌نمایی">{_svg_icon('plus', 18)}</button>
              <button class="wbtn" id="wbZoomReset" type="button" title="بازنشانی نما" aria-label="بازنشانی نما">{_svg_icon('frame', 18)}</button>
              <span class="wsep"></span>
              <button class="wbtn danger" id="clearBoard" type="button" title="پاک کردن همه نوشته‌ها" aria-label="پاک کردن همه">{_svg_icon('trash', 18)}</button>
            </div>"""
        board_tools = f"""
        <div class="board-section"><h2>تخته تعاملی</h2>
          <p class="muted">با قلم روی فایل بنویسید؛ پاک‌کن، اشاره‌گر لیزری و بزرگ‌نمایی در نوار ابزار شناور تخته است.
          روی موبایل با دو انگشت می‌توانید بزرگ‌نمایی کنید.</p>
          {book_row}
          <div class="board-wrap" id="boardWrap" data-class-id="{cls['id']}" data-can-draw="{1 if can_draw else 0}">
            <div class="board-inner" id="boardInner">
              <div class="board-bg" id="boardBg">{book_background_html(db, bg_book)}</div>
              <canvas id="boardCanvas" style="pointer-events:{'auto' if can_draw else 'none'}"></canvas>
              <div class="wb-laser" id="wbLaser" hidden></div>
            </div>
            {toolbar_html}
          </div>
        </div>"""
    slug = cls["galene_group"] or cls["slug"]
    record_btn = ('<button class="tbtn" id="btnRecord" type="button" hidden title="شروع ضبط" aria-label="ضبط کلاس">شروع ضبط</button>'
                  if user["role"] in ("admin", "teacher") else "")
    extra = (f'<meta name="class-id" content="{cls["id"]}">'
             f'<meta name="galene-group" content="{esc(urllib.parse.quote(slug))}">'
             f'<meta name="galene-base" content="{esc((s.get("galene_base_url") or "").rstrip("/"))}">'
             f'<meta name="galene-username" content="{esc(urllib.parse.quote(user["username"]))}">'
             f'<meta name="heartbeat-seconds" content="{esc(s.get("heartbeat_seconds", "15"))}">')
    if user["role"] == "student" and not live_now:
        lesson_txt = ""
        if lesson_now:
            lesson_txt = (f"زنگ {lesson_now.get('period')} — {esc(lesson_now.get('subject') or '')}"
                          + (f" — دبیر: {esc(lesson_now.get('teacher_name') or '')}"
                             if lesson_now.get("teacher_name") else ""))
        return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>{esc(cls["title"])} | در انتظار شروع کلاس</title>
<link rel="stylesheet" href="/static/style.css?v=9">
<style>:root{{--primary:{esc(s.get("primary_color") or "#173a65")};--accent:{esc(s.get("accent_color") or "#2563eb")}}}</style>
</head>
<body class="waiting-page">
<div class="waiting-card">
  <h1>{esc(cls["title"])}</h1>
  <p class="muted">کلاس هنوز توسط دبیر فعال نشده است.</p>
  {f'<p><span class="lesson-chip">{lesson_txt}</span></p>' if lesson_txt else ""}
  <p class="muted">به‌محض فعال‌سازی دبیر، کلاس به‌صورت خودکار برای شما بارگذاری می‌شود.</p>
  <p><a class="btn secondary" href="/classes/{cls['id']}">بازگشت به صفحه کلاس</a></p>
</div>
</body></html>"""
    if can_manage_class(user, cls) and not live_now:
        _bells_map = {per: (s_, e_) for per, s_, e_ in _parse_bells(s.get("sync_bells", ""))}
        _today_name = FA_WEEKDAYS.get(datetime.now().astimezone().weekday(), "")
        _entries = [r for r in _class_schedules(cls) if str(r.get("day") or "") == _today_name]
        _entries.sort(key=lambda r: int(r.get("period") or 0))
        _sel_per = int(lesson_now.get("period") or 0) if lesson_now else 0
        if not _sel_per and _entries:
            _sel_per = int(_entries[0].get("period") or 0)
        if not _sel_per:
            _sel_per = 1
        _cards = ""
        for _per in ([int(r.get("period") or 0) for r in _entries] or [1, 2, 3, 4]):
            _entry = next((r for r in _entries if int(r.get("period") or 0) == _per), {})
            _bell = _bells_map.get(_per)
            _tname = _entry.get("teacher_name") or ""
            if _entry.get("teacher_id"):
                _tu = db.get_user(_entry["teacher_id"])
                if _tu:
                    _tname = _tu["full_name"] or _tname
            _badge = ""
            if lesson_now and int(lesson_now.get("period") or 0) == _per:
                _badge = ('<span class="badge on">زنگ جاری</span>' if lesson_now.get("state") == "now"
                          else '<span class="badge wait">زنگ بعدی</span>')
            _when = f'<span dir="ltr">{_bell[0]} تا {_bell[1]}</span>' if _bell else ""
            _cards += (f'<label class="period-card{" selected" if _per == _sel_per else ""}">'
                       f'<input type="radio" name="period" value="{_per}"{" checked" if _per == _sel_per else ""}>'
                       f'<span class="pc-main">زنگ {_per} — {esc(_entry.get("subject") or "کلاس")}'
                       + (f' — {esc(_tname)}' if _tname else "") + '</span>'
                       f'<span class="pc-side">{_when}{_badge}</span></label>')
        return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>انتخاب زنگ | {esc(cls["title"])}</title>
<link rel="stylesheet" href="/static/style.css?v=9">
<style>:root{{--primary:{esc(s.get("primary_color") or "#173a65")};--accent:{esc(s.get("accent_color") or "#2563eb")}}}</style>
</head>
<body class="waiting-page">
<div class="waiting-card wide">
  <h1>{esc(cls["title"])}</h1>
  <p class="muted">زنگ موردنظر را انتخاب کنید؛ با ورود، همان زنگ برای دانش‌آموزان شروع می‌شود.</p>
  <div class="period-list">{_cards}</div>
  <p><button class="btn" id="enterClassBtn" type="button">ورود و شروع زنگ</button></p>
  <p><a class="btn secondary" href="/classes/{cls['id']}">بازگشت به صفحه کلاس</a></p>
</div>
<script>
(function(){{var b=document.getElementById('enterClassBtn');
document.querySelectorAll('input[name="period"]').forEach(function(r){{r.addEventListener('change',function(){{document.querySelectorAll('.period-card').forEach(function(c){{c.classList.remove('selected');}});var card=r.closest('.period-card');if(card)card.classList.add('selected');}});}});
b.addEventListener('click',function(){{var sel=document.querySelector('input[name="period"]:checked');
var p=sel?parseInt(sel.value,10)||0:0; b.disabled=true;
fetch('/api/classes/{cls['id']}/activate',{{method:'POST',credentials:'same-origin',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{period:p}})}})
.then(function(r){{if(!r.ok)throw new Error(r.status);location.href='/classroom/{cls['id']}?t='+Date.now();}})
.catch(function(){{b.disabled=false;window.alert('شروع زنگ انجام نشد؛ دوباره تلاش کنید.');}});}});}})();
</script>
</body></html>"""
    users_svg = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
                 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                 '<circle cx="9" cy="8" r="3.5"/><path d="M3 20c1.2-3.2 3.4-4.5 6-4.5s4.8 1.3 6 4.5"/>'
                 '<path d="M16 5.5a3.5 3.5 0 0 1 0 6.5M17.5 15.7c1.9.6 3 2 3.5 4.3"/></svg>')
    period_select = ""
    if can_manage_class(user, cls):
        _bells_map = {per: (s_, e_) for per, s_, e_ in _parse_bells(s.get("sync_bells", ""))}
        _today_name = FA_WEEKDAYS.get(datetime.now().astimezone().weekday(), "")
        _entries = [r for r in _class_schedules(cls) if str(r.get("day") or "") == _today_name]
        _entries.sort(key=lambda r: int(r.get("period") or 0))
        _sel_per = int(cls["live_period"] or 0) if "live_period" in cls.keys() else 0
        if not _sel_per and lesson_now:
            _sel_per = int(lesson_now.get("period") or 0)
        _opts = ""
        if _entries:
            for _r in _entries:
                _per = int(_r.get("period") or 0)
                _bell = _bells_map.get(_per)
                _tname = _r.get("teacher_name") or ""
                if _r.get("teacher_id"):
                    _tu = db.get_user(_r["teacher_id"])
                    if _tu:
                        _tname = _tu["full_name"] or _tname
                _lbl = f"زنگ {_per} — {_r.get('subject') or '—'}"
                if _tname:
                    _lbl += f" — {_tname}"
                if _bell:
                    _lbl += f" ({_bell[0]} تا {_bell[1]})"
                _opts += f'<option value="{_per}"{" selected" if _per == _sel_per else ""}>{esc(_lbl)}</option>'
        else:
            for _per in (1, 2, 3, 4):
                _bell = _bells_map.get(_per)
                _lbl = f"زنگ {_per}" + (f" ({_bell[0]} تا {_bell[1]})" if _bell else "")
                _opts += f'<option value="{_per}"{" selected" if _per == _sel_per else ""}>{esc(_lbl)}</option>'
        period_select = (f'<label class="period-pick">زنگ کلاس: '
                         f'<select id="periodSelect">{_opts}</select></label>')
    lesson_bar = ""
    if lesson_now or can_manage_class(user, cls):
        chip = ""
        if lesson_now:
            bell_txt = (f" ساعت {lesson_now['start']} تا {lesson_now['end']}"
                        if lesson_now.get("start") else "")
            state_txt = {"now": "در حال برگزاری", "next": "زنگ بعدی",
                         "done": "برگزار شد", "today": "امروز"}.get(lesson_now.get("state"), "")
            chip = (f'<span class="lesson-chip">زنگ {lesson_now.get("period")} · '
                    f'{esc(lesson_now.get("subject") or "کلاس")} — '
                    f'{esc(lesson_now.get("teacher_name") or "دبیر کلاس")}{esc(bell_txt)}'
                    f' <b>({esc(state_txt)})</b></span>')
        actions = ""
        if can_manage_class(user, cls):
            actions = period_select + ('<span class="live-badge">کلاس فعال است</span>' if live_now else '')
        lesson_bar = f'<div class="lesson-bar" id="lessonBar">{chip}{actions}</div>'
    body = f"""
    <div class="classroom-shell">
      <div class="classroom-main">
        <div class="card live-card">
          {lesson_bar}
          <div class="stage-head">
            <span class="status-pill wait"><span class="status-dot"></span><span id="liveStatus">در حال اتصال به کلاس…</span></span>
            <span class="presence-pill" id="presencePill" hidden>{users_svg}<span id="presencePillText"></span></span>
            <span class="stage-title">{esc(cls["title"])}</span>
            <span class="session-timer" id="sessionTimer" hidden>00:00</span>
          </div>
          <div class="alert err" id="liveError" hidden>
            <span id="liveErrorText"></span>
            <button class="btn small" id="btnReconnect" type="button">تلاش دوباره</button>
          </div>
          <div class="video-grid" id="videoGrid"></div>
          <div id="captionBar" class="caption-bar" hidden></div>
          <div class="toolbar" id="liveControls">
            <button class="tbtn" id="btnCamera" type="button" disabled title="دوربین" aria-label="دوربین">دوربین</button>
            <button class="tbtn" id="btnMic" type="button" disabled title="میکروفون" aria-label="میکروفون">میکروفون</button>
            <button class="tbtn" id="btnScreen" type="button" disabled title="اشتراک صفحه" aria-label="اشتراک صفحه">اشتراک صفحه</button>
            {record_btn}
            <button class="tbtn" id="btnRaise" type="button" disabled title="دست بلند" aria-label="دست بلند">دست بلند</button>
            <a class="tbtn leave" id="btnLeave" href="/classes/{cls['id']}" data-manage="{1 if can_manage_class(user, cls) else 0}" title="ترک کلاس">ترک کلاس</a>
          </div>
          <p class="stage-hint" style="text-align:center;margin-top:8px">برای روشن کردن دوربین/میکروفون مرورگر از شما اجازه می‌خواهد.</p>
        {board_tools}
        </div>
        <div class="card side-card">
          <div class="tabs" role="tablist">
            <button class="tab-btn active" id="tabBtnParticipants" type="button">شرکت‌کنندگان <span class="tab-count" id="partCount" hidden>0</span></button>
            <button class="tab-btn" id="tabBtnChat" type="button">گفت‌وگو <span class="tab-count alert" id="chatUnread" hidden>0</span></button>
          </div>
          <div id="tabParticipants">
            <div id="participants"><p class="muted">در حال اتصال…</p></div>
          </div>
          <div id="tabChat" hidden>
            <div class="muted" id="chatDestWrap" hidden>پیام خصوصی به <b id="chatDestName"></b>
              <button class="btn small secondary" id="chatDestClear" type="button">لغو (ارسال برای همه)</button></div>
            <div class="chat-box" id="chatBox"></div>
            <div class="chat-send">
              <input id="chatInput" placeholder="پیام بنویسید و Enter بزنید…" autocomplete="off">
              <button class="send-btn" id="chatSend" type="button" title="ارسال پیام" aria-label="ارسال پیام">ارسال</button>
            </div>
            <input type="file" id="fileInput" hidden>
          </div>
        </div>
      </div>
    </div>
    <div class="modal-backdrop" id="leaveModal" hidden>
      <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="leaveModalTitle">
        <h3 id="leaveModalTitle">ترک کلاس</h3>
        <p class="muted">با «خروج خودم» فقط شما خارج می‌شوید؛ اگر تا ۵ دقیقه برنگردید، کلاس برای همه دانش‌آموزان بسته می‌شود.
        با «اتمام کلاس برای همه»، زنگ همین حالا برای همه پایان می‌یابد.</p>
        <div class="modal-actions">
          <button class="btn" id="leaveAllBtn" type="button">اتمام کلاس برای همه</button>
          <button class="btn secondary" id="leaveSelfBtn" type="button">خروج خودم</button>
          <button class="btn secondary" id="leaveCancelBtn" type="button">انصراف</button>
        </div>
      </div>
    </div>"""
    scripts = ('<script src="/static/galene-protocol.js?v=1"></script>'
               '<script src="/static/classroom.js?v=12" defer></script>'
               '<script src="/static/app.js?v=5" defer></script>')
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(cls["title"])} | کلاس زنده — {esc(s.get("school_name") or "مدرسه")}</title>
<link rel="stylesheet" href="/static/style.css?v=9">
<link rel="preload" as="font" type="font/woff2" crossorigin href="/static/fonts/Shabnam-FD.woff2">
<style>:root{{--primary:{esc(s.get("primary_color") or "#173a65")};--accent:{esc(s.get("accent_color") or "#2563eb")}}}</style>
{extra}
</head>
<body class="classroom-page">
{body}
{scripts}
</body></html>"""
def books_page(db, user, query):
    all_books = db.conn.execute(
        "SELECT b.*, c.title class_title FROM books b LEFT JOIN classes c ON c.id=b.class_id ORDER BY b.created_at DESC"
    ).fetchall()
    visible = [b for b in all_books if book_visible_to(b, user, db)]
    rows = "".join(
        f'<tr><td><a href="/files/books/{b["id"]}">{esc(b["title"])}</a></td><td>{esc(b["subject"])}</td>'
        f'<td>{esc(b["grade"])}</td><td>{esc(b["author"])}</td><td><span class="badge">{esc(b["kind"])}</span></td>'
        f'<td>{esc(b["class_title"] or "بانک عمومی")}</td></tr>' for b in visible)
    upload_form = ""
    if user["role"] in ("admin", "teacher"):
        class_opts = '<option value="">— بانک عمومی (همه کلاس‌ها) —</option>' + "".join(
            f'<option value="{c["id"]}">{esc(c["title"])}</option>' for c in visible_classes(db, user))
        upload_form = f"""
        <form method="post" action="/books/upload" enctype="multipart/form-data" class="card">
          <h2 style="margin-top:0">افزودن کتاب/فایل به بانک کتاب</h2>
          <div class="field-row">
            <div><label>عنوان کتاب</label><input name="title" required></div>
            <div><label>فایل (PDF، عکس، فیلم)</label><input type="file" name="book_file" accept=".pdf,.mp4,.webm,.mov,.mkv,.jpg,.jpeg,.png,.webp,.gif" required></div>
            <div><label>درس</label><input name="subject"></div>
            <div><label>پایه</label><input name="grade"></div>
            <div><label>پدیدآورنده</label><input name="author"></div>
            <div><label>اختصاص به کلاس</label><select name="class_id">{class_opts}</select></div>
          </div>
          <label>توضیحات</label><textarea name="description" rows="2"></textarea>
          <p><button class="btn">آپلود در بانک کتاب</button></p>
        </form>"""
    content = f"""<h1>بانک کتاب و منابع تدریس</h1>{flash(query)}{upload_form}
    <div class="card"><table><tr><th>عنوان</th><th>درس</th><th>پایه</th><th>پدیدآورنده</th><th>نوع</th><th>کلاس</th></tr>
    {rows or '<tr><td colspan="6" class="muted">هنوز کتابی ثبت نشده است.</td></tr>'}</table></div>
    <p class="muted">از صفحه کلاس زنده می‌توانید هر کتابی را روی تخته تعاملی قرار دهید تا دانش‌آموزان همان صفحه را ببینند و دبیر روی آن تدریس کند.</p>"""
    return layout(db, user, "بانک کتاب", content)


def reports_page(db, user, query):
    """Attendance reports: held class sessions with per-student presence
    duration (minutes + % of the whole session as a progress bar) and a
    one-click bot send for each session. Teachers see their own held
    classes; admins see every held class."""
    def _secs(row):
        s = row["presence_seconds"] or 0
        if s:
            return int(s)
        if row["first_seen"] and row["last_seen"]:
            try:
                return max(0, int((datetime.fromisoformat(row["last_seen"])
                                   - datetime.fromisoformat(row["first_seen"])).total_seconds()))
            except Exception:
                return 0
        return 0

    def _span(a, b):
        try:
            return max(0, int((datetime.fromisoformat(b)
                               - datetime.fromisoformat(a)).total_seconds()))
        except Exception:
            return 0

    if user["role"] == "admin":
        sessions = db.conn.execute(
            "SELECT a.class_id, a.date, MIN(a.first_seen) first_seen, MAX(a.last_seen) last_seen "
            "FROM attendance a GROUP BY a.class_id, a.date "
            "ORDER BY a.date DESC, a.class_id LIMIT 200").fetchall()
    else:
        sessions = db.conn.execute(
            "SELECT a.class_id, a.date, MIN(a.first_seen) first_seen, MAX(a.last_seen) last_seen "
            "FROM attendance a JOIN classes c ON c.id=a.class_id "
            "WHERE c.teacher_id=? OR EXISTS(SELECT 1 FROM attendance a2 "
            "WHERE a2.class_id=a.class_id AND a2.date=a.date AND a2.user_id=?) "
            "GROUP BY a.class_id, a.date ORDER BY a.date DESC, a.class_id LIMIT 200",
            (user["id"], user["id"])).fetchall()
    class_by_id = {c["id"]: c for c in db.conn.execute("SELECT * FROM classes").fetchall()}

    blocks = ""
    for sess in sessions:
        cls = class_by_id.get(sess["class_id"])
        if not cls:
            continue
        att = {r["user_id"]: r for r in db.conn.execute(
            "SELECT * FROM attendance WHERE class_id=? AND date=?",
            (cls["id"], sess["date"])).fetchall()}
        session_seconds = _span(sess["first_seen"] or "", sess["last_seen"] or "")
        if not session_seconds:
            session_seconds = max([_secs(r) for r in att.values()] + [0])
        members = class_members(db, cls["id"])
        present_rows, absent_names = [], []
        for m in members:
            a = att.get(m["id"])
            is_present = bool(a and a["manual_status"] == "حاضر") or bool(
                a and (a["last_seen"] or a["first_seen"]) and a["manual_status"] != "غایب")
            name = m["full_name"] or m["username"]
            if is_present and a:
                secs = _secs(a)
                mins = round(secs / 60)
                pct = round(100 * secs / session_seconds) if session_seconds else 0
                pct = max(0, min(100, pct))
                present_rows.append(
                    f'<tr><td>{esc(name)} <span class="badge">{esc(ROLE_LABELS.get(m["role"], m["role"]))}</span></td>'
                    f'<td>{mins} دقیقه</td>'
                    f'<td><div class="prog"><span style="width:{pct}%"></span></div></td>'
                    f'<td>{pct}٪</td></tr>')
            else:
                absent_names.append(esc(name))
        present_rows.sort()
        time_range = "—"
        if sess["first_seen"] and sess["last_seen"]:
            time_range = f'{esc(sess["first_seen"][11:16])} تا {esc(sess["last_seen"][11:16])}'
        sess_mins = round(session_seconds / 60)
        groups_count = db.conn.execute(
            "SELECT COUNT(*) c FROM class_bot_groups WHERE class_id=?",
            (cls["id"],)).fetchone()["c"]
        send_cell = (f'<form method="post" action="/reports/attendance-send">'
                     f'<input type="hidden" name="class_id" value="{cls["id"]}">'
                     f'<input type="hidden" name="date" value="{esc(sess["date"])}">'
                     f'<button class="btn small secondary">ارسال گزارش حضور با بات اطلاع‌رسانی مدرسه</button></form>')
        blocks += f"""
    <details class="card report-session">
      <summary><b>{esc(cls["title"])}</b>
        <span class="muted">{esc(cls["grade"])} · {esc(sess["date"])} · ساعت {time_range} ·
        مدت جلسه: {sess_mins} دقیقه · حاضر: {len(present_rows)} از {len(members)}</span></summary>
      <div class="report-body">
        <h3>حاضرین و مدت حضور</h3>
        <table><tr><th>نام</th><th>مدت حضور</th><th>درصد حضور از کل جلسه</th><th></th></tr>
        {''.join(present_rows) or '<tr><td colspan="4" class="muted">کسی حاضر نبوده است.</td></tr>'}</table>
        <h3>غایبین</h3>
        <p>{'، '.join(absent_names) or '<span class="muted">همه حاضر بوده‌اند.</span>'}</p>
        <p>{send_cell}</p>
      </div>
    </details>"""
    content = f"""
    <h1>گزارشات حضور و غیاب</h1>{flash(query)}
    <div class="alert warn">کلاس‌های برگزار‌شده را می‌بینید؛ با کلیک روی هر رکورد، فهرست حاضرین و غایبین
    و مدت حضور هر دانش‌آموز (به دقیقه و درصد از کل زمان جلسه) باز می‌شود. گزارش هر جلسه را
    با بات اطلاع‌رسانی مدرسه (سایت) و بدون نیاز به تخصیص گروه ارسال می‌شود.</div>
    {blocks or '<div class="card muted">هنوز کلاس برگزار‌شده‌ای ثبت نشده است.</div>'}"""
    return layout(db, user, "گزارشات", content)


def recordings_page(db, user, query):
    rows = db.conn.execute(
        "SELECT r.*, c.title class_title FROM recordings r LEFT JOIN classes c ON c.id=r.class_id "
        "ORDER BY r.scheduled_at DESC, r.id DESC").fetchall()
    status_label = {"scheduled": "در صف (زمان‌بندی‌شده)", "rendering": "در حال رندر",
                    "done": "آماده", "failed": "ناموفق", "cancelled": "لغوشده"}
    s = db.get_settings()
    groups = db.conn.execute(
        "SELECT g.*, c.title class_title FROM class_bot_groups g "
        "LEFT JOIN classes c ON c.id=g.class_id ORDER BY c.title, g.platform, g.id").fetchall()
    group_by_class = {}
    for g in groups:
        group_by_class.setdefault(g["class_id"], []).append(g)

    def group_options(class_id):
        gs = group_by_class.get(class_id, [])
        opts = ""
        if len(gs) > 1:
            opts += '<option value="all">همه گروه‌های کلاس</option>'
        for g in gs:
            label = PLATFORM_LABELS.get(g["platform"], g["platform"])
            opts += (f'<option value="{g["id"]}">{esc(label)} — '
                     f'{esc(g["title"] or g["chat_id"])}</option>')
        return opts

    body = ""
    for r in rows:
        badge_cls = {"scheduled": "wait", "rendering": "wait", "done": "on", "failed": "off", "cancelled": "off"}.get(r["status"], "")
        remaining = ""
        if r["status"] == "scheduled":
            sched = r["scheduled_at"] or ""
            remaining = f'<br><span class="muted">رندر از: {esc(sched[11:16])} ({esc(sched[:10])})</span>'
        out = ""
        if r["status"] == "done" and r["output_path"]:
            out = f'<a href="/recording-output/{r["id"]}">{esc(os.path.basename(r["output_path"]))}</a>'
            try:
                out += f'<br><span class="muted">{esc(fmt_size(os.path.getsize(r["output_path"])))}</span>'
            except OSError:
                pass
        cancel = (f'<form method="post" action="/recordings/{r["id"]}/cancel"><button class="btn small danger">لغو</button></form>'
                  if r["status"] == "scheduled" else "")
        delete_btn = ""
        if r["status"] != "rendering":
            delete_btn = (f'<form method="post" action="/recordings/{r["id"]}/delete" '
                          f'onsubmit="return confirm(\'این فیلم رندرشده از سرور حذف شود؟\')">'
                          f'<button class="btn small danger">حذف فیلم</button></form>')
        send_cell = ""
        if r["status"] == "done" and r["output_path"] and r["class_id"]:
            if group_by_class.get(r["class_id"]):
                send_cell = (f'<form method="post" action="/recordings/{r["id"]}/send">'
                             f'<select name="group_id">{group_options(r["class_id"])}</select> '
                             f'<button class="btn small secondary">ارسال فیلم به گروه</button></form>')
            else:
                send_cell = '<span class="muted">گروهی برای این کلاس ثبت نشده است</span>'
        log_html = ""
        if r["log"]:
            log_html = ('<details><summary>لاگ</summary><pre class="log">'
                        + esc(r["log"]) + "</pre></details>")
        body += (f'<tr><td>{esc(r["title"])}</td><td>{esc(r["class_title"] or "—")}</td>'
                 f'<td><span class="badge {badge_cls}">{esc(status_label.get(r["status"], r["status"]))}</span>{remaining}</td>'
                 f'<td>{out}</td><td>{send_cell}</td><td>{cancel}{delete_btn}{log_html}</td></tr>')

    grows = ""
    for g in groups:
        plat = PLATFORM_LABELS.get(g["platform"], g["platform"])
        grows += (f'<tr><td>{esc(g["class_title"] or "—")}</td><td>{esc(plat)}</td>'
                  f'<td dir="ltr" style="text-align:left">{esc(g["chat_id"])}</td><td>{esc(g["title"])}</td>'
                  f'<td><form method="post" action="/recordings/groups/{g["id"]}/delete">'
                  f'<button class="btn small danger">حذف</button></form></td></tr>')

    logs = db.conn.execute("SELECT * FROM bot_send_log ORDER BY id DESC LIMIT 10").fetchall()
    kind_label = {"attendance": "گزارش حضور", "recording": "فیلم ضبط"}
    lrows = ""
    for l in logs:
        st = "موفق" if l["status"] == "ok" else "ناموفق"
        detail = esc(l["message"] or (f"{l['parts']} قطعه" if l["parts"] else ""))
        lrows += (f'<tr><td>{esc((l["created_at"] or "")[:16].replace("T", " "))}</td>'
                  f'<td>{esc(kind_label.get(l["kind"], l["kind"]))}</td>'
                  f'<td>{esc(PLATFORM_LABELS.get(l["platform"], l["platform"]))}</td>'
                  f'<td>{esc(st)}</td><td>{detail}</td></tr>')

    token_status = "، ".join(
        f'{PLATFORM_LABELS[p]}: {"تنظیم شده" if (s.get("bot_" + p + "_token") or "").strip() else "تنظیم نشده"}'
        for p in ("bale", "telegram", "rubika"))
    class_opts = "".join(
        f'<option value="{c["id"]}">{esc(c["title"])}</option>' for c in visible_classes(db, user))
    inventory = db.conn.execute(
        "SELECT * FROM bot_groups ORDER BY platform, title, id").fetchall()
    inv_by_platform = {"bale": [], "telegram": [], "rubika": []}
    for g in inventory:
        inv_by_platform.setdefault(g["platform"], []).append(g)

    def inv_options(platform, current_chat):
        opts = '<option value="">— ندارد —</option>'
        for g in inv_by_platform.get(platform, []):
            sel = " selected" if current_chat == g["chat_id"] else ""
            label = g["title"] or g["chat_id"]
            opts += f'<option value="{esc(g["chat_id"])}"{sel}>{esc(label)} ({esc(g["chat_id"])})</option>'
        return opts

    assign_blocks = ""
    for c in visible_classes(db, user):
        cur = {g["platform"]: g["chat_id"] for g in group_by_class.get(c["id"], [])}
        assign_blocks += f"""
        <form method="post" action="/recordings/groups/assign" class="assign-row">
          <b>{esc(c["title"])}</b>
          <label>بله <select name="bale_chat_id">{inv_options("bale", cur.get("bale", ""))}</select></label>
          <label>تلگرام <select name="telegram_chat_id">{inv_options("telegram", cur.get("telegram", ""))}</select></label>
          <label>روبیکا <select name="rubika_chat_id">{inv_options("rubika", cur.get("rubika", ""))}</select></label>
          <input type="hidden" name="class_id" value="{c["id"]}">
          <button class="btn small">ذخیره تخصیص</button>
        </form>"""
    inventory_rows = ""
    for g in inventory:
        inventory_rows += (f'<tr><td>{esc(PLATFORM_LABELS.get(g["platform"], g["platform"]))}</td>'
                           f'<td>{esc(g["title"] or "—")}</td>'
                           f'<td dir="ltr" style="text-align:left">{esc(g["chat_id"])}</td></tr>')
    content = f"""
    <h1>ضبط کلاس‌ها و صف رندر با تأخیر</h1>{flash(query)}
    <div class="alert warn">تنظیم فعلی: رندر هر ضبط <b>{esc(s.get("recording_delay_minutes"))} دقیقه</b> بعد از پایان کلاس
    به صف می‌رود{(" و فقط در بازه کم‌ترافیک " + esc(s.get("recording_offpeak_start")) + " تا " + esc(s.get("recording_offpeak_end"))) if s.get("recording_offpeak_start") else ""}؛
    حداکثر یک رندر هم‌زمان و با اولویت پایین CPU اجرا می‌شود تا کلاس‌های زنده کند نشوند.
    این تنظیمات را مدیر از «تنظیمات و برندینگ» تغییر می‌دهد.</div>
    <div class="alert">وضعیت توکن بات‌های پیام‌رسان — {esc(token_status)}.
    فیلم‌های بزرگ‌تر از {esc(s.get("bot_send_chunk_mb") or "45")} مگابایت به‌صورت خودکار به قطعه‌های هم‌اندازه تقسیم و هر قطعه جداگانه ارسال می‌شود.</div>
    <form method="post" action="/recordings/queue" class="card">
      <h2 style="margin-top:0">ثبت دستی ضبط برای رندر</h2>
      <div class="field-row">
        <div><label>عنوان</label><input name="title" required placeholder="ضبط ریاضی - فصل ۲"></div>
        <div><label>مسیر فایل ضبط روی سرور (Galene recordings)</label><input name="source_path" required dir="ltr" placeholder="/var/galene/recordings/math7/file.webm"></div>
        <div><label>کلاس</label><select name="class_id"><option value="">—</option>
        {class_opts}</select></div>
      </div>
      <p><button class="btn">افزودن به صف رندر با تأخیر</button></p>
    </form>
    <form method="post" action="/recordings/scan" style="margin-bottom:14px">
      <button class="btn secondary">اسکن پوشه ضبط‌های گالنه و افزودن فایل‌های جدید</button>
      <span class="muted">پوشه پیش‌فرض: galene/recordings (با GALENE_RECORDINGS_DIR قابل تغییر است)</span>
    </form>
    <div class="card"><table><tr><th>عنوان</th><th>کلاس</th><th>وضعیت</th><th>خروجی</th><th>ارسال به گروه</th><th></th></tr>
    {body or '<tr><td colspan="6" class="muted">هنوز ضبطی در صف نیست.</td></tr>'}</table></div>
    <div class="card">
      <h2 style="margin-top:0">تخصیص گروه‌های بات به کلاس‌ها</h2>
      <p class="muted">گروه‌هایی که ربات مدرسه در آن‌ها عضو است، هنگام همگام‌سازی با سایت در فهرست زیر می‌آیند.
      برای هر کلاس از هر پیام‌رسان حداکثر یک گروه انتخاب کنید؛ فیلم ضبط‌شده همان کلاس به گروه‌های انتخاب‌شده ارسال می‌شود.
      اگر فهرستی خالی است، در تنظیمات پلاگین سایت «اجازهٔ همگام‌سازی توکن ربات‌ها و گروه‌ها» را فعال و همگام‌سازی را اجرا کنید.</p>
      {assign_blocks or '<p class="muted">کلاسی برای نمایش نیست.</p>'}
    </div>
    <div class="card"><h2 style="margin-top:0">گروه‌های موجود در بات‌ها (همگام‌شده از سایت)</h2>
    <table><tr><th>پیام‌رسان</th><th>عنوان گروه</th><th>شناسه گروه</th></tr>
    {inventory_rows or '<tr><td colspan="3" class="muted">هنوز گروهی همگام نشده است؛ پس از همگام‌سازی با سایت اینجا نمایش داده می‌شود.</td></tr>'}</table></div>
    <div class="card muted">ارسال گزارش حضور و مشاهده مدت حضور دانش‌آموزان در صفحه «گزارشات» انجام می‌شود.</div>
    <div class="card"><h2 style="margin-top:0">آخرین ارسال‌های بات</h2>
    <table><tr><th>زمان</th><th>نوع</th><th>پیام‌رسان</th><th>وضعیت</th><th>جزئیات</th></tr>
    {lrows or '<tr><td colspan="5" class="muted">هنوز ارسالی انجام نشده است.</td></tr>'}</table></div>"""
    return layout(db, user, "ضبط و رندر", content)
def profile_page(db, user, query):
    content = f"""
    <h1>حساب من</h1>{flash(query)}
    <div class="card"><p><b>{esc(user["full_name"] or user["username"])}</b> · {esc(user["username"])}
    · {esc(ROLE_LABELS.get(user["role"], user["role"]))}</p>
    <form method="post" action="/profile/password">
      <label>رمز فعلی</label><input type="password" name="current" required>
      <label>رمز جدید</label><input type="password" name="new_password" required>
      <p><button class="btn">تغییر رمز عبور</button></p>
    </form></div>"""
    return layout(db, user, "حساب من", content)


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "SchoolPortal/1.0"

    def log_message(self, fmt, *args):  # quieter logs
        sys.stderr.write("[portal] %s - %s\n" % (self.address_string(), fmt % args))

    # -- plumbing ---------------------------------------------------------
    @property
    def db(self) -> DB:
        return DB_INSTANCE

    def send_html(self, text, status=200):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.end_headers()

    def stream_file(self, full_path, content_type=None, filename=None,
                    cache_seconds=None):
        """Stream a file in chunks (never whole-file in RAM), with Range
        support so PDF/video seeking works and large downloads do not
        block the portal process."""
        size = os.path.getsize(full_path)
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
        if m and (m.group(1) or m.group(2)):
            try:
                if m.group(1) and m.group(2):
                    start, end = int(m.group(1)), int(m.group(2))
                elif m.group(1):
                    start, end = int(m.group(1)), size - 1
                else:  # suffix range: last N bytes
                    start, end = max(0, size - int(m.group(2))), size - 1
                if start > end or start >= size:
                    raise ValueError("range out of bounds")
                end = min(end, size - 1)
                status = 206
            except (ValueError, OverflowError):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = max(0, end - start + 1) if size else 0
        self.send_response(status)
        self.send_header("Content-Type",
                         content_type or mimetypes.guess_type(full_path)[0]
                         or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if cache_seconds is not None:
            self.send_header("Cache-Control", "public, max-age=%d" % int(cache_seconds))
        if filename:
            safe_name = urllib.parse.quote(str(filename))
            self.send_header("Content-Disposition",
                             f'inline; filename*=UTF-8\'\'{safe_name}')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if length == 0:
            return
        with open(full_path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def current_user(self):
        cookie = self.headers.get("Cookie", "")
        token = ""
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("session="):
                token = part[len("session="):]
        return self.db.user_for_session(token) if token else None

    def require(self, path):
        user = self.current_user()
        if user is None:
            self.redirect(f"/login?next={urllib.parse.quote(path)}")
            return None
        return user

    def read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _bridge_server(self, db):
        """Site plugin -> portal bridge (transport.php protocol): POST
        {action, nonce, at, data} with the X-Baci HMAC header; the reply
        is {body, mac} signed over nonce+body. Replay-protected through
        bridge_nonces. Unknown actions get a signed harmless refusal."""
        settings = db.get_settings()
        key = (settings.get("sync_bridge_key") or "").strip()
        if len(key) != 64:
            return self.send_json({"ok": False}, 403)
        raw = self.read_body()
        if not raw or len(raw) > 2097152:
            return self.send_json({"ok": False}, 400)
        if not hmac.compare_digest(bridge_mac(key, raw), self.headers.get("X-Baci", "")):
            return self.send_json({"ok": False}, 403)
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.send_json({"ok": False}, 400)
        nonce = str(req.get("nonce") or "")
        at = req.get("at")
        now = int(time.time())
        if not isinstance(at, int) or abs(now - at) > 120 \
                or not re.fullmatch(r"[a-f0-9]{48}", nonce):
            return self.send_json({"ok": False}, 403)
        db.execute("DELETE FROM bridge_nonces WHERE expires<?", (now,))
        cur = db.execute("INSERT OR IGNORE INTO bridge_nonces(nonce,expires) VALUES(?,?)",
                         (nonce, now + 300))
        if not cur.rowcount:
            return self.send_json({"ok": False}, 409)
        if req.get("action") == "ping":
            result = {"ok": True, "portal": "school-portal"}
        else:
            result = {"ok": False, "error": "unknown action"}
        body = json.dumps(result, ensure_ascii=False)
        return self.send_json({"body": body,
                               "mac": bridge_mac(key, (nonce + body).encode("utf-8"))})

    def form_fields(self):
        body = self.read_body()
        parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
        return {k: v[0] for k, v in parsed.items()}

    def forbidden(self):
        self.send_html(layout(self.db, self.current_user(), "دسترسی ندارید",
                              '<div class="card"><h1>دسترسی ندارید</h1><p>این بخش برای نقش شما مجاز نیست.</p></div>'), 403)

    # -- GET --------------------------------------------------------------
    def _dispatch_lock(self):
        # File-backed DBs use per-thread connections (WAL), so requests
        # run in parallel. Only the shared :memory: connection (tests /
        # embedded use) needs the global lock.
        try:
            if self.db.path == ":memory:":
                return LOCK
        except Exception:
            pass
        return nullcontext()

    def do_GET(self):
        with self._dispatch_lock():
            try:
                self.route_get()
            except BrokenPipeError:
                pass
            except Exception:
                traceback.print_exc()
                try:
                    self.send_html("<h1>خطای سرور</h1><p>لطفاً چند لحظه دیگر تلاش کنید.</p>", 500)
                except Exception:
                    pass

    def do_POST(self):
        with self._dispatch_lock():
            try:
                self.route_post()
            except BrokenPipeError:
                pass
            except Exception:
                traceback.print_exc()
                try:
                    self.send_html("<h1>خطای سرور</h1>", 500)
                except Exception:
                    pass

    def route_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        db = self.db

        if path == "/healthz":
            return self.send_json({"ok": True})

        if path.startswith("/static/"):
            name = os.path.basename(path)
            full = os.path.join(STATIC_DIR, name)
            if path.startswith("/static/fonts/"):
                full = os.path.join(STATIC_DIR, "fonts", name)
            if os.path.isfile(full):
                _cs = 0 if name.endswith((".js", ".css")) else 3600
                return self.stream_file(full, cache_seconds=_cs)
            return self.send_html("یافت نشد", 404)

        if path == "/samples/students.csv":
            sample = os.path.join(BASE_DIR, "samples", "students.csv")
            if os.path.isfile(sample):
                data = open(sample, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="students.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self.send_html("یافت نشد", 404)

        m = re.match(r"^/files/books/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            book = db.conn.execute("SELECT * FROM books WHERE id=?", (int(m.group(1)),)).fetchone()
            if not book or not book_visible_to(book, user, db):
                return self.send_html("یافت نشد", 404)
            full = os.path.join(UPLOADS_DIR, os.path.basename(book["stored_name"]))
            if not os.path.isfile(full):
                return self.send_html("فایل روی سرور نیست", 404)
            return self.stream_file(full, filename=book["original_name"])

        m = re.match(r"^/recording-output/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if not rec or not rec["output_path"] or not os.path.isfile(rec["output_path"]):
                return self.send_html("فایل خروجی یافت نشد", 404)
            return self.stream_file(rec["output_path"],
                                    filename=os.path.basename(rec["output_path"]))

        if path == "/":
            if self.current_user():
                return self.redirect("/dashboard")
            return self.send_html(landing_page(db))

        if path == "/login":
            if self.current_user():
                nxt = query.get("next", ["/dashboard"])[0]
                return self.redirect(nxt if nxt.startswith("/") else "/dashboard")
            return self.send_html(login_page(db, query))

        if path == "/logout":
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("session="):
                    db.delete_session(part[len("session="):])
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            self.end_headers()
            return

        if path == "/dashboard":
            user = self.require(path)
            if not user:
                return
            return self.send_html(dashboard_page(db, user))

        if path == "/profile":
            user = self.require(path)
            if not user:
                return
            return self.send_html(profile_page(db, user, query))

        if path in ("/admin/settings", "/admin/users", "/admin/import"):
            user = self.require(path)
            if not user:
                return
            if user["role"] != "admin":
                return self.forbidden()
            if path == "/admin/settings":
                return self.send_html(settings_page(db, user, query))
            if path == "/admin/users":
                return self.send_html(users_page(db, user, query))
            return self.send_html(import_page(db, user, query))

        if path == "/classes":
            user = self.require(path)
            if not user:
                return
            return self.send_html(classes_page(db, user, query))

        m = re.match(r"^/classes/(\d+)/attendance\.csv$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.forbidden()
            rows = db.conn.execute(
                "SELECT u.full_name,u.username,u.student_code,a.first_seen,a.last_seen,a.manual_status "
                "FROM users u LEFT JOIN class_members m ON m.user_id=u.id "
                "LEFT JOIN attendance a ON a.user_id=u.id AND a.class_id=? AND a.date=? "
                "WHERE m.class_id=? ORDER BY u.full_name", (cls["id"], today_str(), cls["id"])).fetchall()
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["نام", "نام کاربری", "کد دانش‌آموزی", "اولین حضور", "آخرین حضور", "وضعیت دستی"])
            for r in rows:
                w.writerow([r["full_name"] or r["username"], r["username"], r["student_code"],
                            r["first_seen"] or "", r["last_seen"] or "", r["manual_status"] or ""])
            data = b"\xef\xbb\xbf" + out.getvalue().encode("utf-8")  # BOM for Excel
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="attendance-{cls["id"]}.csv"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        m = re.match(r"^/classes/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.forbidden()
            if user["role"] == "student":
                return self.redirect(f"/classroom/{cls['id']}")
            return self.send_html(class_detail_page(db, user, cls, query))

        m = re.match(r"^/classroom/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.forbidden()
            return self.send_html(classroom_page(db, user, cls))

        m = re.match(r"^/galene-auth/([^/]+)$", path)
        if m:
            slug = urllib.parse.unquote(m.group(1))
            user = self.require(path)
            if not user:
                return
            cls = db.conn.execute(
                "SELECT * FROM classes WHERE slug=? OR galene_group=?", (slug, slug)).fetchone()
            if not cls or not can_enter_class(user, cls):
                return self.forbidden()
            # The classroom lives inside the portal: bounce straight to
            # the integrated class page, which mints its own media token.
            return self.redirect(f"/classroom/{cls['id']}")

        if path == "/books":
            user = self.require(path)
            if not user:
                return
            return self.send_html(books_page(db, user, query))

        if path == "/reports":
            user = self.require(path)
            if not user:
                return
            if user["role"] == "student":
                return self.redirect("/dashboard")
            return self.send_html(reports_page(db, user, query))

        if path == "/recordings":
            user = self.require(path)
            if not user:
                return
            if user["role"] == "student":
                return self.forbidden()
            return self.send_html(recordings_page(db, user, query))

        if path in ("/api/sync/classes", "/api/sync/students", "/api/sync/teachers",
                    "/api/sync/management", "/api/sync/bot-settings"):
            # Token-guarded pull API aligned with the school-site (Baci)
            # schema: field names mirror its `classes`/`students` tables
            # so the site plugin can consume them directly. The token is
            # set in تنظیمات and sent as the X-Sync-Token header.
            settings = db.get_settings()
            want = (settings.get("sync_api_token") or "").strip()
            got = self.headers.get("X-Sync-Token", "")
            if settings.get("sync_enabled") != "1" or not want or not secrets.compare_digest(got, want):
                return self.send_json({"error": "unauthorized"}, 401)
            if path == "/api/sync/teachers":
                out = [{"id": u["id"], "username": u["username"], "full_name": u["full_name"],
                        "personnel_code": u["student_code"], "national_id": u["national_id"],
                        "mobile": u["phone"],
                        "status": "active" if u["is_active"] else "inactive"}
                       for u in db.conn.execute(
                           "SELECT * FROM users WHERE role='teacher' ORDER BY id").fetchall()]
                return self.send_json({"teachers": out})
            if path == "/api/sync/management":
                out = [{"id": u["id"], "username": u["username"], "name": u["full_name"],
                        "full_name": u["full_name"], "mobile": u["phone"],
                        "status": "active" if u["is_active"] else "inactive"}
                       for u in db.conn.execute(
                           "SELECT * FROM users WHERE role='admin' ORDER BY id").fetchall()]
                return self.send_json({"management": out})
            if path == "/api/sync/bot-settings":
                return self.send_json({"settings": {
                    "bale_bot_token": settings.get("bot_bale_token", ""),
                    "telegram_bot_token": settings.get("bot_telegram_token", ""),
                    "rubika_bot_token": settings.get("bot_rubika_token", ""),
                    "telegram_api_base": settings.get("telegram_api_base", ""),
                    "bot_attendance_template": settings.get("bot_attendance_template", ""),
                }})
            if path == "/api/sync/classes":
                out = []
                for c in db.conn.execute("SELECT * FROM classes ORDER BY id").fetchall():
                    t = db.get_user(c["teacher_id"]) if c["teacher_id"] else None
                    out.append({
                        "id": c["id"], "name": c["title"], "title": c["title"],
                        "slug": c["slug"], "grade": c["grade"],
                        "academic_year": settings.get("term_name", ""),
                        "teacher_name": (t["full_name"] if t else ""),
                        "subject": c["subject"],
                        "galene_group": c["galene_group"] or c["slug"],
                        "site_id": c["site_id"],
                    })
                return self.send_json({"classes": out})
            cid = query.get("class_id", [""])[0]
            cls = get_class(db, int(cid)) if str(cid).isdigit() else None
            if not cls:
                return self.send_json({"error": "class not found"}, 404)
            out = []
            for u in class_members(db, cls["id"]):
                full = u["full_name"] or ""
                parts = full.split()
                out.append({
                    "id": u["id"], "username": u["username"],
                    "student_code": u["student_code"],
                    "national_id": u["national_id"], "site_id": u["site_id"],
                    "first_name": parts[0] if parts else "",
                    "last_name": " ".join(parts[1:]),
                    "full_name": full, "phone": u["phone"],
                    "class_name": cls["title"], "class_id": cls["id"],
                    "role": u["role"],
                    "status": "active" if u["is_active"] else "inactive",
                })
            return self.send_json({"students": out, "class_id": cls["id"]})

        m = re.match(r"^/api/classes/(\d+)/presence$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            members = class_members(db, cls["id"])
            everyone = list(members)
            if cls["teacher_id"]:
                t = db.get_user(cls["teacher_id"])
                if t and t["id"] not in {m["id"] for m in everyone}:
                    everyone.append(t)
            att = {r["user_id"]: r for r in db.conn.execute(
                "SELECT * FROM attendance WHERE class_id=? AND date=?", (cls["id"], today_str())).fetchall()}
            cutoff = (datetime.now().astimezone().timestamp() - 90)
            out_members = []
            for member in everyone:
                a = att.get(member["id"])
                online = False
                if a and a["last_seen"]:
                    try:
                        online = datetime.fromisoformat(a["last_seen"]).timestamp() >= cutoff
                    except Exception:
                        online = False
                out_members.append({
                    "username": member["username"], "full_name": member["full_name"] or member["username"],
                    "role": member["role"], "role_label": ROLE_LABELS.get(member["role"], member["role"]),
                    "online": online,
                    "presence_seconds": (a["presence_seconds"] if a else 0),
                    "first_seen": ((a["first_seen"] or "") if a else ""),
                    "status": (a["manual_status"] if a and a["manual_status"] else ("آنلاین" if online else "")),
                })
            firsts = [r["first_seen"] for r in att.values() if r["first_seen"]]
            lasts = [r["last_seen"] for r in att.values() if r["last_seen"]]
            session_seconds = 0
            if firsts and lasts:
                try:
                    session_seconds = max(0, int((datetime.fromisoformat(max(lasts))
                                                  - datetime.fromisoformat(min(firsts))).total_seconds()))
                except Exception:
                    session_seconds = 0
            cls = refresh_class_live(db, cls)
            return self.send_json({"members": out_members,
                                   "total": len(out_members),
                                   "online": sum(1 for m in out_members if m["online"]),
                                   "session_seconds": session_seconds,
                                   "class_active": class_is_live(cls),
                                   "can_manage": can_manage_class(user, cls),
                                   "live_ends_at": cls["live_ends_at"] or ""})

        m = re.match(r"^/api/classes/(\d+)/galene-status$", path)
        if m:
            # Galene's .status handler sends no CORS header, so the
            # browser cannot read it cross-origin from the portal
            # domain. Fetch it server-side and hand the endpoint back
            # same-origin; the media connection itself stays Galene.
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_enter_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            settings = db.get_settings()
            base = (settings.get("galene_base_url") or "").rstrip("/")
            slug = cls["galene_group"] or cls["slug"]
            url = f"{base}/group/{urllib.parse.quote(slug)}/.status"
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 (own server)
                    raw = resp.read().decode("utf-8", "replace")
                data = json.loads(raw)
                # Behind Caddy, Galene may report its loopback address
                # (127.0.0.1:8443) as the endpoint host because Caddy
                # rewrites the Host header upstream. Rewrite
                # scheme+host from the configured public base URL,
                # keeping Galene's own path (/ws).
                base_parts = urllib.parse.urlparse(base)
                if base_parts.netloc:
                    ws_scheme = "wss" if base_parts.scheme == "https" else "ws"
                    for field, scheme in (("endpoint", ws_scheme),
                                          ("location", base_parts.scheme)):
                        value = data.get(field)
                        if value:
                            parts = urllib.parse.urlparse(value)
                            data[field] = urllib.parse.urlunparse(
                                (scheme, base_parts.netloc, parts.path, "",
                                 parts.query, ""))
                return self.send_json(data)
            except urllib.error.HTTPError as exc:
                return self.send_json({"error": "group status", "status": exc.code},
                                      exc.code if exc.code == 404 else 502)
            except Exception:
                return self.send_json({"error": "media unreachable"}, 502)

        m = re.match(r"^/api/classes/(\d+)/whiteboard$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            ensure_whiteboard(db, cls["id"])
            wb = db.conn.execute("SELECT * FROM whiteboards WHERE class_id=?", (cls["id"],)).fetchone()
            bg_version, stroke_gen, max_seq = whiteboard_state(db, cls["id"])

            # Delta protocol (classroom.js): no params = full snapshot;
            # with since_seq/bg_version/stroke_gen the server returns only
            # new strokes, or {"changed": false} when nothing changed.
            since_raw = query.get("since_seq", [None])[0]
            if since_raw is not None:
                try:
                    since_seq = int(since_raw)
                    client_bg = int(query.get("bg_version", [-1])[0])
                    client_gen = int(query.get("stroke_gen", [-1])[0])
                except (TypeError, ValueError):
                    since_seq, client_bg, client_gen = None, -1, -1
                if since_seq is not None and client_bg == bg_version and client_gen == stroke_gen:
                    if since_seq >= max_seq:
                        return self.send_json({
                            "changed": False, "last_seq": max_seq,
                            "bg_version": bg_version, "stroke_gen": stroke_gen,
                        })
                    new_strokes = stroke_rows(db, cls["id"], since_seq=since_seq)
                    return self.send_json({
                        "changed": True, "full": False, "strokes": new_strokes,
                        "last_seq": max_seq, "bg_version": bg_version,
                        "stroke_gen": stroke_gen,
                    })

            book = db.conn.execute("SELECT * FROM books WHERE id=?", (wb["background_book_id"],)).fetchone() if wb["background_book_id"] else None
            strokes = stroke_rows(db, cls["id"])
            return self.send_json({
                "changed": True, "full": True, "strokes": strokes,
                "last_seq": max_seq, "bg_version": bg_version,
                "stroke_gen": stroke_gen,
                "background_book_id": wb["background_book_id"],
                "background_html": book_background_html(db, book),
                "version": f"{bg_version}:{stroke_gen}:{max_seq}",
            })

        return self.send_html(layout(db, self.current_user(), "یافت نشد",
                                     '<div class="card"><h1>صفحه پیدا نشد</h1></div>'), 404)

    # -- POST -------------------------------------------------------------
    def route_post(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        db = self.db

        if path == "/login":
            form = self.form_fields()
            user = db.get_user_by_username(form.get("username", ""))
            nxt = form.get("next") or "/dashboard"
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/dashboard"
            password = form.get("password", "")
            ok = bool(user and user["is_active"]
                      and verify_password(password, user["password_hash"]))
            if not ok and user and user["is_active"] and user["role"] == "student" \
                    and user["serial_proofs"]:
                sid = (user["site_id"] or "").split(":")[-1]
                if sid.isdigit() and verify_serial_proof(
                        db.get_settings().get("sync_bridge_key", ""), int(sid),
                        password, user["serial_proofs"]):
                    ok = True
            if ok:
                token = db.create_session(user["id"])
                self.send_response(302)
                self.send_header("Location", nxt)
                self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={12*3600}")
                self.end_headers()
                return
            return self.redirect("/login?err=" + urllib.parse.quote("نام کاربری یا رمز عبور اشتباه است")
                                 + f"&next={urllib.parse.quote(nxt)}")

        if path == "/api/classroom-bridge":
            return self._bridge_server(db)

        user = self.require(path)
        if not user:
            return

        if path == "/profile/password":
            form = self.form_fields()
            fresh = db.get_user(user["id"])
            if not verify_password(form.get("current", ""), fresh["password_hash"]):
                return self.redirect("/profile?err=" + urllib.parse.quote("رمز فعلی اشتباه است"))
            from portal.db import hash_password
            db.execute("UPDATE users SET password_hash=? WHERE id=?",
                       (hash_password(form.get("new_password", "")), user["id"]))
            return self.redirect("/profile?msg=" + urllib.parse.quote("رمز عبور تغییر کرد"))

        if path == "/admin/sync/run":
            if user["role"] != "admin":
                return self.forbidden()
            self.read_body()
            try:
                summary = run_site_sync(db)
                msg = (f"همگام‌سازی انجام شد: {summary['classes']} کلاس، "
                       f"{summary['students']} دانش‌آموز، {summary['teachers']} دبیر، "
                       f"{summary['management']} مدیر، {summary['bot_tokens']} توکن بات، {summary['bot_groups']} گروه بات")
                if summary.get("errors"):
                    msg += "؛ خطاها: " + " | ".join(summary["errors"])
                return self.redirect("/admin/settings?msg=" + urllib.parse.quote(msg))
            except Exception as exc:  # noqa: BLE001
                return self.redirect("/admin/settings?err=" + urllib.parse.quote(
                    f"همگام‌سازی ناموفق: {exc}"))

        if path == "/admin/settings":
            if user["role"] != "admin":
                return self.forbidden()
            form = self.form_fields()
            # colour fields come back as #rrggbb; keep them sane
            db.set_settings(form)
            try:
                sync_school_branding(db, BASE_DIR)
                for row in db.conn.execute("SELECT * FROM classes").fetchall():
                    sync_class_to_galene(db, row)
            except Exception:
                traceback.print_exc()
            return self.redirect("/admin/settings?msg=" + urllib.parse.quote("تنظیمات ذخیره شد"))

        if path == "/admin/users/create":
            if user["role"] != "admin":
                return self.forbidden()
            form = self.form_fields()
            try:
                db.create_user(form.get("username", ""), form.get("password", ""),
                               form.get("role", "student"), form.get("full_name", ""),
                               form.get("student_code", ""), form.get("phone", ""),
                               form.get("class_label", ""))
                return self.redirect("/admin/users?msg=" + urllib.parse.quote("کاربر افزوده شد"))
            except Exception as exc:
                return self.redirect("/admin/users?err=" + urllib.parse.quote(f"خطا: {exc}"))

        m = re.match(r"^/admin/users/(\d+)/toggle$", path)
        if m:
            if user["role"] != "admin":
                return self.forbidden()
            db.execute("UPDATE users SET is_active=1-is_active WHERE id=?", (int(m.group(1)),))
            return self.redirect("/admin/users")

        if path == "/admin/import":
            if user["role"] != "admin":
                return self.forbidden()
            body = self.read_body()
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
            f = files.get("students_file")
            if not f or not f["data"]:
                return self.redirect("/admin/import?err=" + urllib.parse.quote("فایلی انتخاب نشده است"))
            try:
                rows = parse_spreadsheet(f["data"], f["filename"])
                records, _mapping = rows_to_dicts(rows)
                if not records:
                    return self.redirect("/admin/import?err=" + urllib.parse.quote("فایل ردیفی ندارد یا ستون‌ها شناخته نشدند"))
                stats = import_student_records(db, records, fields.get("default_class", ""))
                return self.redirect("/admin/import?msg=" + urllib.parse.quote(
                    f"ایمپورت انجام شد: ایجاد {stats['created']}، به‌روزرسانی {stats['updated']}، "
                    f"کلاس جدید {stats['classes_created']}، عضویت {stats['enrolled']}"))
            except Exception as exc:
                return self.redirect("/admin/import?err=" + urllib.parse.quote(f"خطا در خواندن فایل: {exc}"))

        if path == "/classes":
            if user["role"] not in ("admin", "teacher"):
                return self.forbidden()
            form = self.form_fields()
            title = form.get("title", "").strip()
            if not title:
                return self.redirect("/classes?err=" + urllib.parse.quote("عنوان کلاس الزامی است"))
            teacher_id = int(form.get("teacher_id") or user["id"])
            if user["role"] == "teacher":
                teacher_id = user["id"]
            galene_group = slugify_ascii(form.get("galene_group", ""), "")
            slug = unique_slug(db, galene_group or f"{title} {form.get('subject','')} {form.get('grade','')}")
            if not galene_group:
                galene_group = slug
            cur = db.execute(
                "INSERT INTO classes(title,slug,subject,grade,teacher_id,schedule_text,description,galene_group,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (title, slug, form.get("subject", ""), form.get("grade", ""), teacher_id,
                 form.get("schedule_text", ""), form.get("description", ""), galene_group, now_iso()))
            class_id = cur.lastrowid
            ensure_whiteboard(db, class_id)
            cls = get_class(db, class_id)
            sync_class_to_galene(db, cls)
            return self.redirect(f"/classes/{class_id}?msg=" + urllib.parse.quote("کلاس و اتاق گالنه ساخته شد"))

        m = re.match(r"^/classes/(\d+)/sync$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.forbidden()
            result = sync_class_to_galene(db, cls)
            key = "msg" if result["ok"] else "err"
            return self.redirect(f"/classes/{cls['id']}?{key}=" + urllib.parse.quote(result["message"]))

        m = re.match(r"^/classes/(\d+)/members/(add|remove)$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.forbidden()
            form = self.form_fields()
            uid = int(form.get("user_id") or 0)
            if m.group(2) == "add" and uid:
                db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)", (cls["id"], uid))
            elif m.group(2) == "remove":
                db.execute("DELETE FROM class_members WHERE class_id=? AND user_id=?", (cls["id"], uid))
            return self.redirect(f"/classes/{cls['id']}")

        m = re.match(r"^/classes/(\d+)/attendance/manual$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.forbidden()
            form = self.form_fields()
            status = form.get("status", "")
            if status in ("حاضر", "غایب", "دیر آمده", "مرخصی"):
                db.execute(
                    "INSERT INTO attendance(class_id,user_id,date,manual_status) VALUES(?,?,?,?) "
                    "ON CONFLICT(class_id,user_id,date) DO UPDATE SET manual_status=excluded.manual_status",
                    (cls["id"], int(form.get("user_id") or 0), today_str(), status))
            return self.redirect(f"/classes/{cls['id']}")

        if path == "/books/upload":
            if user["role"] not in ("admin", "teacher"):
                return self.forbidden()
            body = self.read_body()
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
            f = files.get("book_file")
            if not f or not f["data"]:
                return self.redirect("/books?err=" + urllib.parse.quote("فایلی انتخاب نشده است"))
            kind = kind_for_filename(f["filename"])
            if kind is None:
                return self.redirect("/books?err=" + urllib.parse.quote("نوع فایل مجاز نیست (PDF/عکس/فیلم)"))
            max_bytes = int(db.get_settings().get("max_upload_mb") or 200) * 1024 * 1024
            if len(f["data"]) > max_bytes:
                return self.redirect("/books?err=" + urllib.parse.quote("حجم فایل بیشتر از حد مجاز تنظیمات است"))
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            ext = os.path.splitext(f["filename"].lower())[1]
            stored = f"{secrets.token_hex(12)}{ext}"
            with open(os.path.join(UPLOADS_DIR, stored), "wb") as fh:
                fh.write(f["data"])
            class_id = fields.get("class_id") or None
            db.execute(
                "INSERT INTO books(title,subject,grade,author,description,kind,original_name,stored_name,size,class_id,uploaded_by,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (fields.get("title") or f["filename"], fields.get("subject", ""), fields.get("grade", ""),
                 fields.get("author", ""), fields.get("description", ""), kind, f["filename"],
                 stored, len(f["data"]), int(class_id) if class_id else None, user["id"], now_iso()))
            return self.redirect("/books?msg=" + urllib.parse.quote("کتاب به بانک کتاب افزوده شد"))

        if path == "/recordings/queue":
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            class_id = form.get("class_id") or None
            queue_recording(db, title=form.get("title", "ضبط کلاس"),
                            source_path=form.get("source_path", ""),
                            class_id=int(class_id) if class_id else None, created_by=user["id"])
            return self.redirect("/recordings?msg=" + urllib.parse.quote("ضبط به صف رندر با تأخیر افزوده شد"))

        if path == "/recordings/scan":
            if user["role"] != "admin":
                return self.forbidden()
            root = os.environ.get("GALENE_RECORDINGS_DIR", os.path.join(BASE_DIR, "galene", "recordings"))
            added = 0
            if os.path.isdir(root):
                existing = {r["source_path"] for r in db.conn.execute("SELECT source_path FROM recordings").fetchall()}
                for dirpath, _dirs, filenames in os.walk(root):
                    parent = os.path.basename(dirpath)
                    cls = db.conn.execute(
                        "SELECT * FROM classes WHERE slug=? OR galene_group=?", (parent, parent)).fetchone()
                    for fn in sorted(filenames):
                        full = os.path.join(dirpath, fn)
                        if os.path.splitext(fn.lower())[1] in RECORDING_EXTS and full not in existing:
                            queue_recording(db, title=fn, source_path=full,
                                            class_id=cls["id"] if cls else None, created_by=user["id"])
                            added += 1
            return self.redirect("/recordings?msg=" + urllib.parse.quote(f"{added} فایل ضبط جدید به صف رندر (با تأخیر) افزوده شد"))

        m = re.match(r"^/recordings/(\d+)/cancel$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            db.execute("UPDATE recordings SET status='cancelled' WHERE id=? AND status='scheduled'", (int(m.group(1)),))
            return self.redirect("/recordings")

        m = re.match(r"^/recordings/(\d+)/delete$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if rec and rec["status"] != "rendering":
                cls = get_class(db, rec["class_id"]) if rec["class_id"] else None
                if user["role"] == "admin" or rec["created_by"] == user["id"] or (cls and can_manage_class(user, cls)):
                    out_path = rec["output_path"] or ""
                    db.execute("DELETE FROM recordings WHERE id=?", (rec["id"],))
                    if out_path and os.path.isfile(out_path):
                        try:
                            os.remove(out_path)
                        except OSError:
                            pass
                    return self.redirect("/recordings?msg=" + urllib.parse.quote("فیلم رندرشده حذف شد"))
            return self.redirect("/recordings?err=" + urllib.parse.quote("حذف ممکن نیست (در حال رندر یا بدون دسترسی)"))

        m = re.match(r"^/recordings/(\d+)/send$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if not rec or rec["status"] != "done" or not rec["output_path"] or not os.path.isfile(rec["output_path"]):
                return self.redirect("/recordings?err=" + urllib.parse.quote("ابتدا رندر فیلم باید کامل شده باشد"))
            cls = get_class(db, rec["class_id"]) if rec["class_id"] else None
            if not (user["role"] == "admin" or rec["created_by"] == user["id"] or (cls and can_manage_class(user, cls))):
                return self.forbidden()
            gs = db.conn.execute("SELECT * FROM class_bot_groups WHERE class_id=? ORDER BY id",
                                 (rec["class_id"],)).fetchall() if rec["class_id"] else []
            gid = form.get("group_id", "all")
            targets = [g for g in gs if gid == "all" or str(g["id"]) == gid]
            if not targets:
                return self.redirect("/recordings?err=" + urllib.parse.quote("برای این کلاس گروهی ثبت نشده است"))
            settings = db.get_settings()
            for g in targets:
                threading.Thread(target=_send_recording_job,
                                 args=(settings, dict(rec), cls["title"] if cls else "",
                                       dict(g), db.path), daemon=True).start()
            return self.redirect("/recordings?msg=" + urllib.parse.quote(
                f"ارسال فیلم به {len(targets)} گروه(ها) در پس‌زمینه آغاز شد؛ نتیجه در جدول «آخرین ارسال‌های بات» ثبت می‌شود"))

        if path == "/recordings/groups/add":
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            class_id = int(form.get("class_id") or 0) or None
            platform = form.get("platform", "bale")
            chat_id = (form.get("chat_id") or "").strip()
            cls = get_class(db, class_id) if class_id else None
            if not cls or platform not in PLATFORM_LABELS or not chat_id:
                return self.redirect("/recordings?err=" + urllib.parse.quote("کلاس، پیام‌رسان و شناسه گروه الزامی است"))
            if not can_manage_class(user, cls):
                return self.forbidden()
            db.execute("INSERT OR IGNORE INTO class_bot_groups(class_id,platform,chat_id,title,created_at) "
                       "VALUES(?,?,?,?,?)",
                       (cls["id"], platform, chat_id, form.get("title", ""), now_iso()))
            return self.redirect("/recordings?msg=" + urllib.parse.quote("گروه کلاس ثبت شد"))

        if path == "/recordings/groups/assign":
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            cls = get_class(db, int(form.get("class_id") or 0))
            if not cls or not can_manage_class(user, cls):
                return self.forbidden()
            db.execute("DELETE FROM class_bot_groups WHERE class_id=?", (cls["id"],))
            for platform in ("bale", "telegram", "rubika"):
                chat_id = (form.get(platform + "_chat_id") or "").strip()
                if not chat_id:
                    continue
                inv = db.conn.execute(
                    "SELECT title FROM bot_groups WHERE platform=? AND chat_id=?",
                    (platform, chat_id)).fetchone()
                if not inv:
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO class_bot_groups(class_id,platform,chat_id,title,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (cls["id"], platform, chat_id, inv["title"] or "", now_iso()))
            return self.redirect("/recordings?msg=" + urllib.parse.quote("تخصیص گروه‌های کلاس ذخیره شد"))

        m = re.match(r"^/recordings/groups/(\d+)/delete$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            g = db.conn.execute(
                "SELECT g.*, c.teacher_id FROM class_bot_groups g "
                "LEFT JOIN classes c ON c.id=g.class_id WHERE g.id=?",
                (int(m.group(1)),)).fetchone()
            if g and (user["role"] == "admin" or g["teacher_id"] == user["id"]):
                db.execute("DELETE FROM class_bot_groups WHERE id=?", (g["id"],))
            return self.redirect("/recordings?msg=" + urllib.parse.quote("گروه حذف شد"))

        if path in ("/recordings/attendance-send", "/reports/attendance-send"):
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            cls = get_class(db, int(form.get("class_id") or 0))
            if not cls or not can_manage_class(user, cls):
                return self.forbidden()
            settings = db.get_settings()
            date_str = form.get("date") or None
            back = "/reports" if date_str else "/recordings"
            bridge_ok = send_attendance_report(db, cls, date_str, settings)
            if not bridge_ok:
                return self.redirect(back + "?err=" + urllib.parse.quote(
                    "ارسال از طریق بات اطلاع‌رسانی مدرسه ممکن نیست؛ ابتدا در تنظیمات، "
                    "همگام‌سازی با سایت مدرسه (آدرس سایت و کلید bridge) را فعال کنید"))
            return self.redirect(back + "?msg=" + urllib.parse.quote(
                "گزارش حضور با بات اطلاع‌رسانی مدرسه ارسال شد"))

        # ---- APIs -------------------------------------------------------
        m = re.match(r"^/api/classes/(\d+)/galene-token$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_enter_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            if user["role"] == "student":
                cls = refresh_class_live(db, cls)
                if not class_is_live(cls):
                    return self.send_json({"error": "class_not_active"}, 403)
            self.read_body()
            settings = db.get_settings()
            secret = get_or_create_secret(db)
            audience = group_url(settings, cls)
            token = make_jwt(secret, settings.get("galene_jwt_kid") or "school-portal-1",
                             user["username"], audience,
                             permissions_for_role(user["role"]),
                             issuer=settings.get("portal_public_url") or "school-portal")
            return self.send_json({
                "token": token,
                "group": cls["galene_group"] or cls["slug"],
                "base": (settings.get("galene_base_url") or "").rstrip("/"),
                "username": user["username"],
            })

        m = re.match(r"^/classes/(\d+)/(activate-class|end-class)$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_manage_class(user, cls):
                return self.forbidden()
            form = self.form_fields()
            if m.group(2) == "activate-class":
                try:
                    _per = int(form.get("period") or 0)
                except Exception:
                    _per = 0
                activate_class(db, cls, user, period=_per)
                msg = "کلاس فعال شد؛ دانش‌آموزان می‌توانند وارد شوند"
            else:
                db.execute("UPDATE classes SET live_ends_at=?, live_by=NULL, live_period=0 WHERE id=?",
                           (now_iso(), cls["id"]))
                msg = "کلاس برای همه پایان یافت"
            return self.redirect(f"/classes/{cls['id']}?msg=" + urllib.parse.quote(msg))

        m = re.match(r"^/api/classes/(\d+)/(activate|end)$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            raw = self.read_body()
            if m.group(2) == "activate":
                period = 0
                try:
                    period = int((json.loads(raw.decode("utf-8") or "{}") or {}).get("period") or 0)
                except Exception:
                    period = 0
                activate_class(db, cls, user, period=period)
            else:
                db.execute("UPDATE classes SET live_ends_at=?, live_by=NULL, live_period=0 WHERE id=?",
                           (now_iso(), cls["id"]))
            _row = get_class(db, cls["id"])
            return self.send_json({"ok": True, "live": class_is_live(_row),
                                   "period": (_row["live_period"] if _row and "live_period" in _row.keys() else 0) or 0})

        m = re.match(r"^/api/classes/(\d+)/heartbeat$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_enter_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            self.read_body()
            stamp = now_iso()
            db.execute(
                "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen,presence_seconds) "
                "VALUES(?,?,?,?,?,0) "
                "ON CONFLICT(class_id,user_id,date) DO UPDATE SET "
                "last_seen=excluded.last_seen, "
                "first_seen=CASE WHEN attendance.first_seen='' THEN excluded.first_seen ELSE attendance.first_seen END, "
                "presence_seconds=attendance.presence_seconds + CASE "
                "WHEN attendance.last_seen='' THEN 0 "
                "ELSE MIN(MAX((julianday(excluded.last_seen)-julianday(attendance.last_seen))*86400.0,0),120) END",
                (cls["id"], user["id"], today_str(), stamp, stamp))
            cls = refresh_class_live(db, cls)
            return self.send_json({"ok": True, "now": stamp,
                                   "class_active": class_is_live(cls),
                                   "can_manage": can_manage_class(user, cls)})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/stroke$", path)
        if m:
            settings = db.get_settings()
            cls = get_class(db, int(m.group(1)))
            can_draw = can_manage_class(user, cls) or (settings.get("allow_student_draw") == "1")
            if not can_enter_class(user, cls) or not can_draw:
                return self.send_json({"error": "forbidden"}, 403)
            try:
                stroke = json.loads(self.read_body().decode("utf-8") or "{}")
            except Exception:
                return self.send_json({"error": "bad json"}, 400)
            points = stroke.get("points") or []
            if not isinstance(points, list) or len(points) < 2:
                return self.send_json({"error": "points"}, 400)
            clean_points = []
            for p in points[:500]:
                try:
                    clean_points.append([max(0, min(1000, int(p[0]))), max(0, min(1000, int(p[1])))])
                except Exception:
                    continue
            _maxw = 48 if stroke.get("erase") else 12
            _uid = str(stroke.get("id") or "")[:80]
            clean = {"color": str(stroke.get("color", "#dc2626"))[:16],
                     "width": max(1, min(_maxw, int(stroke.get("width", 3)))),
                     "erase": 1 if stroke.get("erase") else 0,
                     "points": clean_points}
            ensure_whiteboard(db, cls["id"])
            _hidden = 0
            if _uid and db.conn.execute("SELECT 1 FROM whiteboard_tombstones WHERE uid=?", (_uid,)).fetchone():
                _hidden = 1
            cur = db.execute(
                "INSERT INTO whiteboard_strokes(class_id,color,width,erase,uid,hidden,points_json) VALUES(?,?,?,?,?,?,?)",
                (cls["id"], clean["color"], clean["width"], clean["erase"], _uid, _hidden, json.dumps(clean["points"])))
            seq = cur.lastrowid
            count = db.conn.execute(
                "SELECT COUNT(*) c FROM whiteboard_strokes WHERE class_id=?",
                (cls["id"],)).fetchone()["c"]
            if count > 2500:
                # Keep storage bounded; bumping stroke_gen forces clients
                # to take a full snapshot on their next poll.
                db.execute(
                    "DELETE FROM whiteboard_strokes WHERE class_id=? AND seq IN "
                    "(SELECT seq FROM whiteboard_strokes WHERE class_id=? ORDER BY seq LIMIT ?)",
                    (cls["id"], cls["id"], count - 2000))
                db.execute("UPDATE whiteboards SET stroke_gen=stroke_gen+1 WHERE class_id=?",
                           (cls["id"],))
            db.execute("UPDATE whiteboards SET updated_at=?, updated_by=? WHERE class_id=?",
                       (now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True, "seq": seq, "count": count})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/clear$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            self.read_body()
            ensure_whiteboard(db, cls["id"])
            db.execute("DELETE FROM whiteboard_strokes WHERE class_id=?", (cls["id"],))
            db.execute("UPDATE whiteboards SET strokes_json='[]', stroke_gen=stroke_gen+1, "
                       "updated_at=?, updated_by=? WHERE class_id=?",
                       (now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/erase$", path)
        if m:
            settings = db.get_settings()
            cls = get_class(db, int(m.group(1)))
            can_draw = can_manage_class(user, cls) or (settings.get("allow_student_draw") == "1")
            if not can_enter_class(user, cls) or not can_draw:
                return self.send_json({"error": "forbidden"}, 403)
            try:
                payload = json.loads(self.read_body().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            seqs, uids = [], []
            for x in (payload.get("seqs") or [])[:500]:
                try:
                    seqs.append(int(x))
                except Exception:
                    continue
            for x in (payload.get("uids") or [])[:500]:
                uids.append(str(x)[:80])
            erased = 0
            if seqs:
                erased += db.execute(
                    "UPDATE whiteboard_strokes SET hidden=1 WHERE class_id=? AND seq IN (%s)" % ",".join("?" * len(seqs)),
                    (cls["id"], *seqs)).rowcount
            if uids:
                erased += db.execute(
                    "UPDATE whiteboard_strokes SET hidden=1 WHERE class_id=? AND uid IN (%s)" % ",".join("?" * len(uids)),
                    (cls["id"], *uids)).rowcount
                for _u in uids:
                    if _u:
                        db.execute("INSERT OR IGNORE INTO whiteboard_tombstones(uid,class_id) VALUES(?,?)", (_u, cls["id"]))
            if erased:
                ensure_whiteboard(db, cls["id"])
                db.execute("UPDATE whiteboards SET stroke_gen=stroke_gen+1, updated_at=?, updated_by=? WHERE class_id=?",
                           (now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True, "erased": erased})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/upload$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            body = self.read_body()
            _fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
            f = files.get("file") or files.get("board_file")
            if not f or not f["data"]:
                return self.send_json({"error": "no file"}, 400)
            kind = kind_for_filename(f["filename"])
            if kind is None:
                return self.send_json({"error": "bad type"}, 400)
            max_bytes = int(db.get_settings().get("max_upload_mb") or 200) * 1024 * 1024
            if len(f["data"]) > max_bytes:
                return self.send_json({"error": "too large"}, 400)
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            ext = os.path.splitext(f["filename"].lower())[1]
            stored = f"{secrets.token_hex(12)}{ext}"
            with open(os.path.join(UPLOADS_DIR, stored), "wb") as fh:
                fh.write(f["data"])
            cur = db.execute(
                "INSERT INTO books(title,subject,grade,author,description,kind,original_name,stored_name,size,class_id,uploaded_by,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (f["filename"], cls["subject"], cls["grade"], "", "", kind, f["filename"],
                 stored, len(f["data"]), cls["id"], user["id"], now_iso()))
            book_id = cur.lastrowid
            ensure_whiteboard(db, cls["id"])
            db.execute("UPDATE whiteboards SET background_book_id=?, background_version=background_version+1, "
                       "updated_at=?, updated_by=? WHERE class_id=?",
                       (book_id, now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True, "book_id": book_id, "title": f["filename"], "kind": kind})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/background$", path)
        if m:
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            try:
                payload = json.loads(self.read_body().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            book_id = payload.get("book_id")
            ensure_whiteboard(db, cls["id"])
            if book_id:
                book = db.conn.execute("SELECT * FROM books WHERE id=?", (int(book_id),)).fetchone()
                if not book or not book_visible_to(book, user, db):
                    return self.send_json({"error": "book not found"}, 404)
                db.execute("UPDATE whiteboards SET background_book_id=?, background_version=background_version+1, "
                           "updated_at=?, updated_by=? WHERE class_id=?",
                           (book["id"], now_iso(), user["id"], cls["id"]))
            else:
                db.execute("UPDATE whiteboards SET background_book_id=NULL, background_version=background_version+1, "
                           "updated_at=?, updated_by=? WHERE class_id=?",
                           (now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True})

        return self.send_html(layout(db, user, "یافت نشد", '<div class="card"><h1>صفحه پیدا نشد</h1></div>'), 404)


def main(argv=None):
    global DB_INSTANCE, UPLOADS_DIR
    ap = argparse.ArgumentParser(description="School portal for Galene")
    ap.add_argument("--host", default=os.environ.get("PORTAL_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    ap.add_argument("--db", default=os.environ.get("PORTAL_DB", os.path.join(BASE_DIR, "data", "portal.db")))
    ap.add_argument("--uploads", default=UPLOADS_DIR)
    args = ap.parse_args(argv)

    UPLOADS_DIR = args.uploads
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    DB_INSTANCE = DB(args.db)
    # Self-heal upgraded installs: rewrite Galene groups (fresh JWT keys)
    # and the Galene skin with the current school branding.
    try:
        sync_school_branding(DB_INSTANCE, BASE_DIR)
        for row in DB_INSTANCE.conn.execute("SELECT * FROM classes").fetchall():
            sync_class_to_galene(DB_INSTANCE, row)
    except Exception:
        traceback.print_exc()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"School portal listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
