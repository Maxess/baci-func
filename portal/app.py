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
import subprocess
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
    tehran_now, fa_date_str, fa_datetime_str, _parse_iso_dt,
)
from portal.excel_import import parse_spreadsheet, rows_to_dicts  # noqa: E402
from portal.galene_sync import (  # noqa: E402
    galene_slug_for, get_or_create_secret, make_jwt, permissions_for_role,
    sync_class_to_galene, group_url, sync_school_branding, stop_class_recording,
)
from portal.tenancy import (  # noqa: E402
    TENANT_SCOPED_SETTING_KEYS, resolve_tenant, tenant_of,
    is_platform_admin, effective_settings, user_settings,
)
from portal.recording_worker import queue_recording, cleanup_recording_sources  # noqa: E402
from portal.bot_sender import (  # noqa: E402
    CHUNK_BYTES, PLATFORM_LABELS, BotSendError, send_recording, send_text,
)
from portal.site_sync import (  # noqa: E402
    SiteSyncError, bridge_call, bridge_configured, bridge_mac, run_site_sync,
)
from portal.sysinfo import collect_snapshot  # noqa: E402
from portal.learning import (  # noqa: E402
    QUIZ_SETTING, HOMEWORK_SETTING, feature_enabled,
    create_quiz, add_question, quiz_questions, submit_attempt,
    list_quizzes, get_quiz, quiz_visible_to,
    create_homework, list_homeworks, get_homework, homework_visible_to,
    submit_homework, grade_homework, list_submissions,
)
import logging.handlers  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LOCK = threading.RLock()
DB_INSTANCE: DB | None = None
UPLOADS_DIR = os.environ.get("PORTAL_UPLOADS", os.path.join(BASE_DIR, "data", "uploads"))
RECORDING_EXTS = {".webm", ".mkv", ".mp4", ".mov"}
BOOK_EXTS = {".pdf", ".mp4", ".webm", ".mov", ".mkv", ".jpg", ".jpeg", ".png",
             ".webp", ".gif", ".txt"}


LOGIN_MAX_FAILURES = 8
LOGIN_WINDOW_SEC = 600


def _client_ip(handler) -> str:
    xff = handler.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    try:
        return handler.client_address[0]
    except Exception:
        return ""


def _login_failures(db, username, ip) -> int:
    try:
        row = db.conn.execute(
            "SELECT COUNT(*) c FROM login_attempts WHERE username=? AND ip=? "
            "AND success=0 AND created_at>?",
            (username, ip, int(time.time()) - LOGIN_WINDOW_SEC)).fetchone()
        return int(row["c"]) if row else 0
    except Exception:
        return 0


def _record_login(db, username, ip, success):
    try:
        db.execute(
            "INSERT INTO login_attempts(username,ip,success,created_at) VALUES(?,?,?,?)",
            (username or "", ip or "", 1 if success else 0, int(time.time())))
        if success:
            db.execute("DELETE FROM login_attempts WHERE username=? AND ip=? AND success=0",
                       (username or "", ip or ""))
        db.execute("DELETE FROM login_attempts WHERE created_at<?",
                   (int(time.time()) - 86400,))
    except Exception:
        pass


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
    if is_platform_admin(user):
        return db.conn.execute("SELECT * FROM classes ORDER BY title").fetchall()
    if user["role"] == "admin":
        return db.conn.execute(
            "SELECT * FROM classes WHERE tenant_id=? ORDER BY title",
            (tenant_of(user),)).fetchall()
    if user["role"] == "teacher":
        return db.conn.execute(
            "SELECT DISTINCT c.* FROM classes c LEFT JOIN class_members m ON m.class_id=c.id "
            "WHERE (c.teacher_id=? OR m.user_id=?) AND c.tenant_id=? ORDER BY c.title",
            (user["id"], user["id"], tenant_of(user))).fetchall()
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
    if is_platform_admin(user):
        return True
    if cls is not None and tenant_of(cls) != tenant_of(user):
        return False
    return user["role"] == "admin" or (cls is not None and cls["teacher_id"] == user["id"])


def can_manage_recording(db, user, rec) -> bool:
    """Check both recording ownership and the school tenant boundary."""
    if is_platform_admin(user):
        return True
    if tenant_of(rec) != tenant_of(user):
        return False
    if user["role"] == "admin" or rec["created_by"] == user["id"]:
        return True
    cls = get_class(db, rec["class_id"]) if rec["class_id"] else None
    return bool(cls and can_manage_class(user, cls))


def can_enter_class(user, cls) -> bool:
    if cls is None:
        return False
    if is_platform_admin(user):
        return True
    if tenant_of(cls) != tenant_of(user):
        return False
    if user["role"] == "admin" or cls["teacher_id"] == user["id"]:
        return True
    row = DB_INSTANCE.conn.execute(
        "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
        (cls["id"], user["id"])).fetchone()
    return row is not None


def book_visible_to(book, user, db) -> bool:
    if not is_platform_admin(user) and tenant_of(book) != tenant_of(user):
        return False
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
    """(background_version, stroke_gen, max_seq, view_version) for sync."""
    wb = db.conn.execute(
        "SELECT background_version, stroke_gen, view_version FROM whiteboards WHERE class_id=?",
        (class_id,)).fetchone()
    row = db.conn.execute(
        "SELECT COALESCE(MAX(seq),0) m FROM whiteboard_strokes WHERE class_id=?",
        (class_id,)).fetchone()
    if not wb:
        return (0, 0, 0, 0)
    vv = int(wb["view_version"] or 0) if "view_version" in wb.keys() else 0
    return (wb["background_version"] or 0, wb["stroke_gen"] or 0, row["m"] or 0, vv)


def whiteboard_view(wb):
    """Teacher's shared board view {s, txr, tyr, page, ts} or None."""
    if wb is None or "view_json" not in wb.keys():
        return None
    try:
        v = json.loads(wb["view_json"] or "{}")
    except Exception:
        return None
    return v if isinstance(v, dict) and v else None


def purge_expired_books(db):
    """Delete in-class teacher uploads older than 14 days (file + row)
    and clear any whiteboard still pointing at them. Bank books
    (expires_at='') are permanent. Returns the number removed."""
    now = _now().isoformat(timespec="seconds")
    rows = db.conn.execute(
        "SELECT id, stored_name FROM books WHERE expires_at!='' AND expires_at<?",
        (now,)).fetchall()
    removed = 0
    for b in rows:
        if b["stored_name"]:
            try:
                os.remove(os.path.join(UPLOADS_DIR, b["stored_name"]))
            except OSError:
                pass
        db.execute(
            "UPDATE whiteboards SET background_book_id=NULL, "
            "background_version=background_version+1, bg_page=1, view_json='', "
            "view_version=view_version+1 WHERE background_book_id=?", (b["id"],))
        db.execute("DELETE FROM books WHERE id=?", (b["id"],))
        removed += 1
    if removed:
        db.log_event("info", "books",
                     f"{removed} فایل کلاسی منقضی (نگه‌داری ۱۴ روزه) به‌صورت خودکار حذف شد")
    return removed


def _delete_book(db, book):
    """Remove a book row + stored file; clear it from any board (v15)."""
    if not book:
        return False
    try:
        fp = os.path.join(UPLOADS_DIR, os.path.basename(book["stored_name"] or ""))
        if fp and os.path.isfile(fp):
            os.remove(fp)
    except OSError:
        pass
    db.execute(
        "UPDATE whiteboards SET background_book_id=NULL, bg_page=1, "
        "background_version=COALESCE(background_version,0)+1 "
        "WHERE background_book_id=?", (book["id"],))
    db.execute("DELETE FROM books WHERE id=?", (book["id"],))
    return True


ACC_KEYS = ("mic", "camera", "chat", "raise")
ACC_COLS = {"mic": "mic", "camera": "camera", "chat": "chat", "raise": "raisehand"}
ACC_LABELS = {"mic": "میکروفون کاربران", "camera": "دوربین کاربران",
              "chat": "گفت‌وگو در کلاس", "raise": "دست بلند کردن"}


def _class_access_global(cls):
    """Class-wide switches from classes.acc_* columns (default on)."""
    out = {}
    for k in ACC_KEYS:
        col = "acc_" + ACC_COLS[k]
        v = 1
        if cls is not None and col in cls.keys():
            v = int(cls[col] if cls[col] is not None else 1)
        out[k] = bool(v)
    return out


def _user_access_row(db, class_id, user_id):
    """Per-user grants for one class member (default: all on)."""
    row = db.conn.execute(
        "SELECT mic,camera,chat,raisehand FROM class_user_access "
        "WHERE class_id=? AND user_id=?", (class_id, user_id)).fetchone()
    if not row:
        return {k: True for k in ACC_KEYS}
    return {"mic": bool(row["mic"]), "camera": bool(row["camera"]),
            "chat": bool(row["chat"]), "raise": bool(row["raisehand"])}


def _effective_access(db, cls, user):
    """Effective permissions for a user in a class: managers exempt,
    everyone else = class switch AND per-user grant."""
    if can_manage_class(user, cls):
        return {k: True for k in ACC_KEYS}
    g = _class_access_global(cls)
    mine = _user_access_row(db, cls["id"], user["id"])
    return {k: bool(g[k] and mine[k]) for k in ACC_KEYS}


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
        "expand": '<path d="M8 3H4a1 1 0 0 0-1 1v4M16 3h4a1 1 0 0 1 1 1v4M8 21H4a1 1 0 0 1-1-1v-4M16 21h4a1 1 0 0 0 1-1v-4"/>',
        "exit": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
        "upload": '<path d="M12 16V4m-5 5 5-5 5 5M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4"/>',
        "board": '<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21l4-4 4 4M7 12l3-3 3 2 3-4"/>',
        "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    }
    return ('<svg class="ic" width="%d" height="%d" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            'stroke-linejoin="round" aria-hidden="true">%s</svg>'
            % (size, size, paths.get(name, "")))


# Poppler is deliberately used instead of a vendored PyMuPDF wheel.  It is
# provided by the OS package manager, has a smaller Python footprint, and
# keeps PDF parsing/rendering out of the portal process' Python heap.
_PDF_PAGE_COUNTS = {}
_PDF_PAGE_COUNT_LOCKS = {}
_PDF_RENDER_LOCKS = {}
_PDF_RENDER_LOCKS_GUARD = threading.Lock()


def _pdf_source(book):
    if not book or book["kind"] != "pdf":
        return None
    stored = os.path.basename(book["stored_name"] or "")
    if not stored:
        return None
    src = os.path.join(UPLOADS_DIR, stored)
    return src if os.path.isfile(src) else None


def _pdf_page_count(book):
    """Return the number of pages, cached against the PDF file identity."""
    src = _pdf_source(book)
    if not src:
        return None
    try:
        st = os.stat(src)
        key = (os.path.realpath(src), int(book["id"]), book["stored_name"] or "",
               st.st_size, st.st_mtime_ns)
    except (OSError, TypeError, ValueError, KeyError):
        return None
    with _PDF_RENDER_LOCKS_GUARD:
        lock = _PDF_PAGE_COUNT_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if key in _PDF_PAGE_COUNTS:
            return _PDF_PAGE_COUNTS[key]
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        try:
            proc = subprocess.run(
                ["pdfinfo", src], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", timeout=12,
                check=False, env=env,
            )
            match = re.search(r"^Pages:\s*(\d+)\s*$", proc.stdout or "", re.MULTILINE)
            count = int(match.group(1)) if proc.returncode == 0 and match else None
            if count is not None and count < 1:
                count = None
        except (OSError, subprocess.SubprocessError, ValueError):
            count = None
        if len(_PDF_PAGE_COUNTS) >= 512:
            _PDF_PAGE_COUNTS.pop(next(iter(_PDF_PAGE_COUNTS)))
        _PDF_PAGE_COUNTS[key] = count
        return count


def _render_pdf_page(book, page):
    """Render a single PDF page to a bounded-size, atomically cached PNG.

    Each cache miss for a page is serialized so a class opening the same
    document on many devices cannot spawn a burst of identical renderers.
    """
    src = _pdf_source(book)
    if not src:
        return None
    try:
        page = max(1, int(page or 1))
        st = os.stat(src)
    except (TypeError, ValueError, OSError):
        return None
    pages = _pdf_page_count(book)
    if not pages:
        return None
    if page > pages:
        page = pages
    cache_dir = os.path.join(UPLOADS_DIR, "rendered")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError:
        return None
    stem = f"{int(book['id'])}_{st.st_size}_{st.st_mtime_ns}_{page}"
    out = os.path.join(cache_dir, stem + ".png")
    if os.path.isfile(out) and os.path.getsize(out) > 8:
        return out
    with _PDF_RENDER_LOCKS_GUARD:
        lock = _PDF_RENDER_LOCKS.setdefault(out, threading.Lock())
    with lock:
        if os.path.isfile(out) and os.path.getsize(out) > 8:
            return out
        tmp_prefix = os.path.join(
            cache_dir, f".{stem}.{os.getpid()}.{threading.get_ident()}"
        )
        tmp_png = tmp_prefix + ".png"
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        try:
            proc = subprocess.run(
                ["pdftoppm", "-q", "-f", str(page), "-l", str(page),
                 "-singlefile", "-scale-to", "1800", "-png", src, tmp_prefix],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=30, check=False, env=env,
            )
            if proc.returncode != 0 or not os.path.isfile(tmp_png):
                return None
            with open(tmp_png, "rb") as fh:
                if fh.read(8) != b"\x89PNG\r\n\x1a\n":
                    return None
            os.replace(tmp_png, out)
            return out
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            try:
                if os.path.exists(tmp_png):
                    os.unlink(tmp_png)
            except OSError:
                pass


def book_background_html(db, book, page: int = 1) -> str:
    if book is None:
        # v12: no centre-board placeholder text (it blocked the writing
        # surface); an empty dotted canvas from .board-empty is enough.
        return '<div class="board-empty"></div>'
    url = f"/files/books/{book['id']}"
    if book["kind"] == "pdf":
        # v16: the page is rendered to an image on the server and shown
        # as a plain <img> — identical in every browser and device.
        return (f'<div class="pdf-page-frame">'
                f'<img class="pdf-page-img" data-book="{int(book["id"])}" '
                f'src="/files/books/{int(book["id"])}/page/{max(1, int(page or 1))}" '
                f'alt="{esc(book["title"])}"></div>')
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


def import_student_records(db, records, default_class: str = "", tenant_id: int = 1) -> dict:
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
                                         student_code=code, phone=phone, class_label=class_label,
                                         tenant_id=tenant_id)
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
                    "INSERT INTO classes(title,slug,galene_group,grade,tenant_id) VALUES(?,?,?,?,?)",
                    (class_label, slug, slug, rec.get("grade", ""), int(tenant_id or 1)))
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
    "/classes": '<rect x="2" y="6" width="12" height="12" rx="3"/><path d="M14 10.5l8-4.5v12l-8-4.5"/>',
    "/admin/users": '<circle cx="9" cy="8" r="3.5"/><path d="M3 20c1.2-3.2 3.4-4.5 6-4.5s4.8 1.3 6 4.5"/><path d="M16 5.5a3.5 3.5 0 0 1 0 6.5M17.5 15.7c1.9.6 3 2 3.5 4.3"/>',
    "/admin/import": '<path d="M12 3v12M7 8l5-5 5 5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    "/books": '<path d="M5 3h13a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H6a2 2 0 0 1-2-2V6a3 3 0 0 1 3-3z"/><path d="M8 7h7M8 11h5"/>',
    "/recordings": '<circle cx="12" cy="12" r="9"/><path d="M10 8.5l6 3.5-6 3.5z"/>',
    "/admin/settings": '<path d="M4 6h7M15 6h5M4 12h3M11 12h9M4 18h9M17 18h3"/><circle cx="13" cy="6" r="2.2"/><circle cx="9" cy="12" r="2.2"/><circle cx="15" cy="18" r="2.2"/>',
    "/reports": '<path d="M5 20v-7M11 20V5M17 20v-10"/><path d="M3 20h18"/>',
    "/profile": '<circle cx="12" cy="8" r="3.6"/><path d="M5 20c1.4-3.4 4-5 7-5s5.6 1.6 7 5"/>',
    "/admin/monitoring": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "/admin/logs": '<path d="M5 3h11l4 4v14H5z"/><path d="M8 9h9M8 13h9M8 17h6"/>',
    "/admin/tenants": '<rect x="3" y="4" width="18" height="7" rx="1.5"/><rect x="3" y="14" width="18" height="7" rx="1.5"/><path d="M7 7.5h.01M7 17.5h.01"/>',
    "/quizzes": '<circle cx="12" cy="12" r="9"/><path d="M9.5 9.3a2.6 2.6 0 1 1 3.6 2.3c-.7.3-1.1.8-1.1 1.9"/><path d="M12 17h.01"/>',
    "/homework": '<rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 4.5a3 3 0 0 1 6 0"/><path d="m9.5 14 2 2 3.5-3.5"/>',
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
        db.log_event("info" if status == "ok" else "warning", "bot",
                     f"{kind} -> {group.get('platform', '')}:{group.get('chat_id', '')} [{status}] {str(message)[:200]}")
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
    now_ts = int(_now().timestamp())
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


def _now():
    """Platform time is Asia/Tehran: bells/schedules are Tehran wall times
    and every displayed date is Jalali. (v12)"""
    return tehran_now()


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


def _normalize_schedule_rows(rows):
    """Renumber a day's periods when synced data repeats/misses values
    (e.g. every entry arrives with period 1, so the join picker showed
    'زنگ اول' N times): entries keep their stored order and become 1..n
    for that day. Exact duplicates (day+period+subject) are dropped."""
    out, seen, by_day = [], set(), {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        key = (str(r.get("day") or ""), int(r.get("period") or 0),
               str(r.get("subject") or ""))
        if key in seen:
            continue
        seen.add(key)
        item = dict(r)
        by_day.setdefault(str(r.get("day") or ""), []).append(item)
        out.append(item)
    for day_rows in by_day.values():
        periods = [int(r.get("period") or 0) for r in day_rows]
        if len(set(periods)) != len(periods) or any(q <= 0 for q in periods):
            for i, r in enumerate(day_rows, 1):
                r["period"] = i
    return out


def _class_schedules(cls):
    try:
        rows = json.loads((cls["schedules"] if "schedules" in cls.keys() else "") or "[]")
    except Exception:
        return []
    return _normalize_schedule_rows(rows if isinstance(rows, list) else [])


def current_lesson(db, cls, now=None):
    """Today's lesson for a class from the synced weekly schedule + bells.
    Returns {period, subject, teacher_name, start, end, state} with state
    'now' | 'next' | 'done' | 'today', or None when nothing is scheduled."""
    now = now or _now()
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
    now = now or _now()
    try:
        return datetime.fromisoformat(cls["live_ends_at"]) > now
    except Exception:
        return False


def prepare_class_recording(db, cls, stable_sec: int = 120) -> dict:
    """Queue raw tracks belonging to an ended class for delayed rendering.

    Galene finalizes a participant's segment when that participant
    disconnects.  A file can still be inside the stability window when the
    class ends, so this is only the first attempt; recording_worker retries
    closed classes until every raw track is ready.  Active classes are never
    scanned by this helper.
    """
    if cls is None or not cls["live_ends_at"] or class_is_live(cls):
        return {"jobs": 0, "files": 0}
    # Closing the portal class must also close Galene's writer.  Otherwise
    # a teacher who stays connected keeps appending to the raw file and the
    # stability check can never prepare it for rendering.
    stop_class_recording(db, cls)
    from portal.session_recordings import scan_recordings
    root = os.environ.get(
        "GALENE_RECORDINGS_DIR", os.path.join(BASE_DIR, "galene", "recordings"))
    tenant_id = int(cls["tenant_id"] or 1) if "tenant_id" in cls.keys() else 1
    return scan_recordings(
        db, root, created_by=cls["live_by"] or cls["teacher_id"],
        stable_sec=stable_sec, settings=db.get_settings(tenant_id=tenant_id),
        only_closed=True, group_name=galene_slug_for(cls))


def refresh_class_live(db, cls):
    """Auto-close a live class whose activating teacher has been offline
    for more than 5 minutes; returns the (possibly fresh) class row."""
    if cls is None or not class_is_live(cls):
        return cls
    now = _now()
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
        updated = get_class(db, cls["id"])
        prepare_class_recording(db, updated)
        return updated
    return cls


def activate_class(db, cls, user, period=None, now=None):
    """Start (or switch) the live period chosen by the teacher: students
    may join until that bell ends (or a bounded 2h window if unknown)."""
    now = now or _now()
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
    if user and not is_platform_admin(user):
        settings = {**settings, **db.get_tenant_settings(tenant_of(user))}
    primary = settings.get("primary_color") or "#2563eb"
    accent = settings.get("accent_color") or "#0ea5e9"
    school = esc(settings.get("school_name") or "مدرسه")
    logo = esc((settings.get("logo_text") or school[:1]))
    if user:
        if user["role"] == "admin":
            links = [("/dashboard", "داشبورد"), ("/classes", "کلاس‌ها"),
                     ("/admin/users", "کاربران"), ("/admin/import", "ورود از اکسل"),
                     ("/books", "بانک کتاب"), ("/recordings", "ضبط و رندر"),
                     ("/reports", "گزارشات"), ("/admin/monitoring", "مانیتورینگ"),
                     ("/admin/logs", "لاگ‌های سیستم"), ("/admin/tenants", "مدارس و پلاگین‌ها"),
                     ("/admin/settings", "تنظیمات و برندینگ"), ("/profile", "حساب من")]
        elif user["role"] == "teacher":
            links = [("/dashboard", "داشبورد"), ("/classes", "کلاس‌های من"),
                     ("/books", "بانک کتاب"), ("/recordings", "ضبط کلاس‌ها"),
                     ("/reports", "گزارشات"), ("/profile", "حساب من")]
        else:
            links = [("/dashboard", "داشبورد من"), ("/classes", "کلاس‌های من"),
                     ("/books", "کتاب‌های درسی"), ("/profile", "حساب من")]
        _extra_links = []
        if settings.get(QUIZ_SETTING) == "1":
            _extra_links.append(("/quizzes", "آزمون‌ها"))
        if settings.get(HOMEWORK_SETTING) == "1":
            _extra_links.append(("/homework", "تکالیف"))
        if _extra_links:
            links = links[:-1] + _extra_links + [links[-1]]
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
        burger = ('<button class="nav-burger" id="navBurger" type="button" aria-label="منوی اصلی" aria-haspopup="dialog">'
                  '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" '
                  'stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>')
        _modal_links = "".join(
            f'<a href="{u}">{portal_icon(u)}<span>{esc(t)}</span></a>' for u, t in links)
        clock = '<span class="platform-clock" id="platformClock" title="ساعت ایران (تهران)"></span>'
        clock_script = ("<script>(function(){var ck=document.getElementById('platformClock');"
                        "if(!ck)return;function tick(){try{ck.textContent=new Intl.DateTimeFormat('fa-IR',{timeZone:'Asia/Tehran',weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(new Date());}catch(err){}}"
                        "tick();setInterval(tick,1000);})();</script>")
        nav_modal = (f'<div class="nav-modal-backdrop" id="navModal" hidden>'
                     f'<div class="nav-modal" role="dialog" aria-modal="true" aria-label="منوی اصلی">'
                     f'<div class="nav-modal-head"><span>منوی اصلی</span>'
                     f'<button class="nav-modal-close" id="navModalClose" type="button" aria-label="بستن">×</button></div>'
                     f'<div class="nav-modal-user">{nav}</div>'
                     f'<nav class="nav-modal-links">{_modal_links}</nav>'
                     f'</div></div>')
    else:
        nav = '<a href="/login">ورود</a>'
        sidebar = ""
        topnav = ""
        bottomnav = ""
        burger = ""
        nav_modal = ""
        clock = ""
        clock_script = ""
    layout_class = "layout portal-layout" if user else "layout public-layout"
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} | {school}</title>
<link rel="stylesheet" href="/static/style.css?v=26">
<link rel="preload" as="font" type="font/woff2" crossorigin href="/static/fonts/Shabnam-FD.woff2">
<style>:root{{--primary:{esc(primary)};--accent:{esc(accent)}}}</style>
{extra_head}
</head>
<body>
<header class="topbar">
  <a class="logo" href="/"><span class="logo-badge">{logo}</span><span>{school}</span></a>
  {topnav}<nav>{nav}</nav>{clock}{burger}
</header>
{nav_modal}
<div class="{layout_class}">{sidebar}<main class="main">{content}</main></div>
{bottomnav}
{clock_script}
<footer>طراحی و توسعه : سید مهدی بیات</footer>
<script>
(function(){{var m=document.getElementById('navModal');
function openM(){{if(m){{m.hidden=false;}}}}
function closeM(){{if(m){{m.hidden=true;}}}}
['navBurger','menuToggle'].forEach(function(id){{var b=document.getElementById(id);if(b)b.addEventListener('click',function(e){{e.stopPropagation();if(m){{m.hidden?openM():closeM();}}}});}});
var cx=document.getElementById('navModalClose');if(cx)cx.addEventListener('click',closeM);
if(m){{m.addEventListener('click',function(e){{if(e.target===m)closeM();}});}}
document.addEventListener('keydown',function(e){{if(e.key==='Escape')closeM();}});
document.querySelectorAll('.topnav a,.bottomnav a,.sidebar a,.nav-modal-links a').forEach(function(a){{if(a.getAttribute('href')===location.pathname)a.classList.add('active');}});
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

def landing_page(db, tenant_id=1):
    s = effective_settings(db, tenant_id)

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


def login_page(db, query, tenant_id=1):
    s = effective_settings(db, tenant_id)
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
    s = user_settings(db, user)
    classes = visible_classes(db, user)
    if is_platform_admin(user):
        books = db.conn.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
        recordings = db.conn.execute(
            "SELECT COUNT(*) c FROM recordings WHERE status IN ('scheduled','rendering')"
        ).fetchone()["c"]
        today_att = db.conn.execute(
            "SELECT COUNT(*) c FROM attendance WHERE date=? AND last_seen<>''", (today_str(),)
        ).fetchone()["c"]
    else:
        _tid = tenant_of(user)
        books = db.conn.execute(
            "SELECT COUNT(*) c FROM books WHERE tenant_id=?", (_tid,)).fetchone()["c"]
        recordings = db.conn.execute(
            "SELECT COUNT(*) c FROM recordings WHERE status IN ('scheduled','rendering') AND tenant_id=?",
            (_tid,)).fetchone()["c"]
        today_att = db.conn.execute(
            "SELECT COUNT(*) c FROM attendance a JOIN classes c ON c.id=a.class_id "
            "WHERE a.date=? AND a.last_seen<>'' AND c.tenant_id=?",
            (today_str(), _tid)).fetchone()["c"]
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
      <div class="stat"><span class="stat-ic">{portal_icon("/classes")}</span><b>{len(classes)}</b><span>کلاس در دسترس</span></div>
      <div class="stat"><span class="stat-ic">{portal_icon("/books")}</span><b>{books}</b><span>کتاب/فایل در بانک کتاب</span></div>
      <div class="stat"><span class="stat-ic">{portal_icon("/reports")}</span><b>{today_att}</b><span>حضور ثبت‌شده امروز</span></div>
      <div class="stat"><span class="stat-ic">{portal_icon("/recordings")}</span><b>{recordings}</b><span>ضبط در صف رندر</span></div>
    </div>
    <h2>کلاس‌های من</h2>
    <div class="grid">{cards or '<div class="card">هنوز کلاسی برای شما ثبت نشده است.</div>'}</div>
    """
    return layout(db, user, "داشبورد", content, s)


def settings_page(db, user, query):
    s = effective_settings(db, tenant_of(user))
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
      <p class="muted">هر ضبط بعد از تأخیر زیر، بلافاصله و با حداکثر منابع سرور (همهٔ هسته‌های CPU، بدون محدودیت زمانی یا اولویت پایین) رندر می‌شود تا در اولین فرصت آماده باشد.</p>
      <div class="field-row">
        {field("recording_delay_minutes","تأخیر شروع رندر (دقیقه)")}
        {select_field("recording_render_mode","حالت رندر ضبط‌ها",[("mux","Mux یکپارچه جلسه — MP4 فشرده 720p/600k (پیشنهادی)"),("copy","سریع — MP4 فشرده 720p/600k (پردازش ultrafast)"),("transcode","استاندارد — MP4 فشرده 720p/600k (هر فایل جدا)")])}
        {field("recording_session_gap_minutes","فاصله گروه‌بندی جلسه در اسکن ضبط (دقیقه)")}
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

      <h2>امکانات آموزشی (آزمون و تکلیف)</h2>
      <p class="muted">این امکانات فقط وقتی در منو دیده می‌شوند و قابل استفاده‌اند که اینجا فعال باشند.
      بدون فعال‌سازی، صفحات آزمون و تکلیف برای همه غیرقابل دسترسی‌اند.</p>
      <div class="field-row">
        {select_field("feature_quiz_enabled","آزمون آنلاین",[("0","غیرفعال"),("1","فعال")])}
        {select_field("feature_homework_enabled","تکلیف و ارسال پاسخ",[("0","غیرفعال"),("1","فعال")])}
      </div>

      <h2>فرضیات تخمین ظرفیت (صفحه مانیتورینگ)</h2>
      <p class="muted">این اعداد ورودی مدل تخمین ظرفیت در صفحه «مانیتورینگ» هستند: پهنای باند خروجی سرور،
      مصرف تقریبی هر بیننده و میانگین تعداد دانش‌آموز هر کلاس را با شرایط واقعی مدرسه تنظیم کنید.</p>
      <div class="field-row">
        {field("capacity_bandwidth_mbps","پهنای باند خروجی سرور (Mbps)")}
        {field("capacity_viewer_mbps","مصرف هر بیننده (Mbps)")}
        {field("capacity_class_size","میانگین دانش‌آموز هر کلاس")}
      </div>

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
    _tenants = {}
    try:
        _tenants = {t["id"]: t["slug"] for t in db.conn.execute("SELECT id, slug FROM tenants")}
    except Exception:
        pass
    if is_platform_admin(user):
        rows = db.conn.execute("SELECT * FROM users ORDER BY tenant_id, role, full_name").fetchall()
    else:
        rows = db.conn.execute(
            "SELECT * FROM users WHERE tenant_id=? ORDER BY role, full_name",
            (tenant_of(user),)).fetchall()

    _tenant_options = ""
    if is_platform_admin(user):
        _tenant_options = ('<div><label>مدرسه (tenant)</label><select name="tenant_id">'
                           + "".join(f'<option value="{t["id"]}">{esc(t["slug"])}</option>'
                                     for t in db.conn.execute("SELECT * FROM tenants ORDER BY id"))
                           + "</select></div>")

    _counts = {
        "student": sum(1 for r in rows if r["role"] == "student"),
        "teacher": sum(1 for r in rows if r["role"] == "teacher"),
        "admin": sum(1 for r in rows if r["role"] == "admin"),
    }
    _active = sum(1 for r in rows if r["is_active"])
    _body_rows = []
    for r in rows:
        _search = " ".join(str(r[k] or "") for k in
                           ("username", "full_name", "student_code", "class_label", "phone"))
        _body_rows.append(
            f'<tr data-user-row data-user-search="{esc(_search)}">'
            f'<td><span class="user-name-cell">{esc(r["full_name"] or r["username"])}</span>'
            f'<small dir="ltr">{esc(r["username"])}</small></td>'
            f'<td><span class="badge">{esc(ROLE_LABELS.get(r["role"], r["role"]))}</span></td>'
            f'<td>{esc(r["student_code"])}</td><td>{esc(r["class_label"])}</td>'
            f'<td>{esc(_tenants.get(tenant_of(r), ""))}</td>'
            f'<td><span class="user-state {"on" if r["is_active"] else "off"}">'
            f'{"فعال" if r["is_active"] else "غیرفعال"}</span></td>'
            f'<td><form method="post" action="/admin/users/{r["id"]}/toggle">'
            f'<button class="btn small secondary">تغییر وضعیت</button></form></td></tr>'
        )
    _body_rows = "".join(_body_rows)

    content = f"""
    <section class="users-page">
      <header class="users-hero">
        <div class="users-hero-copy">
          <span class="users-eyebrow">مدیریت مدرسه</span>
          <h1>مدیریت کاربران</h1>
          <p>حساب‌های دانش‌آموزان، دبیران و مدیران را از یک صفحه بررسی و مدیریت کنید.</p>
        </div>
        <div class="users-hero-total">
          <strong>{len(rows)}</strong><span>حساب ثبت‌شده</span>
        </div>
      </header>
      <div class="users-stats">
        <div class="users-stat"><span>دانش‌آموزان</span><strong>{_counts["student"]}</strong></div>
        <div class="users-stat"><span>دبیران</span><strong>{_counts["teacher"]}</strong></div>
        <div class="users-stat"><span>مدیران</span><strong>{_counts["admin"]}</strong></div>
        <div class="users-stat"><span>حساب‌های فعال</span><strong>{_active}</strong></div>
      </div>
      {flash(query)}
      <form method="post" action="/admin/users/create" class="card users-create-form">
        <div class="users-section-heading">
          <div><span class="users-section-kicker">ثبت حساب جدید</span><h2>افزودن کاربر</h2></div>
          <span class="users-section-note">اطلاعات ورود و مشخصات فردی</span>
        </div>
        <div class="field-row">
          <div><label>نام کاربری</label><input name="username" required autocomplete="off"></div>
          <div><label>رمز عبور</label><input name="password" type="password" required autocomplete="new-password"></div>
          <div><label>نام و نام خانوادگی</label><input name="full_name"></div>
          <div><label>نقش</label><select name="role">
            <option value="student">دانش‌آموز</option><option value="teacher">دبیر</option>
            <option value="admin">مدیر</option></select></div>
          <div><label>کد دانش‌آموزی/ملی</label><input name="student_code"></div>
          <div><label>موبایل</label><input name="phone" inputmode="tel"></div>
          <div><label>کلاس (برچسب)</label><input name="class_label"></div>
          {_tenant_options}
        </div>
        <div class="users-form-actions"><button class="btn">ثبت کاربر</button></div>
      </form>
      <section class="card users-list-card">
        <div class="users-list-heading">
          <div><h2>فهرست کاربران</h2><p>برای پیدا کردن حساب، نام، نام کاربری یا کد را جست‌وجو کنید.</p></div>
          <label class="users-search"><span>جست‌وجو</span>
            <input id="usersSearch" type="search" placeholder="نام، نام کاربری، کد یا کلاس…">
          </label>
        </div>
        <div class="users-table-scroll">
          <table class="users-table" id="usersTable">
            <thead><tr><th>نام و نام کاربری</th><th>نقش</th><th>کد</th>
            <th>کلاس</th><th>مدرسه</th><th>وضعیت</th><th></th></tr></thead>
            <tbody>{_body_rows or '<tr><td colspan="7" class="muted">کاربری ثبت نشده است.</td></tr>'}</tbody>
          </table>
        </div>
        <p class="users-empty" id="usersEmpty" hidden>کاربری با این عبارت پیدا نشد.</p>
      </section>
    </section>
    <script>
    (function() {{
      var q=document.getElementById('usersSearch'), table=document.getElementById('usersTable');
      if(!q||!table)return;
      q.addEventListener('input',function() {{
        var term=(q.value||'').trim().toLocaleLowerCase();
        var shown=0;
        table.querySelectorAll('[data-user-row]').forEach(function(row) {{
          var match=(row.getAttribute('data-user-search')||'').toLocaleLowerCase().indexOf(term)>=0;
          row.hidden=!match;
          if(match)shown++;
        }});
        var empty=document.getElementById('usersEmpty');
        if(empty)empty.hidden=shown!==0;
      }});
    }})();
    </script>"""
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
    today_name = FA_WEEKDAYS.get(_now().weekday(), "")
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
    s = user_settings(db, user)
    cls = refresh_class_live(db, cls)
    lesson_now = current_lesson(db, cls)
    live_now = class_is_live(cls)
    ensure_whiteboard(db, cls["id"])
    wb = db.conn.execute("SELECT * FROM whiteboards WHERE class_id=?", (cls["id"],)).fetchone()
    bg_book = db.conn.execute("SELECT * FROM books WHERE id=?", (wb["background_book_id"],)).fetchone() if wb and wb["background_book_id"] else None
    can_draw = can_manage_class(user, cls) or (s.get("allow_student_draw") == "1" and user["role"] == "student")
    _live_per = int(cls["live_period"] or 0) if "live_period" in cls.keys() else 0
    _cls_subject = (cls["subject"] or "") if "subject" in cls.keys() else ""

    def _book_matches_period(b):
        # v12: every period/subject has its own books. This class's own
        # uploads always match; bank books match when their period is
        # unset (0 = all periods) or equals the live period, and their
        # subject is unset or equals the class subject.
        if b["class_id"] == cls["id"]:
            return True
        bp = int(b["period"] or 0) if "period" in b.keys() else 0
        if bp and _live_per and bp != _live_per:
            return False
        bs = (b["subject"] or "") if "subject" in b.keys() else ""
        if bs and _cls_subject and bs != _cls_subject:
            return False
        return True

    books = [b for b in db.conn.execute("SELECT * FROM books ORDER BY title").fetchall()
             if book_visible_to(b, user, db) and _book_matches_period(b)]
    book_opts = '<option value="">— تخته خالی —</option>' + "".join(
        f'<option value="{b["id"]}"{" selected" if bg_book and bg_book["id"]==b["id"] else ""}>{esc(b["title"])} ({esc(b["kind"])})</option>' for b in books)
    board_tools = ""
    if s.get("whiteboard_enabled") == "1":
        manage_cls = can_manage_class(user, cls)
        book_row = ""
        if manage_cls:
            book_row = f"""
            <div class="board-files-backdrop" id="boardFilesBackdrop" hidden></div>
            <div class="board-book-row board-files board-files-popup" id="boardFilesPanel" hidden>
              <button type="button" class="board-files-close" id="boardFilesClose" aria-label="بستن">×</button>
              <label>نمایش از فایل‌های این زنگ <select id="backgroundBook" style="max-width:320px">{book_opts}</select></label>
              <button class="btn small" id="setBackground" type="button">قرار دادن روی تخته</button>
              <button class="btn small danger" id="deleteBoardFileBtn" type="button">حذف فایل انتخاب‌شده</button>
              <label>تصویر یا PDF <input type="file" id="boardUpload" accept=".pdf,image/*,video/*" style="max-width:220px"></label>
              <button class="btn small secondary" id="boardUploadBtn" type="button">بارگذاری فایل روی تخته</button>
            </div>"""
        tools_inner = ""
        tools_bottom_inner = f"""
            <span class="view-tools">
              <button class="wbtn" id="wbZoomOut" type="button" title="کوچک‌نمایی" aria-label="کوچک‌نمایی">{_svg_icon('minus', 18)}</button>
              <span class="zoom-label" id="wbZoomLabel">۱۰۰٪</span>
              <button class="wbtn" id="wbZoomIn" type="button" title="بزرگ‌نمایی" aria-label="بزرگ‌نمایی">{_svg_icon('plus', 18)}</button>
              <button class="wbtn" id="wbZoomReset" type="button" title="بازنشانی نما" aria-label="بازنشانی نما">{_svg_icon('frame', 18)}</button>
            </span>
            """
        if can_draw:
            tools_bottom_inner += f"""
            <span class="wb-page-group page-tools" id="wbPageGroup"{"" if (bg_book and bg_book["kind"] == "pdf") else " hidden"}>
              <button class="wbtn" id="wbPagePrev" type="button" title="صفحه قبل" aria-label="صفحه قبل">‹</button>
              <span class="zoom-label" id="wbPageLabel">{int(wb["bg_page"] or 1) if "bg_page" in wb.keys() else 1}</span>
              <button class="wbtn" id="wbPageNext" type="button" title="صفحه بعد" aria-label="صفحه بعد">›</button>
            </span>
            """
            tools_inner = f"""
            <span class="ink-tools">
              <button class="wbtn" id="wbToolHand" type="button" title="جابجایی تخته" aria-label="جابجایی تخته" aria-pressed="false">{_svg_icon('mouse', 19)}</button>
              <button class="wbtn active" id="wbToolPen" type="button" title="قلم" aria-label="قلم" aria-pressed="true">{_svg_icon('pen', 19)}</button>
              <button class="wbtn" id="wbToolErase" type="button" title="پاک‌کن" aria-label="پاک‌کن">{_svg_icon('eraser', 19)}</button>
              <button class="wbtn" id="wbToolLaser" type="button" title="اشاره‌گر لیزری" aria-label="اشاره‌گر لیزری">{_svg_icon('laser', 19)}</button>
              <input type="color" id="brushColor" value="#facc15" title="رنگ قلم" aria-label="رنگ قلم">
              <input type="range" id="brushSize" min="1" max="14" value="4" title="ضخامت قلم" aria-label="ضخامت قلم">
              <button class="wbtn danger" id="clearBoard" type="button" title="پاک کردن همه نوشته‌ها" aria-label="پاک کردن همه">{_svg_icon('trash', 18)}</button>
            </span>
            """
        viewer_hint = ('<p class="board-viewer-hint">برای جابه‌جایی و پیمایش، دو انگشت را روی تخته حرکت دهید؛ برای زوم، فاصلهٔ دو انگشت را باز یا بسته کنید. دکمه‌های بزرگ‌نمایی هم از مرکز قاب تخته زوم می‌کنند.</p>')
        toolbar_html = ('<div class="board-toolbar" id="boardToolbar">'
                        '<span class="board-primary"><span class="board-heading">'
                        + _svg_icon('board', 20) + '<h2>تختهٔ کلاس</h2></span></span>'
                        + tools_inner + '</div>')
        present_btn = ('<button type="button" class="present-file-btn" id="presentFileBtn" aria-expanded="false" aria-controls="boardFilesPanel">'
                       + _svg_icon('upload', 18) + '<span>ارائه فایل</span></button>') if manage_cls else ""
        fs_btn = ('<button type="button" class="wbtn board-fs-btn" id="wbFullscreen" title="تمام‌صفحه" aria-label="تمام‌صفحه">'
                  + _svg_icon('expand', 18) + '</button>')
        board_tools = f"""
        <div class="board-section"><h2>تخته تعاملی</h2>
          <p class="muted">با قلم روی فایل بنویسید؛ پاک‌کن، اشاره‌گر لیزری و بزرگ‌نمایی در نوار ابزار شناور تخته است.
          روی موبایل با دو انگشت می‌توانید بزرگ‌نمایی کنید.</p>
          {toolbar_html}
          {book_row}
          <div class="board-wrap" id="boardWrap" data-class-id="{cls['id']}" data-can-draw="{1 if can_draw else 0}" data-can-manage="{1 if can_manage_class(user, cls) else 0}">
            <div class="board-inner" id="boardInner">
              <div class="board-bg" id="boardBg">{book_background_html(db, bg_book, int(wb["bg_page"] or 1) if wb and "bg_page" in wb.keys() else 1)}</div>
              <div class="board-video-layer" id="boardVideoLayer" hidden></div>
              <canvas id="boardCanvas" style="pointer-events:auto" aria-label="سطح تعاملی تخته"></canvas>
              <canvas id="wbLaserCanvas" class="wb-laser-canvas" hidden></canvas>
              <div class="wb-laser" id="wbLaser" hidden></div>

            </div>
              <div class="board-video-controls" id="boardVideoControls" hidden>
              <button type="button" id="bvPlay" aria-label="پخش/توقف">▶</button>
              <input type="range" id="bvSeek" min="0" max="1000" value="0" aria-label="نوار پیمایش فیلم">
              <span class="bv-time" id="bvTime" dir="ltr">0:00 / 0:00</span>
              <button type="button" id="bvStop" aria-label="توقف ارائه فیلم">■</button>
            </div>
          </div>
          {viewer_hint}
          <div class="board-footer board-controls">
            {tools_bottom_inner}
            <bdi class="board-page" id="boardPageLabel" dir="ltr"{"" if (bg_book and bg_book["kind"] == "pdf") else " hidden"}>{int(wb["bg_page"] or 1) if wb and "bg_page" in wb.keys() else 1}</bdi>
            {present_btn}
            {fs_btn}
          </div>
        </div>"""
    slug = galene_slug_for(cls)
    leave_href = f"/classes/{cls['id']}" if can_manage_class(user, cls) else "/dashboard"
    _acc_global = _class_access_global(cls)
    _acc_mine = _effective_access(db, cls, user)
    _is_mgr = can_manage_class(user, cls)

    def _acc_switch_row(k):
        return (f'<div class="acc-row"><span>{ACC_LABELS[k]}</span>'
                f'<input type="checkbox" class="acc-switch" data-acc-key="{k}"'
                f'{" checked" if _acc_global.get(k) else ""}'
                f'{" disabled" if not _is_mgr else ""} aria-label="{ACC_LABELS[k]}"></div>')

    def _acc_state_row(k):
        return (f'<div class="acc-row"><span>{ACC_LABELS[k]}</span>'
                f'<bdi class="acc-state" data-acc-stat="{k}">'
                f'{"مجاز" if _acc_mine.get(k) else "غیرمجاز"}</bdi></div>')

    _acc_users = {}
    if _is_mgr:
        for _r in db.conn.execute(
                "SELECT u.username AS un, a.mic, a.camera, a.chat, a.raisehand "
                "FROM class_user_access a JOIN users u ON u.id=a.user_id "
                "WHERE a.class_id=?", (cls["id"],)):
            _acc_users[_r["un"]] = {"mic": bool(_r["mic"]),
                                    "camera": bool(_r["camera"]),
                                    "chat": bool(_r["chat"]),
                                    "raise": bool(_r["raisehand"])}
    access_script = ('<script>window.__access=' + json.dumps({
        "global": _acc_global, "mine": _acc_mine,
        "user": _user_access_row(db, cls["id"], user["id"]),
        "users": _acc_users}, ensure_ascii=False) + ';</script>')

    class_nav_modal = ('<div class="nav-modal-backdrop" id="navModal" hidden>'
                       '<div class="nav-modal" role="dialog" aria-modal="true" aria-label="تنظیمات کلاس">'
                       '<div class="nav-modal-head"><span>تنظیمات کلاس</span>'
                       '<button class="nav-modal-close" id="navModalClose" type="button" aria-label="بستن">×</button></div>'
                       '<div class="acc-body">'
                       + "".join(_acc_switch_row(k) for k in ACC_KEYS)
                       + '<p class="acc-hint">این کلیدها برای همهٔ شرکت‌کنندگان یک‌جا روشن/خاموش می‌شوند؛ مدیر و دبیر کلاس مستثنا هستند. دسترسی جداگانهٔ هر نفر از پنل «حاضران» تنظیم می‌شود.</p>'
                       + '<div class="acc-mine-title">دسترسی شما</div>'
                       + "".join(_acc_state_row(k) for k in ACC_KEYS)
                       + '</div></div></div>')
    record_btn = ('<button class="tbtn" id="btnRecord" type="button" hidden title="شروع ضبط" aria-label="ضبط کلاس">شروع ضبط</button>'
                  if user["role"] in ("admin", "teacher") else "")
    record_sources_btn = ('<button class="tbtn" id="btnRecordingSources" type="button" hidden title="منابع و چیدمان ضبط" aria-label="منابع و چیدمان ضبط">منابع ضبط</button>'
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
<link rel="stylesheet" href="/static/style.css?v=26">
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
        _today_name = FA_WEEKDAYS.get(_now().weekday(), "")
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
<link rel="stylesheet" href="/static/style.css?v=26">
<style>:root{{--primary:{esc(s.get("primary_color") or "#173a65")};--accent:{esc(s.get("accent_color") or "#2563eb")}}}</style>
</head>
<body class="waiting-page">
<div class="waiting-card wide">
  <h1>{esc(cls["title"])}</h1>
  <p class="muted">زنگ موردنظر را انتخاب کنید؛ با ورود، همان زنگ برای دانش‌آموزان شروع می‌شود.</p>
  <div class="period-list">{_cards}</div>
  <p><button class="btn" id="enterClassBtn" type="button">ورود و شروع زنگ</button></p>
  <p><a class="btn secondary" href="/dashboard">بازگشت به داشبورد</a></p>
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
        _today_name = FA_WEEKDAYS.get(_now().weekday(), "")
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
        lesson_bar = ""  # v14: no lesson info, period switch or status badge in the classroom
    stage_menu_btn = (
        '<button class="nav-burger stage-burger" id="stageBurger" type="button" aria-label="منوی کلاس" aria-haspopup="dialog"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/></svg></button>'
        if can_manage_class(user, cls) else
        f'<a class="tbtn stage-leave-btn" id="stageLeaveBtn" href="{leave_href}" title="ترک کلاس" aria-label="ترک کلاس">{_svg_icon("exit", 20)}</a>')
    body = f"""
    {class_nav_modal}
    <div class="classroom-shell">
      <div class="classroom-main">
        <div class="card live-card">
          {lesson_bar}
          <div class="stage-head">
            <span class="stage-title">{f'<bdi class="school-name">{esc(s.get("school_name") or "")}</bdi>' if (s.get("school_name") or "") else ""}<bdi class="class-name">{esc(cls["title"])}</bdi></span>
          <div class="toolbar" id="liveControls">
            <button class="tbtn" id="btnCamera" type="button" disabled title="دوربین" aria-label="دوربین">دوربین</button>
            <button class="tbtn" id="btnMic" type="button" disabled title="میکروفون" aria-label="میکروفون">میکروفون</button>
            <button class="tbtn" id="btnScreen" type="button" disabled title="اشتراک صفحه" aria-label="اشتراک صفحه">اشتراک صفحه</button>
            {record_btn}
            {record_sources_btn}
            <button class="tbtn" id="btnRaise" type="button" disabled title="دست بلند" aria-label="دست بلند">دست بلند</button>
            <a class="tbtn leave" id="btnLeave" href="{leave_href}" data-manage="{1 if can_manage_class(user, cls) else 0}" title="ترک کلاس">ترک کلاس</a>
          </div>
            <div class="room-indicators">
              <div class="room-signal">
                <span class="status-pill wait"><span class="status-dot"></span><span id="liveStatus">در حال اتصال به کلاس…</span></span>
              </div>
              <span class="presence-pill" id="presencePill" hidden>{users_svg}<span id="presencePillText"></span></span>
              <span class="platform-clock stage-clock" id="platformClock" title="ساعت ایران (تهران)"></span>
              {stage_menu_btn}
            </div>
          </div>
          <div class="alert err" id="liveError" hidden>
            <span id="liveErrorText"></span>
            <button class="btn small" id="btnReconnect" type="button">تلاش دوباره</button>
          </div>
          <div class="video-grid camera-strip" id="videoGrid"></div>
          <div id="captionBar" class="caption-bar" hidden></div>
          <p class="stage-hint" style="text-align:center;margin-top:8px">برای روشن کردن دوربین/میکروفون مرورگر از شما اجازه می‌خواهد.</p>
        {board_tools}
        </div>
        <div class="card side-card room-side">
          <section class="room-panel" id="tabParticipants">
            <div class="room-panel-head"><h2>{users_svg} حاضران <span class="count-chip" id="partCount" hidden>0</span></h2></div>
            <div id="participants"><p class="muted">در حال اتصال…</p></div>
          </section>
          <section class="room-panel" id="tabChat">
            <div class="room-panel-head"><h2><svg class="room-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 11.5A8.5 8.5 0 0 1 12.5 20H5l1.3-3A8.5 8.5 0 1 1 21 11.5ZM8 10h8m-8 4h5"/></svg> گفت‌وگوی کلاس <span class="count-chip" id="chatUnread" hidden>0</span></h2></div>
            <div class="muted" id="chatDestWrap" hidden>پیام خصوصی به <b id="chatDestName"></b>
              <button class="btn small secondary" id="chatDestClear" type="button">لغو (ارسال برای همه)</button></div>
            <div class="chat-box" id="chatBox"></div>
            <div class="chat-send">
              <input id="chatInput" placeholder="متن پیام…" autocomplete="off">
              <button class="send-btn" id="chatSend" type="button" title="ارسال پیام" aria-label="ارسال پیام">ارسال</button>
            </div>
            <input type="file" id="fileInput" hidden>
          </section>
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
    </div>
    <div class="modal-backdrop" id="recordingSourcesModal" hidden>
      <div class="modal-card recording-sources-card" role="dialog" aria-modal="true" aria-labelledby="recordingSourcesTitle">
        <h3 id="recordingSourcesTitle">منابع و چیدمان ضبط</h3>
        <p class="muted">تخته و اشتراک صفحه قاب‌های بزرگ را می‌سازند؛ وبکم‌ها کوچک می‌مانند. اولویت قاب اصلی: تخته، سپس اشتراک صفحه، سپس وبکم دبیر و وبکم دانش‌آموز انتخاب‌شده. اگر فقط یک منبع فعال باشد، تمام قاب را می‌گیرد.</p>
        <p class="muted">برای هر منبع «نمایش در ضبط» را فعال یا خاموش کنید؛ حداقل یک منبع تصویری همیشه باید فعال بماند. تغییرات همین حالا در timeline ضبط اعمال می‌شوند.</p>
        <div class="recording-audio-options">
          <label><input type="checkbox" id="recordingMicEnabled" checked> میکروفون دبیر در صدای نهایی</label>
          <label><input type="checkbox" id="recordingStudentAudio" checked> صدای وبکم دانش‌آموزان</label>
        </div>
        <div id="recordingSourcesList" class="recording-sources-list"></div>
        <div class="modal-actions">
          <button class="btn secondary" id="recordingSourcesAuto" type="button">چیدمان خودکار قاب اصلی</button>
          <button class="btn" type="button" data-recording-sources-close>بستن</button>
        </div>
      </div>
    </div>"""
    _names_map = {}
    try:
        for _m in class_members(db, cls["id"]):
            if _m["full_name"]:
                _names_map[_m["username"]] = _m["full_name"]
        _t = db.conn.execute(
            "SELECT username, full_name FROM users WHERE id=?",
            (cls["teacher_id"],)).fetchone()
        if _t and _t["full_name"]:
            _names_map[_t["username"]] = _t["full_name"]
        if user["full_name"]:
            _names_map[user["username"]] = user["full_name"]
    except Exception:
        pass
    names_script = ('<script>window.__names=' + json.dumps(
        _names_map, ensure_ascii=False) + ';</script>')
    scripts = (access_script + names_script + '<script src="/static/recording-composite.js?v=3"></script>'
               '<script src="/static/galene-protocol.js?v=2"></script>'
               '<script src="/static/classroom.js?v=42" defer></script>'
               '<script src="/static/app.js?v=6" defer></script>')
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(cls["title"])} | کلاس زنده — {esc(s.get("school_name") or "مدرسه")}</title>
<link rel="stylesheet" href="/static/style.css?v=26">
<link rel="preload" as="font" type="font/woff2" crossorigin href="/static/fonts/Vazirmatn-FD-Regular.woff2">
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
    _rows = []
    for b in visible:
        _per = int(b["period"] or 0) if "period" in b.keys() else 0
        _exp_note = ""
        if "expires_at" in b.keys() and b["expires_at"]:
            _exp_note = (f' <span class="muted">(حذف خودکار در {esc(fa_date_str(b["expires_at"]))}'
                         f' — نگه‌داری ۱۴ روزه)</span>')
        _del_form = ""
        if user["role"] in ("admin", "teacher"):
            _del_form = ('<form method="post" action="/books/delete" '
                         'onsubmit="return confirm(\'این فایل حذف شود؟\')">'
                         f'<input type="hidden" name="book_id" value="{b["id"]}">'
                         '<button class="btn small danger">حذف</button></form>')
        _rows.append(
            f'<tr><td><a href="/files/books/{b["id"]}">{esc(b["title"])}</a>{_exp_note}</td>'
            f'<td>{esc(b["subject"])}</td><td>{esc(b["grade"])}</td><td>{esc(b["author"])}</td>'
            f'<td><span class="badge">{esc(b["kind"])}</span></td>'
            f'<td>{("زنگ " + str(_per)) if _per else "همه زنگ‌ها"}</td>'
            f'<td>{esc(fa_date_str(b["created_at"]))}</td>'
            f'<td>{esc(b["class_title"] or "بانک عمومی")}</td>'
            f'<td>{_del_form}</td></tr>')
    rows = "".join(_rows)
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
            <div><label>زنگ (۰ = همه زنگ‌ها)</label><select name="period"><option value="0">همه زنگ‌ها</option><option value="1">زنگ ۱</option><option value="2">زنگ ۲</option><option value="3">زنگ ۳</option><option value="4">زنگ ۴</option><option value="5">زنگ ۵</option><option value="6">زنگ ۶</option></select></div>
            <div><label>پدیدآورنده</label><input name="author"></div>
            <div><label>اختصاص به کلاس</label><select name="class_id">{class_opts}</select></div>
          </div>
          <label>توضیحات</label><textarea name="description" rows="2"></textarea>
          <p><button class="btn">آپلود در بانک کتاب</button></p>
        </form>"""
    content = f"""<h1>بانک کتاب و منابع تدریس</h1>{flash(query)}{upload_form}
    <div class="card"><table><tr><th>عنوان</th><th>درس</th><th>پایه</th><th>پدیدآورنده</th><th>نوع</th><th>زنگ</th><th>تاریخ افزودن</th><th>کلاس</th><th>حذف</th></tr>
    {rows or '<tr><td colspan="8" class="muted">هنوز کتابی ثبت نشده است.</td></tr>'}</table></div>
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

    if user["role"] == "admin" and is_platform_admin(user):
        sessions = db.conn.execute(
            "SELECT a.class_id, a.date, MIN(a.first_seen) first_seen, MAX(a.last_seen) last_seen "
            "FROM attendance a GROUP BY a.class_id, a.date "
            "ORDER BY a.date DESC, a.class_id LIMIT 200").fetchall()
    elif user["role"] == "admin":
        sessions = db.conn.execute(
            "SELECT a.class_id, a.date, MIN(a.first_seen) first_seen, MAX(a.last_seen) last_seen "
            "FROM attendance a JOIN classes c ON c.id=a.class_id "
            "WHERE c.tenant_id=? GROUP BY a.class_id, a.date "
            "ORDER BY a.date DESC, a.class_id LIMIT 200", (tenant_of(user),)).fetchall()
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
    if is_platform_admin(user):
        rows = db.conn.execute(
            "SELECT r.*, c.title class_title FROM recordings r LEFT JOIN classes c ON c.id=r.class_id "
            "ORDER BY r.scheduled_at DESC, r.id DESC").fetchall()
    else:
        rows = db.conn.execute(
            "SELECT r.*, c.title class_title FROM recordings r LEFT JOIN classes c ON c.id=r.class_id "
            "WHERE r.tenant_id=? ORDER BY r.scheduled_at DESC, r.id DESC",
            (tenant_of(user),)).fetchall()
    status_label = {"scheduled": "در صف (زمان‌بندی‌شده)", "rendering": "در حال رندر",
                    "done": "آماده", "failed": "ناموفق", "cancelled": "لغوشده"}
    # Recording mode/delay are tenant-scoped: use the effective settings of
    # this school so the banner and new jobs match what the admin selected.
    s = user_settings(db, user)
    mode_label = {"mux": "Mux یکپارچه جلسه (MP4 فشرده 720p/600k)",
                  "transcode": "استاندارد (MP4 فشرده 720p/600k)",
                  "copy": "سریع (MP4 فشرده 720p/600k)"}.get(
        s.get("recording_render_mode"), s.get("recording_render_mode"))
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
            due = _parse_iso_dt(sched)
            if due is not None and due <= tehran_now():
                remaining = (f'<br><span class="muted">آماده برای رندر (از '
                             f'{esc(fa_datetime_str(sched))}) — در انتظار worker</span>')
            else:
                remaining = f'<br><span class="muted">رندر از: {esc(fa_datetime_str(sched))}</span>'
        out = ""
        if r["status"] == "done" and r["output_path"]:
            out = f'<a href="/recording-output/{r["id"]}">{esc(os.path.basename(r["output_path"]))}</a>'
            try:
                out += f'<br><span class="muted">{esc(fmt_size(os.path.getsize(r["output_path"])))}</span>'
            except OSError:
                pass
        cancel = (f'<form method="post" action="/recordings/{r["id"]}/cancel">'
                  f'<button class="btn small danger">لغو</button></form>'
                  if r["status"] in ("scheduled", "rendering") else "")
        rerender = (f'<form method="post" action="/recordings/{r["id"]}/rerender">'
                    f'<button class="btn small secondary">بازرندر با تنظیم فعلی</button></form>'
                    if r["status"] in ("done", "failed") else "")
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
        tracks_badge = ""
        try:
            _ntracks = len(json.loads(r["tracks_json"] or "[]"))
        except Exception:
            _ntracks = 0
        if _ntracks > 1:
            tracks_badge = f'<br><span class="badge">جلسه یکپارچه: {_ntracks} ترک</span>'
        log_html = ""
        if r["log"]:
            log_html = ('<details><summary>لاگ</summary><pre class="log">'
                        + esc(r["log"]) + "</pre></details>")
        body += (f'<tr><td>{esc(r["title"])}</td><td>{esc(r["class_title"] or "—")}</td>'
                 f'<td><span class="badge {badge_cls}">{esc(status_label.get(r["status"], r["status"]))}</span>{remaining}{tracks_badge}</td>'
                 f'<td>{out}</td><td>{send_cell}</td><td>{rerender}{cancel}{delete_btn}{log_html}</td></tr>')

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
    <div class="alert warn">تنظیم فعلی مدرسه: <b>{esc(mode_label)}</b> · تأخیر <b>{esc(s.get("recording_delay_minutes"))} دقیقه</b>
    بعد از پایان کلاس؛ رندر بلافاصله و با حداکثر منابع سرور (همهٔ هسته‌های CPU) در اولین فرصت آماده می‌شود و
    خروجی همیشه MP4 استاندارد آموزشی (حداکثر 720p، حدود 600kbps ویدیو + 64kbps صدا) است.
    پس از ساخته‌شدن فیلم، فایل‌های خام منبع به‌طور خودکار از سرور حذف می‌شوند.
    حالت رندر و Delay را مدیر از «تنظیمات و برندینگ» تغییر می‌دهد.</div>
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
      <button class="btn secondary">اسکن ضبط‌های گالنه (گروه‌بندی جلسه‌ها و Mux یکپارچه)</button>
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
def feature_disabled_page(db, user, title):
    content = (f'<div class="card"><h1>{esc(title)}</h1>'
               '<p class="muted">این امکان در حال حاضر در تنظیمات پنل مدیر فعال نشده است.</p>'
               '<p><a class="btn secondary" href="/dashboard">بازگشت به داشبورد</a></p></div>')
    return layout(db, user, title, content)


def _monitoring_snapshot(db):
    settings = db.get_settings()
    recordings_dir = os.environ.get(
        "GALENE_RECORDINGS_DIR", os.path.join(BASE_DIR, "galene", "recordings"))
    return collect_snapshot(
        db, settings, db_path=getattr(db, "path", "") or "",
        uploads_dir=UPLOADS_DIR, recordings_dir=recordings_dir)


def monitoring_page(db, user, query):
    s = db.get_settings()
    snap = _monitoring_snapshot(db)
    sysinfo, portal, cap = snap["system"], snap["portal"], snap["capacity"]
    bottleneck_fa = {"network": "پهنای باند خروجی سرور", "cpu": "پردازنده (CPU)",
                     "memory": "حافظه (RAM)"}.get(cap.get("bottleneck"), cap.get("bottleneck"))
    limits_html = "".join(
        f'<tr><td>{esc({"network": "پهنای باند", "cpu": "پردازنده", "memory": "حافظه"}.get(k, k))}</td>'
        f'<td dir="ltr">{len_v:,} کاربر هم‌زمان</td></tr>'
        for k, len_v in (cap.get("limits") or {}).items())
    disks_html = "".join(
        f'<tr><td>{esc(k)}</td><td dir="ltr">{fmt_size(d.get("free_bytes"))} آزاد از {fmt_size(d.get("total_bytes"))}</td>'
        f'<td dir="ltr">{d.get("used_pct")}%</td></tr>'
        for k, d in (sysinfo.get("disks") or {}).items())
    rec_html = "".join(
        f'<span class="badge">{esc(k)}: {esc(v)}</span> ' for k, v in (portal.get("recordings_by_status") or {}).items())
    load_txt = " / ".join(str(v) for v in (sysinfo.get("load") or [])) or "—"
    content = f"""
    <h1>مانیتورینگ سرور</h1>{flash(query)}
    <p class="muted">وضعیت لحظه‌ای سرور و تخمین ظرفیت هم‌زمان کلاس‌ها. این صفحه هر ۱۵ ثانیه
    خودکار به‌روزرسانی می‌شود. تخمین ظرفیت بر اساس فرضیات قابل‌تنظیم پایین صفحه محاسبه می‌شود و
    «ظرفیت پیشنهادی» با حاشیه امن ۳۰٪ از گلوگاه واقعی سرور شماست.</p>
    <div class="grid">
      <div class="stat card"><b data-m="system.cpu_percent">{sysinfo.get("cpu_percent")}%</b><span>مصرف CPU</span></div>
      <div class="stat card"><b data-m="system.mem_used_pct">{sysinfo.get("mem_used_pct")}%</b><span>حافظه استفاده‌شده</span></div>
      <div class="stat card"><b dir="ltr">{esc(load_txt)}</b><span>بار سیستم (۱ / ۵ / ۱۵ دقیقه) — {sysinfo.get("cores")} هسته</span></div>
      <div class="stat card"><b data-m="portal.live_classes">{portal.get("live_classes")}</b><span>کلاس زنده</span></div>
      <div class="stat card"><b data-m="portal.online_users">{portal.get("online_users")}</b><span>کاربر آنلاین (۲ دقیقه اخیر)</span></div>
      <div class="stat card"><b data-m="portal.present_today">{portal.get("present_today")}</b><span>حضور ثبت‌شده امروز</span></div>
      <div class="stat card"><b data-m="capacity.recommended_viewers">{cap.get("recommended_viewers")}</b><span>ظرفیت پیشنهادی — کاربر هم‌زمان</span></div>
      <div class="stat card"><b data-m="capacity.recommended_classes">{cap.get("recommended_classes")}</b><span>ظرفیت پیشنهادی — کلاس هم‌زمان</span></div>
    </div>
    <div class="card">
      <h2 style="margin-top:0">تخمین ظرفیت کاربر روی این سرور</h2>
      <table>
        <tr><th>عامل محدودکننده</th><th>ظرفیت نظری</th></tr>{limits_html}
        <tr><td><b>گلوگاه فعلی</b></td><td><b>{esc(bottleneck_fa)}: <span dir="ltr">{cap.get("bottleneck_viewers")}</span> کاربر
        (<span dir="ltr">{cap.get("theoretical_classes")}</span> کلاس)</b></td></tr>
        <tr><td>ظرفیت محافظه‌کارانه (۵۰٪)</td><td><span dir="ltr">{cap.get("conservative_viewers")}</span> کاربر —
        <span dir="ltr">{cap.get("conservative_classes")}</span> کلاس</td></tr>
        <tr><td><b>ظرفیت پیشنهادی (۷۰٪)</b></td><td><b><span dir="ltr">{cap.get("recommended_viewers")}</span> کاربر —
        <span dir="ltr">{cap.get("recommended_classes")}</span> کلاس</b></td></tr>
        <tr><td>نگه‌داری ضبط خام با فضای آزاد فعلی</td><td>حدود <span dir="ltr">{cap.get("recording_retention_hours")}</span> ساعت ضبط کلاس</td></tr>
      </table>
      <p class="muted">فرضیات: پهنای باند خروجی <span dir="ltr">{esc(cap.get("assumptions", {}).get("bandwidth_mbps"))} Mbps</span>،
      مصرف هر بیننده <span dir="ltr">{esc(cap.get("assumptions", {}).get("viewer_mbps"))} Mbps</span>،
      میانگین <span dir="ltr">{esc(cap.get("class_size"))}</span> دانش‌آموز در هر کلاس.
      در شروع هم‌زمان زنگ‌ها (موج لاگین) و دانش‌آموزان پشت TURN، ظرفیت واقعی کمتر از حداکثر نظری است؛ به همین دلیل ظرفیت پیشنهادی ملاک برنامه‌ریزی باشد.</p>
    </div>
    <div class="grid">
      <div class="card"><h2 style="margin-top:0">دیسک</h2>
        <table><tr><th>بخش</th><th>فضای آزاد</th><th>مصرف</th></tr>{disks_html}</table>
        <p class="muted">بانک کتاب: {fmt_size(portal.get("books_bytes"))} — پایگاه‌داده: {fmt_size(portal.get("db_size_bytes"))} —
        تخته‌ها: <span dir="ltr">{portal.get("whiteboard_strokes")}</span> قلم</p></div>
      <div class="card"><h2 style="margin-top:0">پورتال</h2>
        <table>
          <tr><td>کاربران (مدیر/دبیر/دانش‌آموز)</td><td dir="ltr">{portal.get("users_by_role")}</td></tr>
          <tr><td>کل کلاس‌ها</td><td dir="ltr">{portal.get("classes_total")}</td></tr>
          <tr><td>ضبط‌ها بر اساس وضعیت</td><td>{rec_html or "—"}</td></tr>
          <tr><td>رکوردهای لاگ سیستم</td><td dir="ltr"><a href="/admin/logs">{portal.get("logs_total")}</a></td></tr>
          <tr><td>زمان روشن بودن سرور</td><td dir="ltr">{int((sysinfo.get("uptime_sec") or 0) // 3600)} h</td></tr>
        </table></div>
    </div>
    <div class="card"><h2 style="margin-top:0">توصیه‌های سرور</h2>
      {''.join(f'<p class="alert warn">{esc(r)}</p>' for r in snap.get("recommendations") or [])}</div>
    <form method="post" action="/admin/monitoring" class="card">
      <h2 style="margin-top:0">تنظیم فرضیات ظرفیت</h2>
      <div class="field-row">
        <div><label>پهنای باند خروجی سرور (Mbps)</label><input name="capacity_bandwidth_mbps" value="{esc(s.get("capacity_bandwidth_mbps", ""))}" dir="ltr"></div>
        <div><label>مصرف هر بیننده (Mbps)</label><input name="capacity_viewer_mbps" value="{esc(s.get("capacity_viewer_mbps", ""))}" dir="ltr"></div>
        <div><label>میانگین دانش‌آموز هر کلاس</label><input name="capacity_class_size" value="{esc(s.get("capacity_class_size", ""))}" dir="ltr"></div>
      </div>
      <p><button class="btn">ذخیره و محاسبه دوباره</button></p>
    </form>
    <script>
    (function(){{function setM(m){{Object.keys(m).forEach(function(k){{var v=m[k];
      document.querySelectorAll('[data-m="'+k+'"]').forEach(function(el){{el.textContent=v;}});}});}}
    function tick(){{fetch('/api/admin/monitoring',{{credentials:'same-origin'}})
      .then(function(r){{return r.json();}}).then(function(d){{var flat={{}};
        (function walk(o,p){{if(o&&typeof o==='object')Object.keys(o).forEach(function(k){{walk(o[k],p?p+'.'+k:k);}});
          else flat[p]=o;}})(d,'');setM(flat);}}).catch(function(){{}});}}
    setInterval(tick,15000);}})();
    </script>"""
    return layout(db, user, "مانیتورینگ", content, s)


def logs_page(db, user, query):
    level = (query.get("level") or [""])[0]
    q = (query.get("q") or [""])[0]
    where, params = [], []
    if level in ("info", "warning", "error", "critical"):
        where.append("level=?"); params.append(level)
    if q:
        where.append("(message LIKE ? OR source LIKE ?)"); params += [f"%{q}%", f"%{q}%"]
    sql = "SELECT * FROM system_logs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT 300"
    try:
        rows = db.conn.execute(sql, params).fetchall()
    except Exception:
        rows = []
    counts = {}
    try:
        for r in db.conn.execute("SELECT level, COUNT(*) c FROM system_logs GROUP BY level"):
            counts[r["level"]] = int(r["c"])
    except Exception:
        pass
    def opt(v, label):
        return f'<option value="{v}"{" selected" if level == v else ""}>{label}</option>'
    rows_html = "".join(
        f'<tr><td dir="ltr">{r["id"]}</td><td><span class="badge {"off" if r["level"] == "error" else "wait" if r["level"] == "warning" else "on"}">{esc(r["level"])}</span></td>'
        f'<td>{esc(r["source"])}</td><td>{esc(r["message"])}</td><td>{esc(fa_datetime_str(r["created_at"]))}</td></tr>'
        for r in rows) or '<tr><td colspan="5" class="muted">رکوردی پیدا نشد.</td></tr>'
    content = f"""
    <h1>لاگ‌های سیستم</h1>{flash(query)}
    <p class="muted">رویدادهای مهم سرور: ورودها، شروع/پایان کلاس، رندر ضبط‌ها، ارسال بات‌ها،
    همگام‌سازی با سایت مدرسه و خطاها. مجموع رکوردها: <span dir="ltr">{sum(counts.values())}</span>
    ({esc(counts)})</p>
    <form method="get" action="/admin/logs" class="card">
      <div class="field-row">
        <div><label>سطح</label><select name="level">
          {opt("", "همه سطوح")}{opt("info", "info — رویداد عادی")}{opt("warning", "warning — هشدار")}
          {opt("error", "error — خطا")}{opt("critical", "critical — بحرانی")}</select></div>
        <div><label>جست‌وجو در پیام/منبع</label><input name="q" value="{esc(q)}"></div>
      </div>
      <p><button class="btn">اعمال فیلتر</button>
      <a class="btn secondary" href="/admin/logs?download=1{esc(urllib.parse.quote(level)) and '&level=' + esc(level) or ''}{'&q=' + esc(urllib.parse.quote(q)) if q else ''}">دانلود همه (متنی)</a></p>
    </form>
    <div class="card"><table><tr><th>#</th><th>سطح</th><th>منبع</th><th>پیام</th><th>زمان</th></tr>{rows_html}</table></div>"""
    return layout(db, user, "لاگ‌های سیستم", content)


def tenants_page(db, user, query):
    try:
        tenants = db.conn.execute("SELECT * FROM tenants ORDER BY id").fetchall()
    except Exception:
        tenants = []
    cards = ""
    for t in tenants:
        ts = db.get_tenant_settings(t["id"])
        key = ts.get("sync_bridge_key", "")
        cards += f"""<div class="card"><h2 style="margin-top:0">{esc(t["name"] or t["slug"])}
          <span class="badge" dir="ltr">{esc(t["slug"])}</span>
          <span class="badge {'on' if t["is_active"] else 'off'}">{'فعال' if t["is_active"] else 'غیرفعال'}</span></h2>
          <table>
            <tr><td>دامنه پورتال</td><td dir="ltr">{esc(t["domain"] or "—")}</td></tr>
            <tr><td>آدرس سایت مدرسه (پلاگین)</td><td dir="ltr">{esc(ts.get("sync_site_url") or "—")}</td></tr>
            <tr><td>کلید مشترک bridge این مدرسه</td><td><input type="password" dir="ltr" readonly value="{esc(key)}"></td></tr>
            <tr><td>کاربران</td><td dir="ltr">{db.conn.execute("SELECT COUNT(*) FROM users WHERE tenant_id=?", (t["id"],)).fetchone()[0]}</td></tr>
            <tr><td>کلاس‌ها</td><td dir="ltr">{db.conn.execute("SELECT COUNT(*) FROM classes WHERE tenant_id=?", (t["id"],)).fetchone()[0]}</td></tr>
          </table>
          <p class="muted">تنظیمات پلاگین هر مدرسه (کلید bridge، آدرس سایت، توکن بات‌ها) طبق معماری چندمدرسه‌ای
          جدا از مدارس دیگر نگه‌داری می‌شود؛ مدرسه پیش‌فرض (default) همان پیکربندی فعلی تک‌مدرسه‌ای است.</p></div>"""
    content = f"""
    <h1>مدارس و پلاگین‌ها (چندمدرسه‌ای)</h1>{flash(query)}
    <p class="muted">هر مدرسه رکورد جدا، دامنه جدا و کلید bridge جدا برای پلاگین سایت خودش دارد.
    مهاجرت پوشش کامل داده‌ها به هر مدرسه (tenant scoping) فازبندی‌شده انجام می‌شود؛ ساختار داده از ابتدا آماده است.</p>
    {cards}
    <form method="post" action="/admin/tenants" class="card">
      <h2 style="margin-top:0">ثبت مدرسه جدید</h2>
      <div class="field-row">
        <div><label>نام مدرسه</label><input name="name" required></div>
        <div><label>شناسه یکتا (slug)</label><input name="slug" dir="ltr" placeholder="school-a"></div>
        <div><label>دامنه پورتال این مدرسه</label><input name="domain" dir="ltr" placeholder="class-a.example.ir"></div>
        <div><label>آدرس سایت مدرسه (پلاگین)</label><input name="sync_site_url" dir="ltr" placeholder="https://school-a.ir"></div>
        <div><label>نام کاربری مدیر این مدرسه (اختیاری)</label><input name="admin_username" dir="ltr"></div>
        <div><label>رمز مدیر مدرسه (اختیاری)</label><input name="admin_password" type="password"></div>
        <div><label>نام مدیر مدرسه</label><input name="admin_name"></div>
      </div>
      <p class="muted">کلید bridge این مدرسه خودکار ساخته می‌شود و در کارت مدرسه (فقط مدیر سرور) قابل مشاهده است.</p>
      <p><button class="btn">ثبت مدرسه</button></p>
    </form>"""
    return layout(db, user, "مدارس و پلاگین‌ها", content)


def _class_options(db, user, selected=""):
    opts = '<option value="">— بدون کلاس خاص —</option>'
    for cls in visible_classes(db, user):
        mark = " selected" if str(selected) == str(cls["id"]) else ""
        opts += f'<option value="{cls["id"]}"{mark}>{esc(cls["title"])}</option>'
    return opts


def quizzes_page(db, user, query):
    s = db.get_settings()
    items = ""
    counts = {}
    try:
        for r in db.conn.execute("SELECT quiz_id, COUNT(*) c FROM quiz_questions GROUP BY quiz_id"):
            counts[r[0]] = int(r[1])
    except Exception:
        pass
    for qz in list_quizzes(db, user):
        items += (f'<div class="card"><h3 style="margin-top:0"><a href="/quizzes/{qz["id"]}">{esc(qz["title"])}</a></h3>'
                  f'<p class="muted">{esc(qz["class_title"] or "")} · {counts.get(qz["id"], 0)} سؤال · {esc(qz["created_at"])}</p>'
                  f'<p>{esc(qz["description"] or "")}</p></div>')
    create = ""
    if user["role"] in ("admin", "teacher"):
        create = f"""<form method="post" action="/quizzes/create" class="card">
          <h2 style="margin-top:0">ساخت آزمون جدید</h2>
          <div class="field-row"><div><label>عنوان آزمون</label><input name="title" required></div>
          <div><label>کلاس مرتبط</label><select name="class_id">{_class_options(db, user)}</select></div></div>
          <label>توضیحات</label><textarea name="description" rows="2"></textarea>
          <p><button class="btn">ساخت آزمون</button></p></form>"""
    empty_html = '<div class="card muted">آزمونی ثبت نشده است.</div>'
    content = f"<h1>آزمون‌های آنلاین</h1>{flash(query)}{create}{items or empty_html}"
    return layout(db, user, "آزمون‌ها", content, s)


def quiz_detail_page(db, user, quiz, query):
    s = db.get_settings()
    questions = quiz_questions(db, quiz["id"])
    is_manager = user["role"] == "admin" or quiz["created_by"] == user["id"]
    qhtml = ""
    for idx, q in enumerate(questions, 1):
        try:
            opts = json.loads(q["options_json"] or "[]")
        except Exception:
            opts = []
        if is_manager:
            olist = "".join(
                f'<li{" style=font-weight:bold" if i == q["correct_index"] else ""}>{esc(o)}{" ✔" if i == q["correct_index"] else ""}</li>'
                for i, o in enumerate(opts))
            qhtml += f'<div class="card"><p><b>سؤال {idx} ({q["points"]} نمره)</b></p><p>{esc(q["text"])}</p><ol>{olist}</ol></div>'
        else:
            radios = "".join(
                f'<label style="display:block"><input type="radio" name="q_{q["id"]}" value="{i}"> {esc(o)}</label>'
                for i, o in enumerate(opts))
            qhtml += f'<div class="card"><p><b>سؤال {idx} ({q["points"]} نمره)</b></p><p>{esc(q["text"])}</p>{radios}</div>'
    manager_html = ""
    if is_manager:
        try:
            attempts = db.conn.execute(
                "SELECT a.*, u.full_name, u.username FROM quiz_attempts a JOIN users u ON u.id=a.user_id "
                "WHERE a.quiz_id=? ORDER BY a.id DESC LIMIT 100", (quiz["id"],)).fetchall()
        except Exception:
            attempts = []
        ahtml = "".join(
            f'<tr><td>{esc(a["full_name"] or a["username"])}</td><td dir="ltr">{a["score"]} / {a["max_score"]}</td>'
            f'<td dir="ltr">{a["percent"]}%</td><td dir="ltr">{esc(a["submitted_at"])}</td></tr>' for a in attempts)
        manager_html = f"""<div class="card"><h2 style="margin-top:0">نتایج ({len(attempts)})</h2>
          <table><tr><th>دانش‌آموز</th><th>نمره</th><th>درصد</th><th>زمان</th></tr>{ahtml or '<tr><td class="muted">هنوز پاسخی ثبت نشده است.</td></tr>'}</table></div>
        <form method="post" action="/quizzes/{quiz["id"]}/questions" class="card">
          <h2 style="margin-top:0">افزودن سؤال</h2>
          <label>متن سؤال</label><textarea name="text" rows="2" required></textarea>
          <div class="field-row">
            <div><label>گزینه ۱</label><input name="opt0" required></div>
            <div><label>گزینه ۲</label><input name="opt1" required></div>
            <div><label>گزینه ۳</label><input name="opt2"></div>
            <div><label>گزینه ۴</label><input name="opt3"></div>
          </div>
          <div class="field-row">
            <div><label>پاسخ صحیح</label><select name="correct_index">
              <option value="0">گزینه ۱</option><option value="1">گزینه ۲</option>
              <option value="2">گزینه ۳</option><option value="3">گزینه ۴</option></select></div>
            <div><label>نمره سؤال</label><input name="points" value="1" dir="ltr"></div>
          </div>
          <p><button class="btn">افزودن سؤال</button></p></form>"""
    elif questions:
        try:
            mine = db.conn.execute(
                "SELECT * FROM quiz_attempts WHERE quiz_id=? AND user_id=? ORDER BY id DESC",
                (quiz["id"], user["id"])).fetchall()
        except Exception:
            mine = []
        mhtml = "".join(
            f'<p><span class="badge">نمره شما: {a["score"]} از {a["max_score"]} ({a["percent"]}٪)</span> <span class="muted">{esc(a["submitted_at"])}</span></p>'
            for a in mine)
        manager_html = f"""<form method="post" action="/quizzes/{quiz["id"]}/attempt" class="card">
          {mhtml}<p><button class="btn">ثبت پاسخ‌ها</button></p></form>"""
    content = f"""<h1>{esc(quiz["title"])}</h1>{flash(query)}
    <p><a href="/quizzes">← همه آزمون‌ها</a></p>
    <p class="muted">{esc(quiz["description"] or "")}</p>{qhtml}{manager_html}"""
    return layout(db, user, quiz["title"], content, s)


def homework_page(db, user, query):
    s = db.get_settings()
    items = ""
    for hw in list_homeworks(db, user):
        due = f' · مهلت: {esc(hw["due_date"])}' if hw["due_date"] else ""
        items += (f'<div class="card"><h3 style="margin-top:0"><a href="/homework/{hw["id"]}">{esc(hw["title"])}</a></h3>'
                  f'<p class="muted">{esc(hw["class_title"] or "")}{due}</p><p>{esc(hw["description"] or "")}</p></div>')
    create = ""
    if user["role"] in ("admin", "teacher"):
        create = f"""<form method="post" action="/homework/create" class="card">
          <h2 style="margin-top:0">تعریف تکلیف جدید</h2>
          <div class="field-row"><div><label>عنوان تکلیف</label><input name="title" required></div>
          <div><label>کلاس مرتبط</label><select name="class_id">{_class_options(db, user)}</select></div>
          <div><label>مهلت تحویل (مثلاً 1405-10-05)</label><input name="due_date" dir="ltr"></div></div>
          <label>شرح تکلیف</label><textarea name="description" rows="3"></textarea>
          <p><button class="btn">ثبت تکلیف</button></p></form>"""
    empty_html = '<div class="card muted">تکلیفی ثبت نشده است.</div>'
    content = f"<h1>تکالیف</h1>{flash(query)}{create}{items or empty_html}"
    return layout(db, user, "تکالیف", content, s)


def homework_detail_page(db, user, hw, query):
    s = db.get_settings()
    is_manager = user["role"] == "admin" or hw["created_by"] == user["id"]
    subs = list_submissions(db, hw["id"])
    own = next((x for x in subs if x["user_id"] == user["id"]), None)
    body = f"""<h1>{esc(hw["title"])}</h1>{flash(query)}
    <p><a href="/homework">← همه تکالیف</a></p>
    <div class="card"><p>{esc(hw["description"] or "")}</p>
    {'<p class="muted">مهلت تحویل: ' + esc(hw["due_date"]) + '</p>' if hw["due_date"] else ''}</div>"""
    if is_manager:
        rows = ""
        for sub in subs:
            file_link = (f'<a href="/homework-files/{sub["id"]}">{esc(sub["file_name"])}</a>'
                         if sub["stored_name"] else "—")
            rows += f"""<tr><td>{esc(sub["full_name"] or sub["username"])}</td>
              <td>{esc(sub["body_text"] or "")}</td><td>{file_link}</td>
              <td><form method="post" action="/homework/{hw['id']}/grade/{sub['id']}">
                <input name="grade" value="{esc(sub["grade"])}" placeholder="نمره/ارزیابی" style="width:120px">
                <input name="comment" value="{esc(sub["comment"])}" placeholder="نظر دبیر" style="width:160px">
                <button class="btn small">ثبت ارزیابی</button></form></td>
              <td dir="ltr">{esc(sub["submitted_at"])}</td></tr>"""
        body += f"""<div class="card"><h2 style="margin-top:0">پاسخ‌های دانش‌آموزان ({len(subs)})</h2>
          <table><tr><th>دانش‌آموز</th><th>متن پاسخ</th><th>فایل</th><th>ارزیابی</th><th>زمان ارسال</th></tr>
          {rows or '<tr><td class="muted">هنوز پاسخی ثبت نشده است.</td></tr>'}</table></div>"""
    else:
        own_html = ""
        if own:
            own_html = (f'<p><span class="badge on">تحویل داده شده: {esc(own["submitted_at"])}</span></p>'
                        + (f'<p>ارزیابی دبیر: <b>{esc(own["grade"])}</b> {esc(own["comment"] or "")}</p>' if own["grade"] else '<p class="muted">هنوز ارزیابی نشده است.</p>'))
        body += f"""<form method="post" action="/homework/{hw["id"]}/submit" enctype="multipart/form-data" class="card">
          <h2 style="margin-top:0">ارسال پاسخ تکلیف</h2>{own_html}
          <label>متن پاسخ</label><textarea name="body_text" rows="4">{esc(own["body_text"] if own else "")}</textarea>
          <label>فایل ضمیمه (اختیاری)</label><input type="file" name="hw_file">
          <p><button class="btn">ارسال / به‌روزرسانی پاسخ</button></p></form>"""
    return layout(db, user, hw["title"], body, s)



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
                    cache_seconds=None, cache_private=False):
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
            _cache_scope = "private" if cache_private else "public"
            self.send_header("Cache-Control", "%s, max-age=%d" %
                             (_cache_scope, int(cache_seconds)))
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

    @property
    def tenant(self) -> dict:
        """School (tenant) resolved from the Host header for this request."""
        cached = getattr(self, "_tenant_cache", None)
        if cached is None:
            try:
                cached = resolve_tenant(self.db, self.headers.get("Host", ""))
            except Exception:
                cached = {"id": 1}
            self._tenant_cache = cached
        return cached

    def _is_https(self):
        """True when the request arrived over HTTPS (directly or via the
        Caddy proxy's X-Forwarded-Proto). Used for the Secure cookie flag:
        only set it when we know the browser actually used HTTPS, so
        plain-HTTP LAN installs keep working."""
        xfp = (self.headers.get("X-Forwarded-Proto") or "").lower()
        if xfp:
            return xfp == "https"
        try:
            public = urllib.parse.urlparse(
                self.db.get_settings().get("portal_public_url") or "")
            return public.scheme == "https" and \
                self.headers.get("Host", "") == public.netloc
        except Exception:
            return False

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
        _keys = []
        try:
            _tkey = (db.get_tenant_settings(self.tenant["id"])
                     .get("sync_bridge_key") or "").strip()
            if len(_tkey) == 64:
                _keys.append(_tkey)
        except Exception:
            pass
        _gkey = (db.get_settings().get("sync_bridge_key") or "").strip()
        if len(_gkey) == 64 and _gkey not in _keys:
            _keys.append(_gkey)
        if not _keys:
            return self.send_json({"ok": False}, 403)
        raw = self.read_body()
        if not raw or len(raw) > 2097152:
            return self.send_json({"ok": False}, 400)
        _mac = self.headers.get("X-Baci", "")
        key = next((k for k in _keys if hmac.compare_digest(bridge_mac(k, raw), _mac)), "")
        if not key:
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
            except Exception as _exc:
                traceback.print_exc()
                try:
                    self.db.log_event("error", "http",
                                      f"خطا در {self.command} {self.path}: {_exc}")
                except Exception:
                    pass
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
            except Exception as _exc:
                traceback.print_exc()
                try:
                    self.db.log_event("error", "http",
                                      f"خطا در {self.command} {self.path}: {_exc}")
                except Exception:
                    pass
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

        m = re.match(r"^/files/books/(\d+)/page/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            book = db.conn.execute("SELECT * FROM books WHERE id=?", (int(m.group(1)),)).fetchone()
            if not book or book["kind"] != "pdf":
                return self.send_html("یافت نشد", 404)

            # A document selected as a whiteboard background is visible to
            # the participants of that class. The direct library/download
            # permission below remains unchanged.
            _page_visible = book_visible_to(book, user, db)
            if not _page_visible:
                _boards = db.conn.execute(
                    "SELECT class_id FROM whiteboards WHERE background_book_id=?",
                    (book["id"],)).fetchall()
                for _board in _boards:
                    _board_cls = get_class(db, int(_board["class_id"]))
                    if can_enter_class(user, _board_cls):
                        _page_visible = True
                        break
            if not _page_visible:
                return self.send_html("یافت نشد", 404)

            full = os.path.join(UPLOADS_DIR, os.path.basename(book["stored_name"] or ""))
            if not os.path.isfile(full):
                return self.send_html("فایل روی سرور نیست", 404)
            png = _render_pdf_page(book, int(m.group(2)))
            if png and os.path.isfile(png):
                return self.stream_file(png, filename=f"page-{m.group(2)}.png",
                                        cache_seconds=86400, cache_private=True)
            return self.send_html(
                "نمایش PDF در حال حاضر ممکن نیست؛ نصب بودن poppler-utils روی سرور را بررسی کنید.",
                503,
            )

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
            return self.stream_file(full, filename=book["original_name"],
                                    cache_seconds=3600)

        m = re.match(r"^/recording-output/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if not rec or rec["status"] != "done" or not rec["output_path"] \
                    or not os.path.isfile(rec["output_path"]):
                return self.send_html("فایل خروجی یافت نشد", 404)
            return self.stream_file(rec["output_path"],
                                    filename=os.path.basename(rec["output_path"]))

        if path == "/":
            if self.current_user():
                return self.redirect("/dashboard")
            return self.send_html(landing_page(db, self.tenant["id"]))

        if path == "/login":
            if self.current_user():
                nxt = query.get("next", ["/dashboard"])[0]
                return self.redirect(nxt if nxt.startswith("/") else "/dashboard")
            return self.send_html(login_page(db, query, self.tenant["id"]))

        if path == "/logout":
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("session="):
                    db.delete_session(part[len("session="):])
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie",
                             "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                             + ("; Secure" if self._is_https() else ""))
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

        if path in ("/admin/settings", "/admin/users", "/admin/import",
                    "/admin/monitoring", "/admin/logs", "/admin/tenants"):
            user = self.require(path)
            if not user:
                return
            if user["role"] != "admin":
                return self.forbidden()
            if path in ("/admin/monitoring", "/admin/logs", "/admin/tenants") \
                    and not is_platform_admin(user):
                return self.forbidden()
            if path == "/admin/settings":
                return self.send_html(settings_page(db, user, query))
            if path == "/admin/users":
                return self.send_html(users_page(db, user, query))
            if path == "/admin/monitoring":
                return self.send_html(monitoring_page(db, user, query))
            if path == "/admin/logs":
                if (query.get("download") or [""])[0] == "1":
                    lvl = (query.get("level") or [""])[0]
                    q = (query.get("q") or [""])[0]
                    where, params = [], []
                    if lvl in ("info", "warning", "error", "critical"):
                        where.append("level=?"); params.append(lvl)
                    if q:
                        where.append("(message LIKE ? OR source LIKE ?)")
                        params += [f"%{q}%", f"%{q}%"]
                    sql = "SELECT * FROM system_logs"
                    if where:
                        sql += " WHERE " + " AND ".join(where)
                    sql += " ORDER BY id DESC LIMIT 5000"
                    try:
                        txt = "\n".join(
                            f"{r['id']} [{r['level']}] {r['source']} {r['created_at']} {r['message']}"
                            for r in db.conn.execute(sql, params).fetchall())
                    except Exception:
                        txt = ""
                    data = txt.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="portal-logs.txt"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self.send_html(logs_page(db, user, query))
            if path == "/admin/tenants":
                return self.send_html(tenants_page(db, user, query))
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

        if path == "/quizzes":
            user = self.require(path)
            if not user:
                return
            if not feature_enabled(user_settings(db, user), QUIZ_SETTING):
                return self.send_html(feature_disabled_page(db, user, "آزمون‌ها"))
            return self.send_html(quizzes_page(db, user, query))

        m = re.match(r"^/quizzes/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            if not feature_enabled(user_settings(db, user), QUIZ_SETTING):
                return self.send_html(feature_disabled_page(db, user, "آزمون‌ها"))
            quiz = get_quiz(db, int(m.group(1)))
            if not quiz or not quiz_visible_to(db, quiz, user):
                return self.forbidden()
            return self.send_html(quiz_detail_page(db, user, quiz, query))

        if path == "/homework":
            user = self.require(path)
            if not user:
                return
            if not feature_enabled(user_settings(db, user), HOMEWORK_SETTING):
                return self.send_html(feature_disabled_page(db, user, "تکالیف"))
            return self.send_html(homework_page(db, user, query))

        m = re.match(r"^/homework/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            if not feature_enabled(user_settings(db, user), HOMEWORK_SETTING):
                return self.send_html(feature_disabled_page(db, user, "تکالیف"))
            hw = get_homework(db, int(m.group(1)))
            if not hw or not homework_visible_to(db, hw, user):
                return self.forbidden()
            return self.send_html(homework_detail_page(db, user, hw, query))

        m = re.match(r"^/homework-files/(\d+)$", path)
        if m:
            user = self.require(path)
            if not user:
                return
            sub = db.conn.execute(
                "SELECT * FROM homework_submissions WHERE id=?", (int(m.group(1)),)).fetchone()
            hw = get_homework(db, sub["homework_id"]) if sub else None
            is_manager = bool(hw and user["role"] == "admin") or \
                bool(hw and hw["created_by"] == user["id"])
            if not sub or not hw or not (is_manager or sub["user_id"] == user["id"]):
                return self.forbidden()
            full = os.path.join(UPLOADS_DIR, os.path.basename(sub["stored_name"] or ""))
            if not sub["stored_name"] or not os.path.isfile(full):
                return self.forbidden()
            return self.stream_file(full, filename=sub["file_name"] or "homework-file")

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

        if path == "/api/admin/monitoring":
            user = self.require(path)
            if not user:
                return
            if user["role"] != "admin":
                return self.forbidden()
            return self.send_json(_monitoring_snapshot(db))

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
            cutoff = (_now().timestamp() - 90)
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
            bg_version, stroke_gen, max_seq, view_version = whiteboard_state(db, cls["id"])
            view = whiteboard_view(wb)

            # Delta protocol (classroom.js): no params = full snapshot;
            # with since_seq/bg_version/stroke_gen the server returns only
            # new strokes, or {"changed": false} when nothing changed.
            since_raw = query.get("since_seq", [None])[0]
            if since_raw is not None:
                try:
                    since_seq = int(since_raw)
                    client_bg = int(query.get("bg_version", [-1])[0])
                    client_gen = int(query.get("stroke_gen", [-1])[0])
                    client_vv = int(query.get("view_version", [view_version])[0])
                except (TypeError, ValueError):
                    since_seq, client_bg, client_gen, client_vv = None, -1, -1, view_version
                if since_seq is not None and client_bg == bg_version and client_gen == stroke_gen:
                    if since_seq >= max_seq:
                        if client_vv != view_version:
                            # Only the teacher's view (zoom/pan/page) moved.
                            return self.send_json({
                                "changed": True, "full": False, "strokes": [],
                                "last_seq": max_seq, "bg_version": bg_version,
                                "stroke_gen": stroke_gen, "view": view,
                                "view_version": view_version,
                            })
                        return self.send_json({
                            "changed": False, "last_seq": max_seq,
                            "bg_version": bg_version, "stroke_gen": stroke_gen,
                            "view": view, "view_version": view_version,
                        })
                    new_strokes = stroke_rows(db, cls["id"], since_seq=since_seq)
                    return self.send_json({
                        "changed": True, "full": False, "strokes": new_strokes,
                        "last_seq": max_seq, "bg_version": bg_version,
                        "stroke_gen": stroke_gen, "view": view,
                        "view_version": view_version,
                    })

            book = db.conn.execute("SELECT * FROM books WHERE id=?", (wb["background_book_id"],)).fetchone() if wb["background_book_id"] else None
            _bg_page = int(wb["bg_page"] or 1) if "bg_page" in wb.keys() else 1
            strokes = stroke_rows(db, cls["id"])
            return self.send_json({
                "changed": True, "full": True, "strokes": strokes,
                "last_seq": max_seq, "bg_version": bg_version,
                "stroke_gen": stroke_gen,
                "background_book_id": wb["background_book_id"],
                "background_html": book_background_html(db, book, _bg_page),
                "background_kind": (book["kind"] if book else None),
                "bg_pages": _pdf_page_count(book),
                "view": view, "view_version": view_version, "bg_page": _bg_page,
                "version": f"{bg_version}:{stroke_gen}:{max_seq}",
            })

        return self.send_html(layout(db, self.current_user(), "یافت نشد",
                                     '<div class="card"><h1>صفحه پیدا نشد</h1></div>'), 404)

    # -- POST -------------------------------------------------------------
    def route_post(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        db = self.db

        # CSRF defence-in-depth: browser POSTs must come from our own
        # origin. Machine endpoints (site bridge / sync token APIs) are
        # exempt — they authenticate with secrets, not cookies.
        if path != "/api/classroom-bridge" and not path.startswith("/api/sync"):
            _origin = self.headers.get("Origin", "")
            if _origin:
                _on = urllib.parse.urlparse(_origin).netloc
                _pub = urllib.parse.urlparse(
                    db.get_settings().get("portal_public_url") or "").netloc
                if _on and _on != self.headers.get("Host", "") and _on != _pub:
                    db.log_event("warning", "security",
                                 f"Origin نامعتبر برای POST {path}: {_origin}")
                    return self.send_html("<h1>403</h1><p>درخواست نامعتبر است.</p>", 403)

        if path == "/login":
            form = self.form_fields()
            user = db.get_user_by_username(form.get("username", ""))
            nxt = form.get("next") or "/dashboard"
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/dashboard"
            password = form.get("password", "")
            _ip = _client_ip(self)
            if _login_failures(db, form.get("username", ""), _ip) >= LOGIN_MAX_FAILURES:
                db.log_event("warning", "auth",
                             f"تلاش ورود مسدود (rate-limit): {form.get('username', '')} از {_ip}")
                return self.redirect("/login?err=" + urllib.parse.quote(
                    "تلاش‌های ناموفق زیاد بوده است؛ چند دقیقه دیگر تلاش کنید")
                    + f"&next={urllib.parse.quote(nxt)}")
            ok = bool(user and user["is_active"]
                      and verify_password(password, user["password_hash"]))
            if not ok and user and user["is_active"] and user["role"] == "student" \
                    and user["serial_proofs"]:
                sid = (user["site_id"] or "").split(":")[-1]
                if sid.isdigit():
                    _skeys = []
                    try:
                        _tk = db.get_tenant_settings(
                            tenant_of(user)).get("sync_bridge_key", "")
                        if _tk:
                            _skeys.append(_tk)
                    except Exception:
                        pass
                    _gk = db.get_settings().get("sync_bridge_key", "")
                    if _gk and _gk not in _skeys:
                        _skeys.append(_gk)
                    if any(verify_serial_proof(k, int(sid), password,
                                               user["serial_proofs"]) for k in _skeys):
                        ok = True
            _record_login(db, form.get("username", ""), _ip, ok)
            if ok:
                db.log_event("info", "auth", f"ورود موفق: {user['username']}", user["id"])
                token = db.create_session(user["id"])
                self.send_response(302)
                self.send_header("Location", nxt)
                self.send_header("Set-Cookie",
                                 f"session={token}; Path=/; HttpOnly; SameSite=Lax"
                                 + ("; Secure" if self._is_https() else "")
                                 + f"; Max-Age={12*3600}")
                self.end_headers()
                return
            db.log_event("warning", "auth",
                         f"ورود ناموفق: {form.get('username', '')} از {_ip}")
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
                _tid = self.tenant["id"] if is_platform_admin(user) else tenant_of(user)
                summary = run_site_sync(db, tenant_id=int(_tid or 1))
                msg = (f"همگام‌سازی انجام شد: {summary['classes']} کلاس، "
                       f"{summary['students']} دانش‌آموز، {summary['teachers']} دبیر، "
                       f"{summary['management']} مدیر، {summary['bot_tokens']} توکن بات، {summary['bot_groups']} گروه بات")
                db.log_event("warning" if summary.get("errors") else "info",
                             "site-sync", msg, user["id"])
                if summary.get("errors"):
                    msg += "؛ خطاها: " + " | ".join(summary["errors"])
                return self.redirect("/admin/settings?msg=" + urllib.parse.quote(msg))
            except Exception as exc:  # noqa: BLE001
                db.log_event("error", "site-sync", f"همگام‌سازی ناموفق: {exc}", user["id"])
                return self.redirect("/admin/settings?err=" + urllib.parse.quote(
                    f"همگام‌سازی ناموفق: {exc}"))

        if path == "/admin/settings":
            if user["role"] != "admin":
                return self.forbidden()
            form = self.form_fields()
            # colour fields come back as #rrggbb; keep them sane
            _scoped = {k: v for k, v in form.items() if k in TENANT_SCOPED_SETTING_KEYS}
            _infra = {k: v for k, v in form.items() if k not in TENANT_SCOPED_SETTING_KEYS}
            if _infra:
                db.set_settings(_infra)
            for _k, _v in _scoped.items():
                db.set_tenant_setting(tenant_of(user), _k, _v)
            db.log_event("info", "settings",
                         "تنظیمات پورتال ذخیره شد (مدرسه جاری)", user["id"])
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
            _tid = tenant_of(user)
            if is_platform_admin(user) and (form.get("tenant_id") or "").isdigit():
                _tid = int(form["tenant_id"])
            try:
                db.create_user(form.get("username", ""), form.get("password", ""),
                               form.get("role", "student"), form.get("full_name", ""),
                               form.get("student_code", ""), form.get("phone", ""),
                               form.get("class_label", ""), tenant_id=_tid)
                return self.redirect("/admin/users?msg=" + urllib.parse.quote("کاربر افزوده شد"))
            except Exception as exc:
                return self.redirect("/admin/users?err=" + urllib.parse.quote(f"خطا: {exc}"))

        m = re.match(r"^/admin/users/(\d+)/toggle$", path)
        if m:
            if user["role"] != "admin":
                return self.forbidden()
            if not is_platform_admin(user):
                _target = db.get_user(int(m.group(1)))
                if not _target or tenant_of(_target) != tenant_of(user):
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
                _tid = self.tenant["id"] if is_platform_admin(user) else tenant_of(user)
                stats = import_student_records(db, records, fields.get("default_class", ""),
                                               tenant_id=int(_tid or 1))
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
            _tid = self.tenant["id"] if is_platform_admin(user) else tenant_of(user)
            cur = db.execute(
                "INSERT INTO classes(title,slug,subject,grade,teacher_id,schedule_text,description,galene_group,created_at,tenant_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (title, slug, form.get("subject", ""), form.get("grade", ""), teacher_id,
                 form.get("schedule_text", ""), form.get("description", ""), galene_group, now_iso(), int(_tid or 1)))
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

        if path == "/admin/monitoring":
            if not is_platform_admin(user):
                return self.forbidden()
            form = self.form_fields()
            keep = {k: form[k] for k in
                    ("capacity_bandwidth_mbps", "capacity_viewer_mbps", "capacity_class_size")
                    if k in form}
            if keep:
                db.set_settings(keep)
                db.log_event("info", "monitoring",
                             f"فرضیات ظرفیت به‌روزرسانی شد: {keep}", user["id"])
            return self.redirect("/admin/monitoring?msg=" + urllib.parse.quote("فرضیات ظرفیت ذخیره شد"))

        if path == "/admin/tenants":
            if not is_platform_admin(user):
                return self.forbidden()
            form = self.form_fields()
            name = (form.get("name") or "").strip()
            if not name:
                return self.redirect("/admin/tenants?err=" + urllib.parse.quote("نام مدرسه الزامی است"))
            slug = slugify_ascii(form.get("slug") or name, "school")
            base_slug, n = slug, 1
            while db.conn.execute("SELECT 1 FROM tenants WHERE slug=?", (slug,)).fetchone():
                n += 1
                slug = f"{base_slug}-{n}"
            cur = db.execute(
                "INSERT INTO tenants(name,slug,domain,created_at) VALUES(?,?,?,?)",
                (name, slug, (form.get("domain") or "").strip(), now_iso()))
            tid = cur.lastrowid
            db.set_tenant_setting(tid, "sync_site_url", (form.get("sync_site_url") or "").strip())
            db.set_tenant_setting(tid, "sync_bridge_key", secrets.token_hex(32))
            _sa_user = (form.get("admin_username") or "").strip()
            _sa_pass = form.get("admin_password") or ""
            if _sa_user and _sa_pass and not db.get_user_by_username(_sa_user):
                db.create_user(_sa_user, _sa_pass, "admin",
                               form.get("admin_name", "") or "مدیر مدرسه",
                               tenant_id=tid)
            db.log_event("info", "tenant", f"مدرسه جدید ثبت شد: {name} ({slug})", user["id"])
            return self.redirect("/admin/tenants?msg=" + urllib.parse.quote("مدرسه جدید ثبت شد؛ کلید bridge آن در کارت مدرسه قابل مشاهده است"))

        if path == "/quizzes/create":
            if not feature_enabled(user_settings(db, user), QUIZ_SETTING):
                return self.forbidden()
            if user["role"] not in ("admin", "teacher"):
                return self.forbidden()
            form = self.form_fields()
            if not (form.get("title") or "").strip():
                return self.redirect("/quizzes?err=" + urllib.parse.quote("عنوان آزمون الزامی است"))
            cid = form.get("class_id") or None
            qid = create_quiz(db, title=form["title"], class_id=int(cid) if cid else None,
                              description=form.get("description", ""), created_by=user["id"],
                              tenant_id=tenant_of(user))
            db.log_event("info", "quiz", f"آزمون ساخته شد: {form['title']}", user["id"])
            return self.redirect(f"/quizzes/{qid}")

        m = re.match(r"^/quizzes/(\d+)/questions$", path)
        if m:
            if not feature_enabled(user_settings(db, user), QUIZ_SETTING):
                return self.forbidden()
            quiz = get_quiz(db, int(m.group(1)))
            if not quiz or not quiz_visible_to(db, quiz, user):
                return self.forbidden()
            if not (user["role"] == "admin" or quiz["created_by"] == user["id"]):
                return self.forbidden()
            form = self.form_fields()
            raw_opts = [form.get(f"opt{i}", "") for i in range(4)]
            opts = [o for o in raw_opts if o.strip()]
            try:
                correct = int(form.get("correct_index") or 0)
            except ValueError:
                correct = 0
            if correct < 0 or correct >= len(raw_opts) or not raw_opts[correct].strip():
                correct = 0
            correct = opts.index(raw_opts[correct].strip()) if raw_opts[correct].strip() in opts else 0
            if len(opts) >= 2 and (form.get("text") or "").strip():
                add_question(db, quiz["id"], text=form["text"], options=opts,
                             correct_index=correct, points=form.get("points", 1))
                db.log_event("info", "quiz", f"سؤال به آزمون «{quiz['title']}» افزوده شد", user["id"])
            return self.redirect(f"/quizzes/{quiz['id']}")

        m = re.match(r"^/quizzes/(\d+)/attempt$", path)
        if m:
            if not feature_enabled(user_settings(db, user), QUIZ_SETTING):
                return self.forbidden()
            quiz = get_quiz(db, int(m.group(1)))
            if not quiz or not quiz_visible_to(db, quiz, user):
                return self.forbidden()
            if user["role"] == "admin" or quiz["created_by"] == user["id"]:
                return self.redirect(f"/quizzes/{quiz['id']}")
            form = self.form_fields()
            answers = {}
            for k, v in form.items():
                if k.startswith("q_"):
                    try:
                        answers[int(k[2:])] = int(v)
                    except ValueError:
                        continue
            result = submit_attempt(db, quiz["id"], user["id"], answers)
            db.log_event("info", "quiz",
                         f"پاسخ آزمون «{quiz['title']}»: {result['score']}/{result['max_score']}", user["id"])
            msg = f"نتیجه آزمون: {result['score']} از {result['max_score']} ({result['percent']}٪)"
            return self.redirect(f"/quizzes/{quiz['id']}?msg=" + urllib.parse.quote(msg))

        if path == "/homework/create":
            if not feature_enabled(user_settings(db, user), HOMEWORK_SETTING):
                return self.forbidden()
            if user["role"] not in ("admin", "teacher"):
                return self.forbidden()
            form = self.form_fields()
            if not (form.get("title") or "").strip():
                return self.redirect("/homework?err=" + urllib.parse.quote("عنوان تکلیف الزامی است"))
            cid = form.get("class_id") or None
            hid = create_homework(db, title=form["title"], class_id=int(cid) if cid else None,
                                  description=form.get("description", ""),
                                  due_date=form.get("due_date", ""), created_by=user["id"],
                                  tenant_id=tenant_of(user))
            db.log_event("info", "homework", f"تکلیف تعریف شد: {form['title']}", user["id"])
            return self.redirect(f"/homework/{hid}")

        m = re.match(r"^/homework/(\d+)/submit$", path)
        if m:
            if not feature_enabled(user_settings(db, user), HOMEWORK_SETTING):
                return self.forbidden()
            hw = get_homework(db, int(m.group(1)))
            if not hw or not homework_visible_to(db, hw, user):
                return self.forbidden()
            body = self.read_body()
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
            orig_name, stored, size = "", "", 0
            f = files.get("hw_file")
            if f and f["data"]:
                ext = os.path.splitext(f["filename"].lower())[1]
                if ext not in BOOK_EXTS and ext not in (".docx", ".zip"):
                    return self.redirect(f"/homework/{hw['id']}?err=" + urllib.parse.quote("نوع فایل مجاز نیست (PDF/عکس/فیلم/متن)"))
                max_bytes = int(db.get_settings().get("max_upload_mb") or 200) * 1024 * 1024
                if len(f["data"]) > max_bytes:
                    return self.redirect(f"/homework/{hw['id']}?err=" + urllib.parse.quote("حجم فایل بیشتر از حد مجاز تنظیمات است"))
                os.makedirs(UPLOADS_DIR, exist_ok=True)
                stored = f"{secrets.token_hex(12)}{ext}"
                with open(os.path.join(UPLOADS_DIR, stored), "wb") as fh:
                    fh.write(f["data"])
                orig_name, size = f["filename"], len(f["data"])
            submit_homework(db, hw["id"], user["id"], body_text=fields.get("body_text", ""),
                            original_name=orig_name, stored_name=stored, file_size=size)
            db.log_event("info", "homework", f"پاسخ تکلیف «{hw['title']}» ارسال شد", user["id"])
            return self.redirect(f"/homework/{hw['id']}?msg=" + urllib.parse.quote("پاسخ تکلیف ثبت شد"))

        m = re.match(r"^/homework/(\d+)/grade/(\d+)$", path)
        if m:
            if not feature_enabled(user_settings(db, user), HOMEWORK_SETTING):
                return self.forbidden()
            hw = get_homework(db, int(m.group(1)))
            if not hw:
                return self.forbidden()
            if not (user["role"] == "admin" or hw["created_by"] == user["id"]):
                return self.forbidden()
            form = self.form_fields()
            grade_homework(db, int(m.group(2)), grade=form.get("grade", ""),
                           comment=form.get("comment", ""), graded_by=user["id"])
            db.log_event("info", "homework", f"تکلیف «{hw['title']}» ارزیابی شد", user["id"])
            return self.redirect(f"/homework/{hw['id']}")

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
            try:
                _period = max(0, min(12, int(fields.get("period") or 0)))
            except (TypeError, ValueError):
                _period = 0
            # Bank books (no class) are permanent; files bound to a class
            # are kept 14 days then auto-deleted from disk and class.
            _exp = ((_now() + timedelta(days=14)).isoformat(timespec="seconds")
                    if class_id else "")
            db.execute(
                "INSERT INTO books(title,subject,grade,author,description,kind,original_name,stored_name,size,class_id,uploaded_by,created_at,tenant_id,period,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fields.get("title") or f["filename"], fields.get("subject", ""), fields.get("grade", ""),
                 fields.get("author", ""), fields.get("description", ""), kind, f["filename"],
                 stored, len(f["data"]), int(class_id) if class_id else None, user["id"], now_iso(), tenant_of(user),
                 _period, _exp))
            return self.redirect("/books?msg=" + urllib.parse.quote("کتاب به بانک کتاب افزوده شد"))

        if path == "/books/delete":
            if user["role"] not in ("admin", "teacher"):
                return self.forbidden()
            form = self.form_fields()
            try:
                _bid = int(form.get("book_id") or 0)
            except (TypeError, ValueError):
                _bid = 0
            book = db.conn.execute("SELECT * FROM books WHERE id=?", (_bid,)).fetchone()
            if book and _delete_book(db, book):
                db.log_event("info", "books", f"فایل «{book['title']}» توسط {user['username']} حذف شد")
                return self.redirect("/books?msg=" + urllib.parse.quote("فایل حذف شد"))
            return self.redirect("/books?err=" + urllib.parse.quote("حذف فایل انجام نشد"))

        if path == "/recordings/queue":
            if user["role"] == "student":
                return self.forbidden()
            form = self.form_fields()
            class_id = form.get("class_id") or None
            queue_recording(db, title=form.get("title", "ضبط کلاس"),
                            source_path=form.get("source_path", ""),
                            class_id=int(class_id) if class_id else None, created_by=user["id"],
                            settings=user_settings(db, user))
            db.log_event("info", "recording",
                         f"ضبط به صف رندر افزوده شد: {form.get('title', '')}", user["id"])
            return self.redirect("/recordings?msg=" + urllib.parse.quote("ضبط به صف رندر با تأخیر افزوده شد"))

        if path == "/recordings/scan":
            if user["role"] != "admin":
                return self.forbidden()
            root = os.environ.get("GALENE_RECORDINGS_DIR", os.path.join(BASE_DIR, "galene", "recordings"))
            from portal.session_recordings import scan_recordings
            result = scan_recordings(db, root, created_by=user["id"],
                                     settings=user_settings(db, user))
            db.log_event("info", "recording",
                         f"اسکن ضبط‌ها: {result['jobs']} جلسه/فایل جدید ({result['files']} فایل)", user["id"])
            return self.redirect("/recordings?msg=" + urllib.parse.quote(
                f"{result['jobs']} ضبط جدید ({result['files']} فایل) به صف رندر (با تأخیر) افزوده شد؛ "
                "در حالت Mux هر جلسه یک MP4 واحد می‌شود"))

        m = re.match(r"^/recordings/(\d+)/cancel$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if not rec or rec["status"] not in ("scheduled", "rendering"):
                return self.redirect("/recordings?err=" + urllib.parse.quote(
                    "این ضبط در صف یا رندر نیست و قابل لغو نیست"))
            if not can_manage_recording(db, user, rec):
                return self.forbidden()
            # Mark cancelled first: the worker polls this flag and terminates
            # its ffmpeg process instead of publishing a late 'done' result.
            cancelled = db.execute(
                "UPDATE recordings SET status='cancelled', finished_at=? "
                "WHERE id=? AND status IN ('scheduled','rendering')",
                (now_iso(), rec["id"]),
            )
            if cancelled.rowcount != 1:
                return self.redirect("/recordings?err=" + urllib.parse.quote(
                    "وضعیت ضبط تغییر کرد؛ دوباره صفحه را باز کنید"))
            # Re-read after claiming cancellation so a just-started ffmpeg
            # output path is included in this cleanup as well.
            rec = db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (rec["id"],)).fetchone() or rec
            removed = cleanup_recording_sources(db, rec, include_output=True)
            # Keep the row as an audit entry, but remove all path references
            # so it cannot protect/delete the wrong files on a later job.
            db.execute(
                "UPDATE recordings SET source_path='', tracks_json='[]', output_path='', "
                "started_at='', finished_at=?, log=? WHERE id=? AND status='cancelled'",
                (now_iso(),
                 ((rec["log"] or "") + "\nلغو توسط کاربر؛ پروسه متوقف و فایل‌های مرتبط حذف شدند")[-4000:],
                 rec["id"]),
            )
            db.log_event("info", "recording",
                         f"لغو ضبط و حذف فایل‌های مرتبط: {rec['title']} ({len(removed)} فایل)",
                         user["id"])
            return self.redirect("/recordings?msg=" + urllib.parse.quote(
                f"ضبط لغو شد؛ پروسه رندر متوقف و {len(removed)} فایل مرتبط حذف گردید"))

        m = re.match(r"^/recordings/(\d+)/rerender$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if not rec or rec["status"] == "rendering":
                return self.redirect("/recordings?err=" + urllib.parse.quote("بازرندر ممکن نیست"))
            if not can_manage_recording(db, user, rec):
                return self.forbidden()
            s = user_settings(db, user)
            mode = s.get("recording_render_mode") or "copy"
            from portal.session_recordings import (
                RECORDING_EXTS, existing_tracks, group_session_files,
            )
            tracks = [t for t in existing_tracks(rec["tracks_json"] or "")
                      if os.path.isfile(t)]
            if not tracks and rec["source_path"] and os.path.isfile(rec["source_path"]):
                tracks = [rec["source_path"]]
            # Successful renders deliberately delete raw sources.  The
            # completed MP4 remains a valid input for «بازرندر» instead of
            # leaving a scheduled job with no input file.
            if not tracks and rec["output_path"] and os.path.isfile(rec["output_path"]):
                tracks = [rec["output_path"]]
            # In mux mode, re-discover all raw tracks of the same session on
            # disk so an old single-track WebM job becomes a full-session MP4.
            scan_source = rec["source_path"] or (tracks[0] if tracks else "")
            if mode == "mux" and scan_source \
                    and os.path.splitext(scan_source.lower())[1] != ".mp4":
                folder = os.path.dirname(scan_source)
                try:
                    candidates = [os.path.join(folder, fn) for fn in os.listdir(folder)
                                  if os.path.splitext(fn.lower())[1] in RECORDING_EXTS]
                    gap = int(s.get("recording_session_gap_minutes") or 15)
                    for sess in group_session_files(candidates, gap):
                        if any(t["path"] == scan_source for t in sess):
                            found = [t["path"] for t in sess]
                            if len(found) >= len(tracks):
                                tracks = found
                            break
                except OSError:
                    pass
            if not tracks:
                return self.redirect("/recordings?err=" + urllib.parse.quote(
                    "منبع این ضبط دیگر روی سرور نیست؛ ابتدا فایل ضبط را به صف اضافه کنید"))
            # Keep the previous MP4 in metadata for complete cancel/delete
            # cleanup, while the worker excludes it from the actual track
            # list whenever raw inputs are available.
            track_metadata = list(tracks)
            if rec["output_path"] and os.path.isfile(rec["output_path"]) \
                    and os.path.abspath(rec["output_path"]) not in {
                        os.path.abspath(t) for t in track_metadata}:
                track_metadata.append(rec["output_path"])
            db.execute(
                "UPDATE recordings SET status='scheduled', scheduled_at=?, started_at='', "
                "finished_at='', render_mode=?, source_path=?, tracks_json=?, log=? WHERE id=?",
                (now_iso(), mode, tracks[0],
                 json.dumps(track_metadata, ensure_ascii=False),
                 f"بازرندر با تنظیم فعلی ({mode})", rec["id"]),
            )
            db.log_event("info", "recording",
                         f"بازرندر ضبط با حالت {mode}: {rec['title']}", user["id"])
            return self.redirect("/recordings?msg=" + urllib.parse.quote(
                f"ضبط دوباره با حالت «{mode}» به صف رندر فوری رفت"))

        m = re.match(r"^/recordings/(\d+)/delete$", path)
        if m:
            if user["role"] == "student":
                return self.forbidden()
            rec = db.conn.execute("SELECT * FROM recordings WHERE id=?", (int(m.group(1)),)).fetchone()
            if rec and rec["status"] != "rendering":
                if not can_manage_recording(db, user, rec):
                    return self.forbidden()
                # Remove the rendered MP4 as well as any remaining raw or
                # partial files before removing the audit row.  In particular,
                # do not merely clear output_path and leave the bytes on disk.
                removed = cleanup_recording_sources(db, rec, include_output=True)
                db.execute("DELETE FROM recordings WHERE id=?", (rec["id"],))
                db.log_event("info", "recording",
                             f"فیلم و فایل‌های مرتبط حذف شد: {rec['title']} ({len(removed)} فایل)",
                             user["id"])
                return self.redirect("/recordings?msg=" + urllib.parse.quote(
                    f"فیلم رندرشده و {len(removed)} فایل مرتبط از سرور حذف شد"))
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
            bridge_ok = send_attendance_report(db, cls, date_str, user_settings(db, user))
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
                "group": galene_slug_for(cls),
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
                prepare_class_recording(db, get_class(db, cls["id"]))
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
                prepare_class_recording(db, get_class(db, cls["id"]))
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
            _per = int(cls["live_period"] or 0) if "live_period" in cls.keys() else 0
            _exp = (_now() + timedelta(days=14)).isoformat(timespec="seconds")
            cur = db.execute(
                "INSERT INTO books(title,subject,grade,author,description,kind,original_name,stored_name,size,class_id,uploaded_by,created_at,tenant_id,period,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f["filename"], cls["subject"], cls["grade"], "", "", kind, f["filename"],
                 stored, len(f["data"]), cls["id"], user["id"], now_iso(), tenant_of(cls),
                 _per, _exp))
            book_id = cur.lastrowid
            ensure_whiteboard(db, cls["id"])
            db.execute("UPDATE whiteboards SET background_book_id=?, background_version=background_version+1, bg_page=1, view_json='', view_version=view_version+1, "
                       "updated_at=?, updated_by=? WHERE class_id=?",
                       (book_id, now_iso(), user["id"], cls["id"]))
            return self.send_json({"ok": True, "book_id": book_id, "title": f["filename"], "kind": kind})

        m = re.match(r"^/api/classes/(\d+)/whiteboard/view$", path)
        if m:
            # v12: the teacher's zoom/pan/PDF-page is shared so students
            # see exactly what the teacher sees on the board.
            cls = get_class(db, int(m.group(1)))
            if not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            try:
                payload = json.loads(self.read_body().decode("utf-8") or "{}")
            except Exception:
                payload = {}

            def _f(key, lo, hi, default):
                try:
                    v = float(payload.get(key))
                except (TypeError, ValueError):
                    return default
                return max(lo, min(hi, v))

            _wbrow = db.conn.execute(
                "SELECT background_book_id FROM whiteboards WHERE class_id=?",
                (cls["id"],)).fetchone()
            _pages = None
            if _wbrow and _wbrow["background_book_id"]:
                _bk = db.conn.execute(
                    "SELECT * FROM books WHERE id=?",
                    (_wbrow["background_book_id"],)).fetchone()
                _pages = _pdf_page_count(_bk)
            try:
                _page = max(1, min(10000, int(payload.get("page") or 1)))
            except (TypeError, ValueError):
                _page = 1
            if _pages:
                _page = max(1, min(_pages, _page))
            _space = str(payload.get("space") or "legacy")
            if _space not in ("legacy", "baci-board-16x9-v1"):
                _space = "legacy"
            view = {
                "space": _space,
                "s": _f("s", 0.5, 4.0, 1.0),
                "txr": _f("txr", -3.0, 3.0, 0.0),
                "tyr": _f("tyr", -3.0, 3.0, 0.0),
                "page": _page,
                "ts": int(time.time()),
            }
            ensure_whiteboard(db, cls["id"])
            db.execute(
                "UPDATE whiteboards SET view_json=?, view_version=view_version+1, "
                "bg_page=?, updated_at=?, updated_by=? WHERE class_id=?",
                (json.dumps(view), view["page"], now_iso(), user["id"], cls["id"]))
            _vv = db.conn.execute(
                "SELECT view_version FROM whiteboards WHERE class_id=?",
                (cls["id"],)).fetchone()
            return self.send_json({"ok": True, "view": view,
                                   "view_version": int(_vv["view_version"] or 0) if _vv else 0})

        m = re.match(r"^/api/classes/(\d+)/books/(\d+)/delete$", path)
        if m:
            # v15: managers can delete files uploaded to this class period
            # (bank books stay deletable from the books admin page only).
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            book = db.conn.execute(
                "SELECT * FROM books WHERE id=?", (int(m.group(2)),)).fetchone()
            if not book or book["class_id"] != cls["id"]:
                return self.send_json({"error": "notfound"}, 404)
            _delete_book(db, book)
            return self.send_json({"ok": True})

        m = re.match(r"^/api/classes/(\d+)/access$", path)
        if m:
            # v14: class-wide switches + per-user grants, manager only.
            # Enforcement is client-side (Galene relays media/chat); the
            # stored state here is the source of truth on every reload.
            cls = get_class(db, int(m.group(1)))
            if not cls or not can_manage_class(user, cls):
                return self.send_json({"error": "forbidden"}, 403)
            try:
                payload = json.loads(self.read_body().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            key = str(payload.get("key") or "")
            col = ACC_COLS.get(key)
            if not col:
                return self.send_json({"error": "key"}, 400)
            value = 1 if payload.get("value") else 0
            if payload.get("scope") == "user":
                target = db.get_user_by_username(str(payload.get("username") or ""))
                if not target:
                    return self.send_json({"error": "user"}, 404)
                db.execute(
                    f"INSERT INTO class_user_access(class_id,user_id,{col}) VALUES(?,?,?) "
                    f"ON CONFLICT(class_id,user_id) DO UPDATE SET {col}=excluded.{col}",
                    (cls["id"], target["id"], value))
                return self.send_json({
                    "ok": True, "username": target["username"],
                    "access": _user_access_row(db, cls["id"], target["id"])})
            db.execute(f"UPDATE classes SET acc_{col}=? WHERE id=?",
                       (value, cls["id"]))
            fresh = db.conn.execute(
                "SELECT * FROM classes WHERE id=?", (cls["id"],)).fetchone()
            return self.send_json({"ok": True,
                                   "global": _class_access_global(fresh)})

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
                db.execute("UPDATE whiteboards SET background_book_id=?, background_version=background_version+1, bg_page=1, view_json='', view_version=view_version+1, "
                           "updated_at=?, updated_by=? WHERE class_id=?",
                           (book["id"], now_iso(), user["id"], cls["id"]))
            else:
                db.execute("UPDATE whiteboards SET background_book_id=NULL, background_version=background_version+1, bg_page=1, view_json='', view_version=view_version+1, "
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

    try:
        _log_path = os.environ.get("PORTAL_LOG_FILE",
                                   os.path.join(BASE_DIR, "data", "portal.log"))
        os.makedirs(os.path.dirname(os.path.abspath(_log_path)), exist_ok=True)
        _handler = logging.handlers.RotatingFileHandler(
            _log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _root = logging.getLogger()
        _root.setLevel(logging.INFO)
        if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in _root.handlers):
            _root.addHandler(_handler)
    except Exception:
        pass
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
    try:
        purge_expired_books(DB_INSTANCE)
    except Exception:
        traceback.print_exc()

    def _book_expiry_loop():
        while True:
            time.sleep(3600)
            try:
                purge_expired_books(DB_INSTANCE)
            except Exception:
                traceback.print_exc()

    threading.Thread(target=_book_expiry_loop, daemon=True).start()
    print(f"School portal listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        DB_INSTANCE.log_event("info", "server",
                              f"پورتال راه‌اندازی شد روی {args.host}:{args.port}")
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
