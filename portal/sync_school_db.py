"""Sync students/classes from an existing school database (SQLite).

The portal's own DB is the runtime DB. If your school information system
already has a SQLite database, point this tool at it and it will upsert
students (as portal users) and classes, and enrol students in classes.

Expected source schema (flexible — common column names are auto-detected):

    students(id, full_name|name, student_code|national_code, class|class_name,
             grade, phone|mobile, username, password)
    classes(id|class_name, title|name, teacher_id|teacher, grade, subject)

Example:
    python3 -m portal.sync_school_db --source /var/school/school.db \
        --target data/portal.db

For MySQL/Postgres school systems, dump the two tables to SQLite/CSV first
(or use the Excel import in the admin panel — see README).
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from portal.db import DB  # noqa: E402


def _pick(row, *names):
    keys = {k.lower(): k for k in row.keys()}
    for n in names:
        if n.lower() in keys:
            v = row[keys[n.lower()]]
            return "" if v is None else str(v)
    return ""


def slugify(text: str, fallback: str) -> str:
    slug = re.sub(r"[^\w\-]+", "-", (text or "").strip(), flags=re.UNICODE).strip("-")
    slug = re.sub(r"-+", "-", slug).lower()
    return slug or fallback


def sync(source_path: str, target: DB) -> dict:
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    stats = {"users_created": 0, "users_updated": 0, "classes_created": 0, "enrolled": 0}

    def table_rows(name):
        try:
            return src.execute(f'SELECT * FROM "{name}"').fetchall()
        except sqlite3.Error:
            return []

    # Classes first (students may reference them by class_label)
    class_by_label = {}
    for r in target.conn.execute("SELECT * FROM classes").fetchall():
        class_by_label[r["title"]] = r["id"]
        class_by_label[r["slug"]] = r["id"]
    for row in table_rows("classes"):
        title = _pick(row, "title", "name", "class_name", "class")
        if not title:
            continue
        slug = slugify(_pick(row, "slug") or title, f"class-{len(class_by_label)+1}")
        if title in class_by_label:
            continue
        cur = target.execute(
            "INSERT INTO classes(title,slug,subject,grade,galene_group) VALUES(?,?,?,?,?)",
            (title, slug, _pick(row, "subject"), _pick(row, "grade"), slug),
        )
        class_by_label[title] = cur.lastrowid
        class_by_label[slug] = cur.lastrowid
        stats["classes_created"] += 1

    for row in table_rows("students"):
        username = _pick(row, "username", "user") or _pick(row, "student_code", "national_code")
        if not username:
            continue
        full_name = _pick(row, "full_name", "name")
        code = _pick(row, "student_code", "national_code", "id")
        phone = _pick(row, "phone", "mobile")
        class_label = _pick(row, "class_name", "class", "class_label")
        existing = target.get_user_by_username(username)
        if existing:
            target.execute(
                "UPDATE users SET full_name=?, student_code=?, phone=?, class_label=? WHERE id=?",
                (full_name or existing["full_name"], code, phone, class_label, existing["id"]),
            )
            user_id = existing["id"]
            stats["users_updated"] += 1
        else:
            password = _pick(row, "password") or code or "123456"
            role = _pick(row, "role") or "student"
            if role not in ("admin", "teacher", "student"):
                role = "student"
            user_id = target.create_user(username, password, role, full_name,
                                         student_code=code, phone=phone,
                                         class_label=class_label)
            stats["users_created"] += 1
        if class_label and class_label in class_by_label:
            target.execute(
                "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                (class_by_label[class_label], user_id),
            )
            stats["enrolled"] += 1
    src.close()
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="Sync students/classes from school SQLite DB")
    ap.add_argument("--source", required=True, help="path to school SQLite database")
    ap.add_argument("--target", default=os.environ.get("PORTAL_DB", "data/portal.db"))
    args = ap.parse_args(argv)
    db = DB(args.target)
    stats = sync(args.source, db)
    db.close()
    print(stats)


if __name__ == "__main__":
    main()
