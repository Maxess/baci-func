"""Pull-sync from the school site (Baci PHP + classroom plugin).

The school site is the system of record for people (students,
teachers, management), classes and bot configuration; the portal is
the runtime for live classes. This module pulls those entities from
the site's classroom-sync API and upserts them into the portal DB:

    GET {site}/api/classroom-sync/teachers      -> {"teachers": [...]}
    GET {site}/api/classroom-sync/management    -> {"management": [...]}
    GET {site}/api/classroom-sync/classes       -> {"classes": [...]}
    GET {site}/api/classroom-sync/students      -> {"students": [...]}
    GET {site}/api/classroom-sync/bot-settings  -> {"settings": {...}}

Auth: ``X-Sync-Token`` header (or ``Authorization: Bearer``), the same
token configured on both sides. Field names mirror the Baci schema:
students (national_id, student_code, first_name, last_name, phone,
class_name, grade_level, status), teachers (national_id,
personnel_code, full_name, mobile, status), admins (username, name,
mobile, status), classes (name, grade, academic_year, teacher_name),
bot settings ({platform}_bot_token, telegram_api_base).

Sync is upsert-only: nothing is deleted. Existing portal users keep
their passwords (site passwords are never copied); accounts created
by sync get an unusable random password until an admin sets one.
Galene groups are (re)generated for synced classes.
"""
from __future__ import annotations

import json
import secrets
import urllib.request
import urllib.error

from portal.db import hash_password, now_iso
from portal.galene_sync import sync_class_to_galene

BOT_SETTING_MAP = {
    "bale_bot_token": "bot_bale_token",
    "telegram_bot_token": "bot_telegram_token",
    "rubika_bot_token": "bot_rubika_token",
    "telegram_api_base": "telegram_api_base",
    "bot_attendance_template": "bot_attendance_template",
}


class SiteSyncError(RuntimeError):
    pass


def fetch_json(url, token, timeout=30):
    req = urllib.request.Request(url, method="GET")
    req.add_header("X-Sync-Token", token or "")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise SiteSyncError(f"HTTP {exc.code} ← {url} ({detail})") from exc
    except Exception as exc:  # noqa: BLE001
        raise SiteSyncError(f"{url}: {exc}") from exc


def _rows(payload, key):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get(key), list):
        return payload[key]
    return []


def _slugify(text, fallback):
    out = []
    for ch in (text or "").lower():
        if ch.isascii() and (ch.isalnum() or ch in "-_"):
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    slug = "".join(out).strip("-")[:40]
    return slug or fallback


def _full_name(row):
    for k in ("full_name", "name"):
        v = (row.get(k) or "").strip()
        if v:
            return v
    return f"{(row.get('first_name') or '').strip()} {(row.get('last_name') or '').strip()}".strip()


def _active(row):
    return 0 if str(row.get("status", 1)) in ("0", "inactive", "disabled", "False") else 1


def _find_user(db, site_id, national_id, code, phone):
    for sql, val in (
        ("SELECT * FROM users WHERE site_id=?", site_id),
        ("SELECT * FROM users WHERE national_id=?", national_id),
        ("SELECT * FROM users WHERE student_code=?", code),
        ("SELECT * FROM users WHERE phone=?", phone),
    ):
        if val:
            row = db.conn.execute(sql, (str(val),)).fetchone()
            if row:
                return row
    return None


def _unique_username(db, base, exclude_id=None):
    base = (base or "user").strip() or "user"
    i = 1
    while True:
        cand = base if i == 1 else f"{base}{i}"
        row = db.conn.execute("SELECT id FROM users WHERE username=?", (cand,)).fetchone()
        if not row or row["id"] == exclude_id:
            return cand
        i += 1


def _upsert_user(db, role, site_id, national_id, code, phone, full_name, username_base, active):
    existing = _find_user(db, site_id, national_id, code, phone)
    if existing:
        db.execute(
            "UPDATE users SET role=?, full_name=?, phone=?, national_id=?, site_id=?, "
            "student_code=CASE WHEN ?='' THEN student_code ELSE ? END, is_active=? WHERE id=?",
            (role, full_name or existing["full_name"], phone or existing["phone"],
             national_id or existing["national_id"], site_id or existing["site_id"],
             code or "", code or "", active, existing["id"]))
        return db.conn.execute("SELECT * FROM users WHERE id=?", (existing["id"],)).fetchone()
    username = _unique_username(db, username_base or national_id or code or phone or role)
    db.execute(
        "INSERT INTO users(username,password_hash,role,full_name,student_code,phone,"
        "national_id,site_id,is_active,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (username, hash_password(secrets.token_urlsafe(32)), role, full_name,
         code or "", phone or "", national_id or "", site_id or "", active, now_iso()))
    return db.conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


def _upsert_class(db, row, teacher_by_name):
    site_id = int(row.get("id") or 0)
    name = (row.get("name") or row.get("title") or "").strip()
    if not name:
        return None
    grade = (row.get("grade") or row.get("grade_level") or "").strip()
    cls = None
    if site_id:
        cls = db.conn.execute("SELECT * FROM classes WHERE site_id=?", (site_id,)).fetchone()
    if not cls:
        cls = db.conn.execute(
            "SELECT * FROM classes WHERE title=? AND grade=?", (name, grade)).fetchone()
    if not cls:
        cls = db.conn.execute("SELECT * FROM classes WHERE title=?", (name,)).fetchone()
    teacher_id = None
    tref = row.get("teacher_site_id") or row.get("teacher_id")
    if tref:
        t = db.conn.execute("SELECT id FROM users WHERE site_id=?",
                            (f"teachers:{tref}",)).fetchone()
        if t:
            teacher_id = t["id"]
    if not teacher_id and (row.get("teacher_name") or "").strip():
        teacher_id = teacher_by_name.get(row["teacher_name"].strip())
    if cls:
        db.execute(
            "UPDATE classes SET title=?, grade=?, "
            "teacher_id=COALESCE(?, teacher_id), site_id=CASE WHEN ?!=0 THEN ? ELSE site_id END "
            "WHERE id=?",
            (name, grade or cls["grade"], teacher_id, site_id, site_id, cls["id"]))
        cid = cls["id"]
    else:
        slug_base = _slugify(f"{grade} {name}", f"class{site_id or ''}")
        slug, i = slug_base, 2
        while db.conn.execute("SELECT id FROM classes WHERE slug=?", (slug,)).fetchone():
            slug = f"{slug_base}-{i}"
            i += 1
        cur = db.execute(
            "INSERT INTO classes(title,slug,subject,grade,teacher_id,galene_group,site_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (name, slug, row.get("subject", "") or "", grade, teacher_id, slug,
             site_id, now_iso()))
        cid = cur.lastrowid
    fresh = db.conn.execute("SELECT * FROM classes WHERE id=?", (cid,)).fetchone()
    try:
        sync_class_to_galene(db, fresh)
    except Exception:
        pass
    return fresh


def _sync_bot_settings(db, payload):
    data = payload.get("settings") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        data = payload if isinstance(payload, dict) else {}
    applied = []
    for site_key, portal_key in BOT_SETTING_MAP.items():
        v = data.get(site_key)
        if v is None:
            continue
        v = str(v).strip()
        if not v:
            continue  # never wipe a configured portal token with an empty site value
        db.set_setting(portal_key, v)
        applied.append(portal_key)
    return applied


def _summary_text(s):
    return (f"کلاس: {s['classes']}، دانش‌آموز: {s['students']}، دبیر: {s['teachers']}، "
            f"مدیر: {s['management']}، تنظیم بات: {s['bot_settings']}")


def run_site_sync(db) -> dict:
    """Pull teachers/management/classes/students (+ bot settings) from
    the school site and upsert them. Returns a summary dict."""
    settings = db.get_settings()
    base = (settings.get("sync_site_url") or "").strip().rstrip("/")
    token = (settings.get("sync_api_token") or "").strip()
    if not base:
        raise SiteSyncError("آدرس سایت مدرسه در تنظیمات وارد نشده است")
    if not token:
        raise SiteSyncError("توکن همگام‌سازی در تنظیمات وارد نشده است")
    summary = {"teachers": 0, "management": 0, "classes": 0, "students": 0,
               "bot_settings": 0, "memberships": 0}
    errors = []

    def pull(suffix, key):
        try:
            return _rows(fetch_json(base + suffix, token), key)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            return []

    teacher_by_name = {}
    for row in pull("/api/classroom-sync/teachers", "teachers"):
        try:
            u = _upsert_user(
                db, "teacher",
                f"teachers:{row.get('id')}" if row.get("id") else "",
                (row.get("national_id") or "").strip(),
                (row.get("personnel_code") or "").strip(),
                (row.get("mobile") or row.get("phone") or "").strip(),
                _full_name(row),
                (row.get("personnel_code") or row.get("national_id")
                 or row.get("mobile") or "").strip(),
                _active(row))
            if u:
                summary["teachers"] += 1
                if u["full_name"]:
                    teacher_by_name[u["full_name"]] = u["id"]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"دبیر: {exc}")

    for row in pull("/api/classroom-sync/management", "management"):
        try:
            u = _upsert_user(
                db, "admin",
                f"admins:{row.get('id')}" if row.get("id") else "",
                (row.get("national_id") or "").strip(), "",
                (row.get("mobile") or row.get("phone") or "").strip(),
                _full_name(row),
                (row.get("username") or "").strip(),
                _active(row))
            if u:
                summary["management"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"مدیر: {exc}")

    classes_by_ref = {}
    for row in pull("/api/classroom-sync/classes", "classes"):
        try:
            cls = _upsert_class(db, row, teacher_by_name)
            if cls:
                summary["classes"] += 1
                if cls["site_id"]:
                    classes_by_ref[str(cls["site_id"])] = cls
                classes_by_ref["name:" + cls["title"]] = cls
                if cls["grade"]:
                    classes_by_ref[f"grade:{cls['grade']}|{cls['title']}"] = cls
        except Exception as exc:  # noqa: BLE001
            errors.append(f"کلاس: {exc}")

    for row in pull("/api/classroom-sync/students", "students"):
        try:
            u = _upsert_user(
                db, "student",
                f"students:{row.get('id')}" if row.get("id") else "",
                (row.get("national_id") or "").strip(),
                (row.get("student_code") or "").strip(),
                (row.get("phone") or row.get("mobile") or "").strip(),
                _full_name(row),
                (row.get("student_code") or row.get("national_id")
                 or row.get("username") or "").strip(),
                _active(row))
            if not u:
                continue
            summary["students"] += 1
            cls = None
            ref = str(row.get("class_id") or row.get("site_class_id") or "")
            if ref:
                cls = classes_by_ref.get(ref)
            cname = (row.get("class_name") or "").strip()
            if not cls and cname:
                cls = classes_by_ref.get("name:" + cname)
            if not cls and cname and (row.get("grade_level") or "").strip():
                cls = classes_by_ref.get(
                    f"grade:{row['grade_level'].strip()}|{cname}")
            if cls:
                db.execute("DELETE FROM class_members WHERE user_id=?", (u["id"],))
                db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                           (cls["id"], u["id"]))
                summary["memberships"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"دانش‌آموز: {exc}")

    if settings.get("sync_bot_from_site") == "1":
        try:
            applied = _sync_bot_settings(
                db, fetch_json(base + "/api/classroom-sync/bot-settings", token))
            summary["bot_settings"] = len(applied)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"تنظیمات بات: {exc}")

    summary["errors"] = errors[:5]
    db.set_setting("sync_last_run", now_iso())
    db.set_setting("sync_last_result", _summary_text(summary)
                   + (("؛ خطا: " + " | ".join(summary["errors"]))
                      if summary["errors"] else ""))
    return summary
