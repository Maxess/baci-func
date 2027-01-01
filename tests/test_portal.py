"""End-to-end tests for the school portal (stdlib unittest)."""
import http.client
import io
import json
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
import zipfile
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import portal.app as app  # noqa: E402
from portal.db import DB, today_str  # noqa: E402
from portal.excel_import import parse_xlsx, rows_to_dicts  # noqa: E402
from portal.galene_sync import (  # noqa: E402
    verify_jwt, get_or_create_secret, auth_keys_jwk, make_jwt, _b64url_decode,
)
from portal.recording_worker import (  # noqa: E402
    compute_scheduled_at, next_due_job, queue_recording, render_job,
)


def build_multipart(fields, files):
    boundary = "----portal-test-boundary"
    out = io.BytesIO()
    for name, value in fields.items():
        out.write(f"--{boundary}\r\n".encode())
        out.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, (filename, data, ctype) in files.items():
        out.write(f"--{boundary}\r\n".encode())
        out.write(f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode())
        out.write(f"Content-Type: {ctype}\r\n\r\n".encode())
        out.write(data + b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def make_minimal_xlsx():
    shared = (
        '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main" count="9" uniqueCount="9">'
        + "".join(
            f"<si><t>{t}</t></si>"
            for t in ["نام کاربری", "نام و نام خانوادگی", "کد دانش آموزی", "کلاس",
                      "xlsx.student", "دانش اکسلی", "777", "کلاس اکسل", "هفتم"]
        )
        + "</sst>"
    )
    # A1..A2 B1..B2 ... : row1 headers (shared 0-3), row2 data (shared 4-7 + grade not used)
    sheet = (
        '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
        '<c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c></row>'
        '<row r="2">'
        '<c r="A2" t="s"><v>4</v></c><c r="B2" t="s"><v>5</v></c>'
        '<c r="C2" t="s"><v>6</v></c><c r="D2" t="s"><v>7</v></c></row>'
        "</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def make_minimal_pdf():
    """Create a valid one-page PDF without PyMuPDF/reportlab test dependencies."""
    stream = b"BT /F1 18 Tf 30 250 Td (Poppler PDF test) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n"
        + stream + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj + b"\nendobj\n")
    xref_offset = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
        + str(xref_offset).encode("ascii") + b"\n%%EOF\n"
    )
    return bytes(output)


class Client:
    def __init__(self, port):
        self.port = port
        self.cookie = ""

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if self.cookie and "Cookie" not in hdrs:
            hdrs["Cookie"] = self.cookie
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        for key, value in resp.getheaders():
            if key.lower() == "set-cookie" and value.startswith("session="):
                self.cookie = value.split(";")[0]
        return resp.status, dict(resp.getheaders()), data

    def form(self, path, fields):
        body = urllib.parse.urlencode(fields).encode()
        return self.request("POST", path, body,
                            {"Content-Type": "application/x-www-form-urlencoded"})

    def login(self, username, password):
        return self.form("/login", {"username": username, "password": password,
                                    "next": "/dashboard"})


class PortalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "portal.db")
        self.uploads = os.path.join(self.tmp.name, "uploads")
        self.groups = os.path.join(self.tmp.name, "groups")
        app.DB = DB
        self.db = DB(self.db_path)
        app.DB_INSTANCE = self.db
        app.UPLOADS_DIR = self.uploads
        self.db.set_setting("galene_groups_dir", self.groups)
        self.db.set_setting("galene_base_url", "https://meet.example.org:8443")
        self.db.set_setting("portal_public_url", "https://portal.example.org")
        # Class-end tests must not depend on a real media service.  The
        # Galene control request itself is covered separately with a mock.
        stop_patcher = mock.patch.object(app, "stop_class_recording", return_value=True)
        self.stop_recording = stop_patcher.start()
        self.addCleanup(stop_patcher.stop)
        self.admin = Client(self.port)
        self.admin.login("admin", "admin123")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def create_class(self, title="ریاضی هفتم", teacher_role_user="teacher"):
        teacher = self.db.get_user_by_username(teacher_role_user)
        status, _h, _b = self.admin.form("/classes", {
            "title": title, "teacher_id": str(teacher["id"]), "subject": "ریاضی",
            "grade": "هفتم", "schedule_text": "شنبه ۸", "galene_group": ""})
        self.assertIn(status, (200, 302))
        cls = self.db.conn.execute(
            "SELECT * FROM classes WHERE title=?", (title,)).fetchone()
        self.assertIsNotNone(cls)
        return cls

    def test_landing_login_and_branding_settings(self):
        anon = Client(self.port)
        status, _h, body = anon.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("مدرسه من".encode("utf-8"), body)
        self.assertIn(b'<div class="layout public-layout">', body)
        login_status, _login_headers, login_body = anon.request("GET", "/login")
        self.assertEqual(login_status, 200)
        self.assertIn(b'<div class="layout public-layout">', login_body)

        status, headers, _b = self.admin.form("/admin/settings", {
            "school_name": "دبیرستان نمونه نور", "primary_color": "#15803d"})
        self.assertIn(status, (200, 302))
        anon2 = Client(self.port)
        _s, _h, body = anon2.request("GET", "/")
        self.assertIn("دبیرستان نمونه نور".encode("utf-8"), body)
        self.assertIn(b"#15803d", body)

        # student cannot open the admin panel
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, _b = student.request("GET", "/admin/settings")
        self.assertEqual(status, 403)

    def test_class_creation_syncs_galene_group(self):
        cls = self.create_class()
        path = os.path.join(self.groups, f"{cls['galene_group']}.json")
        self.assertTrue(os.path.isfile(path), "Galene group file was not written")
        definition = json.loads(open(path, encoding="utf-8").read())
        self.assertTrue(definition["allow-recording"])
        self.assertIn("authPortal", definition)
        self.assertIn("authKeys", definition)
        self.assertTrue(definition["authPortal"].endswith(f"/galene-auth/{cls['slug']}"))

    def test_csv_and_xlsx_import(self):
        csv_data = (
            "نام کاربری,نام,نام خانوادگی,کد دانش آموزی,کلاس,پایه,موبایل\n"
            "new.student,دانش,جدید,9001,فیزیک دهم,دهم,09120000000\n"
        ).encode("utf-8")
        body, ctype = build_multipart({}, {"students_file": ("students.csv", csv_data, "text/csv")})
        status, _h, _b = self.admin.request("POST", "/admin/import", body,
                                            {"Content-Type": ctype})
        self.assertIn(status, (200, 302))
        user = self.db.get_user_by_username("new.student")
        self.assertIsNotNone(user)
        cls = self.db.conn.execute(
            "SELECT * FROM classes WHERE title='فیزیک دهم'").fetchone()
        self.assertIsNotNone(cls)
        member = self.db.conn.execute(
            "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
            (cls["id"], user["id"])).fetchone()
        self.assertIsNotNone(member)
        # imported with default password = student code
        client = Client(self.port)
        status, _h, _b = client.login("new.student", "9001")
        self.assertIn(status, (200, 302))

        # .xlsx parser (stdlib zip/xml)
        rows = parse_xlsx(make_minimal_xlsx())
        records, _mapping = rows_to_dicts(rows)
        self.assertEqual(records[0]["username"], "xlsx.student")
        stats = app.import_student_records(self.db, records)
        self.assertEqual(stats["created"], 1)
        self.assertIsNotNone(self.db.get_user_by_username("xlsx.student"))

    def test_whiteboard_attendance_and_books(self):
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], student["id"]))
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        student_c = Client(self.port)
        student_c.login("student", "student123")

        # --- attendance heartbeat + presence
        status, _h, body = student_c.request("POST", f"/api/classes/{cls['id']}/heartbeat", b"{}",
                                             {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        att = self.db.conn.execute(
            "SELECT * FROM attendance WHERE class_id=? AND user_id=? AND date=?",
            (cls["id"], student["id"], today_str())).fetchone()
        self.assertIsNotNone(att)
        status, _h, body = teacher.request("GET", f"/api/classes/{cls['id']}/presence")
        presence = json.loads(body)
        mine = [m for m in presence["members"] if m["username"] == "student"]
        self.assertTrue(mine and mine[0]["online"])

        # --- book upload by teacher, then put on whiteboard
        pdf_bytes = b"%PDF-1.4 fake textbook"
        body, ctype = build_multipart(
            {"title": "کتاب ریاضی هفتم", "subject": "ریاضی", "grade": "هفتم",
             "class_id": str(cls["id"])},
            {"book_file": ("math7.pdf", pdf_bytes, "application/pdf")})
        status, _h, _b = teacher.request("POST", "/books/upload", body, {"Content-Type": ctype})
        self.assertIn(status, (200, 302))
        book = self.db.conn.execute("SELECT * FROM books ORDER BY id DESC").fetchone()
        self.assertIsNotNone(book)

        status, _h, body = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/background",
            json.dumps({"book_id": book["id"]}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)

        # student stroke must be rejected by default
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/stroke",
            json.dumps({"points": [[10, 10], [100, 100]]}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 403)

        # teacher stroke visible to student, background is the book PDF
        status, _h, _b = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/stroke",
            json.dumps({"color": "#dc2626", "width": 3,
                        "points": [[10, 10], [200, 150], [300, 200]]}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _h, body = student_c.request("GET", f"/api/classes/{cls['id']}/whiteboard")
        data = json.loads(body)
        self.assertEqual(len(data["strokes"]), 1)
        self.assertIn(f'data-book="{book["id"]}"', data["background_html"])
        self.assertIn("pdf-page-img", data["background_html"])

        # --- delta sync: unchanged -> changed:false; new stroke -> only it
        delta_url = (f"/api/classes/{cls['id']}/whiteboard?since_seq={data['last_seq']}"
                     f"&bg_version={data['bg_version']}&stroke_gen={data['stroke_gen']}")
        status, _h, body = student_c.request("GET", delta_url)
        delta = json.loads(body)
        self.assertFalse(delta["changed"])
        self.assertNotIn("strokes", delta)

        status, _h, body = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/stroke",
            json.dumps({"color": "#2563eb", "width": 2,
                        "points": [[400, 400], [500, 500]]}).encode(),
            {"Content-Type": "application/json"})
        second_seq = json.loads(body)["seq"]
        status, _h, body = student_c.request("GET", delta_url)
        delta = json.loads(body)
        self.assertTrue(delta["changed"])
        self.assertFalse(delta["full"])
        self.assertEqual(len(delta["strokes"]), 1)
        self.assertEqual(delta["strokes"][0]["seq"], second_seq)
        self.assertEqual(delta["strokes"][0]["points"], [[400, 400], [500, 500]])

    def test_board_erase_upload_and_student_views(self):
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], student["id"]))
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        student_c = Client(self.port)
        student_c.login("student", "student123")

        # teacher draws a stroke, then erases it stroke-by-stroke
        status, _h, body = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/stroke",
            json.dumps({"id": "t-erase-1", "color": "#dc2626", "width": 3,
                        "points": [[10, 10], [200, 150]]}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        seq = json.loads(body)["seq"]
        status, _h, body = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/erase",
            json.dumps({"seqs": [seq], "uids": ["t-erase-1"]}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _h, body = student_c.request("GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertEqual(json.loads(body)["strokes"], [])
        # tombstone: the same uid cannot resurrect the erased stroke
        teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/stroke",
            json.dumps({"id": "t-erase-1", "color": "#dc2626", "width": 3,
                        "points": [[10, 10], [200, 150]]}).encode(),
            {"Content-Type": "application/json"})
        status, _h, body = student_c.request("GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertEqual(json.loads(body)["strokes"], [])

        # direct file upload onto the board (image) sets the background
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        body, ctype = build_multipart({}, {"file": ("chart.png", png, "image/png")})
        status, _h, body = teacher.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/upload", body,
            {"Content-Type": ctype})
        self.assertEqual(status, 200)
        up = json.loads(body)
        self.assertTrue(up["ok"])
        status, _h, body = teacher.request("GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertIn(f"/files/books/{up['book_id']}", json.loads(body)["background_html"])

        # student views: no reports, no details detour
        status, _h, _b = student_c.request("GET", "/reports")
        self.assertIn(status, (302, 403))
        status, headers, _b = student_c.request("GET", f"/classes/{cls['id']}")
        self.assertEqual(status, 302)
        self.assertIn(f"/classroom/{cls['id']}",
                      headers.get("Location") or headers.get("location") or "")
        status, _h, body = student_c.request("GET", "/dashboard")
        self.assertNotIn("جزئیات", body.decode("utf-8"))

        # login page has no demo-accounts hint; landing is emoji-free
        anon = Client(self.port)
        status, _h, body = anon.request("GET", "/login")
        self.assertNotIn("حساب‌های نمونه", body.decode("utf-8"))
        status, _h, body = teacher.request("GET", "/dashboard")
        dash = body.decode("utf-8")
        self.assertIn('class="topnav"', dash)
        self.assertIn('class="bottomnav"', dash)
        status, _h, body = anon.request("GET", "/")
        text = body.decode("utf-8")
        self.assertIn("landing-hero", text)
        for emoji in ("🎥", "📚", "✅", "⏱"):
            self.assertNotIn(emoji, text)

    def test_recording_caption_meta(self):
        cls = self.create_class()
        self.db.set_setting("sync_bells", json.dumps(
            {"1": {"start": "07:30", "end": "08:15"},
             "2": {"start": "08:20", "end": "09:05"}}))
        rec = {"id": 7, "class_id": cls["id"], "title": "جلسه ریاضی",
               "created_at": "2026-09-23T08:35:00+04:30"}
        caption = app.recording_caption(self.db, rec)
        self.assertIn(cls["title"], caption)
        self.assertIn("2026/09/23", caption)
        self.assertIn("زنگ: 2", caption)
        teacher = self.db.get_user_by_username("teacher")
        self.assertIn(teacher["full_name"], caption)
        self.assertIn("دبیر:", caption)

    def test_file_streaming_range_and_concurrency(self):
        # --- Range streaming: only the requested slice is sent
        payload = bytes(range(256)) * 40  # ~10 KB patterned file
        os.makedirs(self.uploads, exist_ok=True)
        with open(os.path.join(self.uploads, "range.bin"), "wb") as fh:
            fh.write(payload)
        cur = self.db.execute(
            "INSERT INTO books(title,kind,original_name,stored_name,size) "
            "VALUES('range book','video','range.bin','range.bin',?)", (len(payload),))
        book_id = cur.lastrowid
        student = Client(self.port)
        student.login("student", "student123")
        status, headers, body = student.request(
            "GET", f"/files/books/{book_id}", None, {"Range": "bytes=100-199"})
        self.assertEqual(status, 206)
        self.assertEqual(body, payload[100:200])
        self.assertEqual(headers.get("Content-Range") or headers.get("content-range"),
                         f"bytes 100-199/{len(payload)}")
        status, _h, body = student.request("GET", f"/files/books/{book_id}")
        self.assertEqual(status, 200)
        self.assertEqual(body, payload)
        status, _h, _b = student.request(
            "GET", f"/files/books/{book_id}", None, {"Range": "bytes=999999-"})
        self.assertEqual(status, 416)

        # --- parallel portal requests (per-thread DB connections, no
        # global serialisation): heartbeats + presence polls at once
        from concurrent.futures import ThreadPoolExecutor
        cls = self.create_class()
        stu = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], stu["id"]))
        cookie = student.cookie

        def hit(_i):
            c = Client(self.port)
            c.cookie = cookie
            s1, _h, _b = c.request("POST", f"/api/classes/{cls['id']}/heartbeat", b"{}",
                                   {"Content-Type": "application/json"})
            s2, _h, b2 = c.request("GET", f"/api/classes/{cls['id']}/presence")
            return s1, s2, b"members" in b2

        with ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(hit, range(20)))
        self.assertTrue(all(r == (200, 200, True) for r in results))

    def test_galene_sso_token(self):
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], student["id"]))
        student_c = Client(self.port)
        student_c.login("student", "student123")

        # Direct hits on the media side bounce into the integrated
        # portal classroom (never into a Galene-branded page).
        status, headers, _b = student_c.request("GET", f"/galene-auth/{cls['slug']}")
        self.assertEqual(status, 302)
        location = headers.get("Location") or headers.get("location") or ""
        self.assertEqual(location, f"/classroom/{cls['id']}")

        # Students may only mint a token once the teacher opened the class.
        status, _h, body = student_c.request("POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 403)
        teacher0 = Client(self.port)
        teacher0.login("teacher", "teacher123")
        status, _h, _b = teacher0.request("POST", f"/api/classes/{cls['id']}/activate", b"")
        self.assertEqual(status, 200)

        # The classroom client mints its token from the portal API.
        status, _h, body = student_c.request("POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        payload = verify_jwt(get_or_create_secret(self.db), data["token"])
        self.assertEqual(payload["sub"], "student")
        self.assertEqual(payload["permissions"], ["present", "message"])
        self.assertIn(f"/group/{cls['slug']}/", payload["aud"])
        self.assertEqual(data["group"], cls["galene_group"])

        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        status, _h, body = teacher.request("POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 200)
        payload = verify_jwt(get_or_create_secret(self.db),
                             json.loads(body.decode("utf-8"))["token"])
        self.assertIn("record", payload["permissions"])
        self.assertIn("op", payload["permissions"])

        # a student of no class gets 403 for another class (both doors)
        other = self.create_class("تاریخ دهم")
        status, _h, _b = student_c.request("GET", f"/galene-auth/{other['slug']}")
        self.assertEqual(status, 403)
        status, _h, _b = student_c.request("POST", f"/api/classes/{other['id']}/galene-token", b"")
        self.assertEqual(status, 403)

    def test_galene_status_proxy(self):
        # The browser cannot fetch Galene's .status cross-origin (the
        # handler sends no CORS header), so the portal proxies it
        # same-origin and hands back the WebSocket endpoint.
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], student["id"]))
        student_c = Client(self.port)
        student_c.login("student", "student123")

        seen = {}

        class FakeResp:
            def read(self):
                # Simulate Galene behind Caddy reporting loopback.
                return (b'{"endpoint": "wss://127.0.0.1:8443/ws",'
                        b'"location": "https://127.0.0.1:8443/group/x/"}')

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(url, timeout=None):
            seen["url"] = url
            return FakeResp()

        with mock.patch("portal.app.urllib.request.urlopen", side_effect=fake_open):
            status, _h, body = student_c.request(
                "GET", f"/api/classes/{cls['id']}/galene-status")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        # Endpoint host is rewritten to the configured public base.
        self.assertEqual(data["endpoint"], "wss://meet.example.org:8443/ws")
        self.assertEqual(data["location"], "https://meet.example.org:8443/group/x/")
        self.assertIn(f"/group/{cls['galene_group']}/.status", seen["url"])

        other = self.create_class("تاریخ دهم")
        status, _h, _b = student_c.request("GET", f"/api/classes/{other['id']}/galene-status")
        self.assertEqual(status, 403)

    def test_jwt_key_lengths_match_galene(self):
        # Galene's token.ParseKey accepts ONLY exact raw key lengths
        # (HS256=32, HS384=48, HS512=64). Anything else makes every
        # join fail with "not authorised" server-side.
        allowed = {"HS256": 32, "HS384": 48, "HS512": 64}

        secret = get_or_create_secret(self.db)
        jwk = auth_keys_jwk(secret, "kid")[0]
        self.assertEqual(len(_b64url_decode(jwk["k"])), allowed[jwk["alg"]])

        # Legacy installs stored token_urlsafe(48) (48 raw bytes): the
        # JWK must advertise HS384 with a 48-byte key, and tokens must
        # verify under the same scheme Galene will use.
        legacy = "A" * 64  # 48 raw bytes once b64url-decoded
        self.db.set_setting("galene_jwt_secret", legacy)
        jwk = auth_keys_jwk(legacy, "kid")[0]
        self.assertEqual(jwk["alg"], "HS384")
        self.assertEqual(len(_b64url_decode(jwk["k"])), 48)
        token = make_jwt(legacy, "kid", "student", "https://media.example.org/group/x/",
                         ["message"])
        header = json.loads(_b64url_decode(token.split(".")[0]))
        self.assertEqual(header["alg"], "HS384")
        self.assertEqual(verify_jwt(legacy, token)["sub"], "student")

    def test_classroom_page_integrated_board(self):
        # The live classroom is one integrated page: media UI, chat,
        # participants and the whiteboard all live in it, and the board
        # transport is the Galene protocol client (no separate script).
        cls = self.create_class()
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        # teacher first picks a period (selection screen), which starts it
        status, _h, _b = teacher.request(
            "POST", f"/api/classes/{cls['id']}/activate",
            json.dumps({"period": 1}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _h, body = teacher.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("boardCanvas", html)
        self.assertIn("classroom.js", html)
        self.assertNotIn("whiteboard.js", html)
        js_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "portal", "static", "classroom.js")
        js = open(js_path, encoding="utf-8").read()
        self.assertIn("userMessage('wb'", js)
        self.assertIn("wbHandle", js)

    def test_classroom_fullscreen_no_portal_chrome(self):
        # The classroom page is standalone fullscreen: only classroom
        # elements (stage, toolbar, tabs, board). No portal header,
        # sidebar, layout wrapper or legacy presence card.
        cls = self.create_class()
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        # teacher first picks a period (selection screen), which starts it
        status, _h, _b = teacher.request(
            "POST", f"/api/classes/{cls['id']}/activate",
            json.dumps({"period": 1}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _h, body = teacher.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('<body class="classroom-page">', html)
        self.assertIn("presencePill", html)
        self.assertIn("tabParticipants", html)  # v13: both panels always visible (reference framing)
        self.assertIn('id="tabChat"', html)
        self.assertNotIn("presence-list", html)
        self.assertNotIn('class="topbar"', html)
        self.assertNotIn('class="sidebar"', html)
        self.assertNotIn('class="layout"', html)

    def test_recording_pseudo_user_is_hidden_and_toggle_is_responsive(self):
        js_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "portal", "static", "classroom.js")
        with open(js_path, encoding="utf-8") as fh:
            js = fh.read()
        for marker in ("function isRecordingUser", "function syncRecordingState",
                       "function clearRecordingPending", "function confirmRecordingPending",
                       "function failRecordingPending", "!isRecordingUser(u)",
                       "syncRecordingState(conn)", "recording = !recording",
                       "sc.groupAction(recording ? 'record' : 'unrecord')",
                       "if (isRecording || wasRecordingUser) syncRecordingState(conn)",
                       "if (failRecordingPending(message))"):
            self.assertIn(marker, js)
        toggle = js[js.index("function toggleRecord()"):]
        toggle = toggle[:toggle.index("\n}")]
        self.assertNotIn("syncRecordingState(sc)", toggle)
        self.assertNotIn("درخواست شروع ضبط ارسال شد", toggle)
        self.assertNotIn("addSystem(recording ?", toggle)

    def test_font_served_locally(self):
        # Shabnam-FD ships with the portal (no CDN) with a proper MIME.
        anon = Client(self.port)
        status, headers, body = anon.request("GET", "/static/fonts/Shabnam-FD.woff2")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"wOF2"))
        self.assertIn("font/woff2", headers.get("Content-Type", ""))

    def test_recording_delete_removes_file(self):
        cls = self.create_class()
        src = os.path.join(self.tmp.name, "raw.webm")
        out = os.path.join(self.tmp.name, "rendered.mp4")
        with open(src, "wb") as fh:
            fh.write(b"raw")
        with open(out, "wb") as fh:
            fh.write(b"x" * 2048)
        cur = self.db.execute(
            "INSERT INTO recordings(class_id,title,source_path,output_path,status,created_by,tracks_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (cls["id"], "ضبط تست", src, out, "done", 1, json.dumps([src])))
        rec_id = cur.lastrowid
        status, _h, _b = self.admin.form(f"/recordings/{rec_id}/delete", {})
        self.assertIn(status, (200, 302))
        self.assertFalse(os.path.exists(out))
        self.assertFalse(os.path.exists(src))
        row = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (rec_id,)).fetchone()
        self.assertIsNone(row)

    def test_recording_cancel_removes_all_related_files_and_keeps_row(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "galene", cls["slug"])
        first = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        sibling = os.path.join(root, "2026-01-01T10:00:07.000-student.webm")
        partial = os.path.join(self.tmp.name, "partial.mp4")
        for path in (first, sibling, partial):
            self._write_old_file(path, b"related-data")
        job_id = queue_recording(
            self.db, title="لغو تست", source_path=first, tracks=[first],
            class_id=cls["id"], created_by=1)
        self.db.execute("UPDATE recordings SET output_path=? WHERE id=?",
                        (partial, job_id))
        status, _h, _b = self.admin.form(f"/recordings/{job_id}/cancel", {})
        self.assertIn(status, (200, 302))
        row = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["output_path"], "")
        self.assertEqual(row["source_path"], "")
        self.assertEqual(row["tracks_json"], "[]")
        for path in (first, sibling, partial):
            self.assertFalse(os.path.exists(path), path)

    def test_recording_cancel_stops_running_ffmpeg(self):
        cls = self.create_class()
        src = os.path.join(self.tmp.name, "running.webm")
        self._write_old_file(src, b"raw")
        self.db.set_setting("recording_render_mode", "copy")
        job_id = queue_recording(
            self.db, title="لغو حین رندر", source_path=src,
            class_id=cls["id"], created_by=1)
        ff = os.path.join(self.tmp.name, "slow-ffmpeg")
        with open(ff, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "for last; do true; done\n"
                     "printf partial > \"$last\"\n"
                     "sleep 30\n")
        os.chmod(ff, 0o755)
        real_which = shutil.which
        result = []

        def run_render():
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            result.append(render_job(
                self.db, job, os.path.join(self.tmp.name, "out")))

        def fake_which(name, *args, **kwargs):
            return ff if name == "ffmpeg" else real_which(name, *args, **kwargs)

        with mock.patch("portal.recording_worker.shutil.which", side_effect=fake_which):
            thread = threading.Thread(target=run_render)
            thread.start()
            rendered = ""
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                row = self.db.conn.execute(
                    "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
                if row["status"] == "rendering" and row["output_path"] \
                        and os.path.isfile(row["output_path"]):
                    rendered = row["output_path"]
                    break
                time.sleep(0.05)
            self.assertTrue(rendered, "ffmpeg did not start")
            status, _h, _b = self.admin.form(f"/recordings/{job_id}/cancel", {})
            self.assertIn(status, (200, 302))
            thread.join(5)
        self.assertFalse(thread.is_alive(), "worker did not stop after cancel")
        self.assertEqual(result, [False])
        row = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(row["status"], "cancelled")
        self.assertFalse(os.path.exists(src))
        self.assertFalse(os.path.exists(rendered))

    def test_recording_source_cleanup_preserves_shared_input(self):
        from portal.recording_worker import cleanup_recording_sources
        src = os.path.join(self.tmp.name, "shared.webm")
        self._write_old_file(src, b"shared")
        first = queue_recording(self.db, title="اول", source_path=src, tracks=[src])
        second = queue_recording(self.db, title="دوم", source_path=src, tracks=[src])
        row1 = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (first,)).fetchone()
        cleanup_recording_sources(self.db, row1)
        self.assertTrue(os.path.exists(src))
        self.db.execute("DELETE FROM recordings WHERE id=?", (second,))
        cleanup_recording_sources(self.db, row1)
        self.assertFalse(os.path.exists(src))

    def test_cleanup_preserves_unscanned_composite_session(self):
        from portal.recording_worker import cleanup_recording_sources
        root = os.path.join(self.tmp.name, "cleanup-session")
        raw = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        composite = os.path.join(
            root, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        self._write_old_file(raw, b"raw")
        self._write_old_file(composite, b"composite")
        job_id = queue_recording(self.db, title="old job", source_path=raw,
                                 tracks=[raw])
        row = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        cleanup_recording_sources(self.db, row)
        self.assertTrue(os.path.exists(raw), "raw sibling must remain for atomic retry")
        self.assertTrue(os.path.exists(composite), "unscanned composite must not be deleted")

    def test_bot_group_assignment_and_bridge_attendance(self):
        cls = self.create_class()
        # Groups the school bots sit in, synced from the site plugin.
        self.db.execute(
            "INSERT OR IGNORE INTO bot_groups(platform,chat_id,title,updated_at) "
            "VALUES('bale','-100999','گروه ریاضی','')")
        self.db.execute(
            "INSERT OR IGNORE INTO bot_groups(platform,chat_id,title,updated_at) "
            "VALUES('telegram','-100888','گروه تلگرام','')")
        status, _h, _b = self.admin.form("/recordings/groups/assign", {
            "class_id": str(cls["id"]), "bale_chat_id": "-100999",
            "telegram_chat_id": "", "rubika_chat_id": ""})
        self.assertIn(status, (200, 302))
        rows = self.db.conn.execute(
            "SELECT * FROM class_bot_groups WHERE class_id=?", (cls["id"],)).fetchall()
        self.assertEqual([r["platform"] for r in rows], ["bale"])
        self.assertEqual(rows[0]["chat_id"], "-100999")
        # re-assigning keeps one group per messenger and replaces the rest
        self.admin.form("/recordings/groups/assign", {
            "class_id": str(cls["id"]), "bale_chat_id": "-100999",
            "telegram_chat_id": "-100888", "rubika_chat_id": ""})
        rows = self.db.conn.execute(
            "SELECT * FROM class_bot_groups WHERE class_id=? ORDER BY platform",
            (cls["id"],)).fetchall()
        self.assertEqual([r["platform"] for r in rows], ["bale", "telegram"])

        # Attendance now goes through the SCHOOL notification bot (site
        # bridge); no portal group assignment is involved.
        self.db.set_setting("sync_enabled", "1")
        self.db.set_setting("sync_site_url", "https://school.example")
        self.db.set_setting("sync_bridge_key", "k" * 64)
        with mock.patch("portal.app.bridge_call") as fake_bridge:
            fake_bridge.return_value = {"ok": True}
            status, _h, _b = self.admin.form(
                "/reports/attendance-send",
                {"class_id": str(cls["id"]), "date": today_str()})
        self.assertIn(status, (200, 302))
        fake_bridge.assert_called_once()
        self.assertEqual(fake_bridge.call_args[0][1], "attendance")
        payload = fake_bridge.call_args[0][2]
        self.assertEqual(payload["class_name"], cls["title"])
        self.assertEqual(payload["phase"], "finished")
        logs = self.db.conn.execute(
            "SELECT * FROM bot_send_log WHERE kind='attendance-bridge'").fetchall()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "ok")

    def test_class_activation_gate_and_auto_close(self):
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute("INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
                        (cls["id"], student["id"]))
        student_c = Client(self.port)
        student_c.login("student", "student123")
        teacher_c = Client(self.port)
        teacher_c.login("teacher", "teacher123")

        # inactive class: student token refused, presence says inactive
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 403)
        status, _h, body = student_c.request(
            "POST", f"/api/classes/{cls['id']}/heartbeat", b"{}")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body.decode("utf-8"))["class_active"])

        # teacher activates -> student can join
        status, _h, body = teacher_c.request(
            "POST", f"/api/classes/{cls['id']}/activate", b"")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["live"])
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 200)

        # teacher silent for > 5 minutes -> next refresh auto-closes the class
        long_ago = (datetime.now().astimezone() - timedelta(minutes=6)).isoformat(timespec="seconds")
        self.db.execute("UPDATE classes SET live_started_at=? WHERE id=?",
                        (long_ago, cls["id"]))
        status, _h, body = student_c.request(
            "POST", f"/api/classes/{cls['id']}/heartbeat", b"{}")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body.decode("utf-8"))["class_active"])
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 403)

        # teacher can also end it for everyone right away
        teacher_c.request("POST", f"/api/classes/{cls['id']}/activate", b"")
        status, _h, body = teacher_c.request(
            "POST", f"/api/classes/{cls['id']}/end", b"")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body.decode("utf-8"))["live"])

        # Entering the classroom as teacher asks for the period first;
        # nothing starts until the teacher picks one (no start button).
        status, _h, body = teacher_c.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b"enterClassBtn", body)
        row = self.db.conn.execute(
            "SELECT * FROM classes WHERE id=?", (cls["id"],)).fetchone()
        self.assertFalse(row["live_by"])
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 403)
        # picking period 2 starts exactly that period on entry
        status, _h, body = teacher_c.request(
            "POST", f"/api/classes/{cls['id']}/activate",
            json.dumps({"period": 2}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["period"], 2)
        # a stale attendance stamp from an earlier session must not
        # instantly auto-close the freshly started period
        _tid = self.db.get_user_by_username("teacher")["id"]
        _old = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="seconds")
        self.db.execute(
            "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen,presence_seconds) "
            "VALUES(?,?,?,?,?,0) ON CONFLICT(class_id,user_id,date) DO UPDATE SET last_seen=excluded.last_seen",
            (cls["id"], _tid, today_str(), _old, _old))
        status, _h, body = student_c.request(
            "POST", f"/api/classes/{cls['id']}/heartbeat", b"{}")
        self.assertTrue(json.loads(body)["class_active"])
        status, _h, _b = student_c.request(
            "POST", f"/api/classes/{cls['id']}/galene-token", b"")
        self.assertEqual(status, 200)
        status, _h, body = teacher_c.request("GET", f"/classroom/{cls['id']}")
        self.assertIn(b"boardToolbar", body)
        self.assertNotIn(b"btnStartPeriod", body)
        self.assertNotIn(b"btnEndClass", body)

    def test_sync_api_token_and_baci_fields(self):
        cls = self.create_class()
        anon = Client(self.port)
        status, _h, _b = anon.request("GET", "/api/sync/classes")
        self.assertEqual(status, 401)
        self.db.set_setting("sync_api_token", "s3cr3t-sync")
        # token alone is not enough: the master switch must be on
        status, _h, _b = anon.request(
            "GET", "/api/sync/classes", None, {"X-Sync-Token": "s3cr3t-sync"})
        self.assertEqual(status, 401)
        self.db.set_setting("sync_enabled", "1")
        status, _h, body = anon.request(
            "GET", "/api/sync/classes", None, {"X-Sync-Token": "s3cr3t-sync"})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        mine = [c for c in data["classes"] if c["id"] == cls["id"]]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["name"], cls["title"])
        self.assertIn("galene_group", mine[0])
        self.assertIn("teacher_name", mine[0])
        status, _h, body = anon.request(
            "GET", f"/api/sync/students?class_id={cls['id']}", None,
            {"X-Sync-Token": "s3cr3t-sync"})
        self.assertEqual(status, 200)
        sdata = json.loads(body.decode("utf-8"))
        self.assertEqual(sdata["class_id"], cls["id"])
        self.assertIn("students", sdata)

    def test_presence_duration_accumulates(self):
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], student["id"]))
        sc = Client(self.port)
        sc.login("student", "student123")
        status, _h, _b = sc.request(
            "POST", f"/api/classes/{cls['id']}/heartbeat", b"{}",
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        row = self.db.conn.execute(
            "SELECT * FROM attendance WHERE class_id=? AND user_id=?",
            (cls["id"], student["id"])).fetchone()
        self.assertIsNotNone(row)
        past = (datetime.fromisoformat(row["last_seen"])
                - timedelta(seconds=90)).isoformat(timespec="seconds")
        self.db.execute("UPDATE attendance SET last_seen=? WHERE id=?", (past, row["id"]))
        status, _h, _b = sc.request(
            "POST", f"/api/classes/{cls['id']}/heartbeat", b"{}",
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        row = self.db.conn.execute(
            "SELECT * FROM attendance WHERE id=?", (row["id"],)).fetchone()
        self.assertGreaterEqual(row["presence_seconds"], 80)
        self.assertLessEqual(row["presence_seconds"], 120)
        # presence API exposes the accumulated seconds for the classroom UI
        status, _h, body = sc.request("GET", f"/api/classes/{cls['id']}/presence")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        mine = [m for m in data["members"] if m["username"] == "student"][0]
        self.assertGreaterEqual(mine["presence_seconds"], 80)

    def test_reports_scope_and_progress(self):
        cls = self.create_class()
        other = self.create_class("تاریخ دهم", teacher_role_user="admin")
        student = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], student["id"]))
        self.db.execute(
            "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen,presence_seconds) "
            "VALUES(?,?,?,?,?,?)",
            (cls["id"], student["id"], "2026-12-20",
             "2026-12-20T08:00:00+00:00", "2026-12-20T09:00:00+00:00", 1800))
        self.db.execute(
            "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen,presence_seconds) "
            "VALUES(?,?,?,?,?,?)",
            (other["id"], student["id"], "2026-12-21",
             "2026-12-21T08:00:00+00:00", "2026-12-21T09:00:00+00:00", 3600))
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        status, _h, body = teacher.request("GET", "/reports")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("ریاضی هفتم", html)
        self.assertNotIn("تاریخ دهم", html)  # another teacher's class
        self.assertIn("30 دقیقه", html)       # 1800s of a 3600s session
        self.assertIn("50٪", html)
        self.assertIn('class="prog"', html)
        # admin sees every held class
        status, _h, body = self.admin.request("GET", "/reports")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("ریاضی هفتم", html)
        self.assertIn("تاریخ دهم", html)
        # students have no reports page
        sc = Client(self.port)
        sc.login("student", "student123")
        status, _h, _b = sc.request("GET", "/reports")
        self.assertIn(status, (302, 403))

    def test_site_sync_bridge_snapshot_and_groupbox(self):
        # Fake site bridge implementing the real plugin protocol:
        # POST signed with X-Baci HMAC, signed {body, mac} replies, an
        # AES-256-GCM groupBox (HKDF key) exactly as cl_bridge_groups().
        import base64 as _b64
        import hashlib as _hl
        import hmac as _hm
        import json as _js
        import threading as _th
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _Srv

        from portal import site_sync
        from portal.bridge_crypto import aes_gcm_encrypt, hkdf_sha256
        from portal.db import hash_password

        key = "ab" * 32
        bots = {"bale": {"token": "TOK-BALE-123",
                         "groups": [{"chat_id": "-1001", "title": "ریاضی هفتم"}]},
                "telegram": {"token": "", "groups": []}}
        gcm_key = hkdf_sha256(key.encode(), 32, b"school-bot-sync-v1")
        iv = bytes(range(12))
        cipher, tag = aes_gcm_encrypt(gcm_key, iv, _js.dumps(bots).encode("utf-8"))
        group_box = _b64.b64encode(iv + tag + cipher).decode()
        proof = _hm.new(key.encode(), b"portal-serial-v1:21:123456", _hl.sha256).hexdigest()
        payload = {
            "teachers": [{"id": 11, "full_name": "دبیر", "last_name": "ریاضی", "status": 1,
                          "is_deputy": 0, "login_name": "0011111111",
                          "login_hash": "$2y$10$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUV"}],
            "admins": [{"id": 2, "name": "مدیر مدرسه", "role": "super_admin",
                        "permissions": "all", "status": 1, "login_name": "mgr",
                        "login_hash": hash_password("site-admin-pw")}],
            "classes": [{"id": 5, "name": "ریاضی هفتم", "academic_year": "1405-1406"}],
            "class_schedules": [{"id": 1, "academic_year": "1405-1406",
                                  "class_name": "ریاضی هفتم", "day_of_week": "شنبه",
                                  "period_num": 1, "subject_name": "ریاضی", "teacher_id": 11}],
            "students": [{"id": 21, "first_name": "علی", "last_name": "رضایی",
                           "class_name": "ریاضی هفتم", "academic_year": "1405-1406",
                           "status": "active", "login_name": "0022222222",
                           "login_hash": "plain-deadbeef", "serial_proofs": [proof]}],
            "subjects": [], "books": {}, "groupBox": group_box,
        }
        captured = {}

        class FakeBridge(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                captured["mac_ok"] = _hm.compare_digest(
                    _hm.new(key.encode(), raw, _hl.sha256).hexdigest(),
                    self.headers.get("X-Baci", ""))
                req = _js.loads(raw.decode("utf-8"))
                captured["action"] = req.get("action")
                captured["data"] = req.get("data") or {}
                body = _js.dumps(payload, ensure_ascii=False)
                resp = _js.dumps({
                    "body": body,
                    "mac": _hm.new(key.encode(), (req["nonce"] + body).encode("utf-8"),
                                   _hl.sha256).hexdigest(),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, *args):
                pass

        srv = _Srv(("127.0.0.1", 0), FakeBridge)
        port = srv.server_address[1]
        thread = _th.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            self.db.set_setting("sync_site_url", f"http://127.0.0.1:{port}")
            self.db.set_setting("sync_bridge_key", key)
            self.db.set_setting("sync_enabled", "1")
            self.db.set_setting("bot_telegram_token", "KEEP-ME")
            summary = site_sync.run_site_sync(self.db)
        finally:
            srv.shutdown()
        self.assertTrue(captured["mac_ok"])
        self.assertEqual(captured["action"], "snapshot")
        self.assertEqual(captured["data"].get("groupSync"), 1)
        self.assertEqual(summary["teachers"], 1)
        self.assertEqual(summary["management"], 1)
        self.assertEqual(summary["classes"], 1)
        self.assertEqual(summary["students"], 1)
        self.assertEqual(summary["memberships"], 1)
        self.assertEqual(summary["bot_tokens"], 1)
        self.assertEqual(summary["bot_groups"], 1)
        self.assertEqual(summary["errors"], [])
        teacher = self.db.get_user_by_username("0011111111")
        self.assertIsNotNone(teacher)
        self.assertEqual(teacher["role"], "teacher")
        self.assertEqual(teacher["site_id"], "teachers:11")
        self.assertTrue(teacher["password_hash"].startswith("$2y$"))  # kept native
        mgr = self.db.get_user_by_username("mgr")
        self.assertEqual(mgr["role"], "admin")
        stu = self.db.get_user_by_username("0022222222")
        self.assertIsNotNone(stu)
        self.assertEqual(stu["full_name"], "علی رضایی")
        self.assertIn(proof, _js.loads(stu["serial_proofs"]))
        cls = self.db.conn.execute("SELECT * FROM classes WHERE site_id=5").fetchone()
        self.assertIsNotNone(cls)
        self.assertEqual(cls["teacher_id"], teacher["id"])
        self.assertEqual(cls["subject"], "ریاضی")
        member = self.db.conn.execute(
            "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
            (cls["id"], stu["id"])).fetchone()
        self.assertIsNotNone(member)
        s = self.db.get_settings()
        self.assertEqual(s["bot_bale_token"], "TOK-BALE-123")
        self.assertEqual(s["bot_telegram_token"], "KEEP-ME")  # empty site token never wipes
        grp = self.db.conn.execute(
            "SELECT * FROM class_bot_groups WHERE platform='bale'").fetchone()
        self.assertIsNotNone(grp)
        self.assertEqual(grp["chat_id"], "-1001")
        self.assertEqual(grp["class_id"], cls["id"])
        # synced student signs in with national_id + report-card serial
        sc = Client(self.port)
        status, _h, _b = sc.form("/login", {"username": "0022222222",
                                            "password": "0123456", "next": "/dashboard"})
        self.assertEqual(status, 302)
        status, _h, _b = sc.request("GET", "/dashboard")
        self.assertEqual(status, 200)
        bad = Client(self.port)
        status, _h, _b = bad.form("/login", {"username": "0022222222",
                                             "password": "999999", "next": "/dashboard"})
        status, _h, _b = bad.request("GET", "/dashboard")
        self.assertNotEqual(status, 200)

    def test_aes_gcm_and_hkdf_known_vectors(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF
            from cryptography.hazmat.primitives import hashes
        except Exception:
            self.skipTest("cryptography package not available")
        from portal.bridge_crypto import aes_gcm_decrypt, aes_gcm_encrypt, hkdf_sha256
        key = bytes(range(32))
        iv = bytes(range(12))
        for pt in (b"", b"x", b"hello bridge world 12345", bytes(range(256)) * 3):
            ref = AESGCM(key).encrypt(iv, pt, None)
            self.assertEqual(aes_gcm_decrypt(key, iv, ref[:-16], ref[-16:]), pt)
            ct, tag = aes_gcm_encrypt(key, iv, pt)
            self.assertEqual(AESGCM(key).decrypt(iv, ct + tag, None), pt)
        ikm = b"ab" * 32
        mine = hkdf_sha256(ikm, 32, b"school-bot-sync-v1")
        ref = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                   info=b"school-bot-sync-v1").derive(ikm)
        self.assertEqual(mine, ref)

    def test_bridge_server_ping_mac_and_replay(self):
        import hashlib as _hl
        import hmac as _hm
        import json as _js
        import time as _t
        key = "cd" * 32
        self.db.set_setting("sync_bridge_key", key)
        nonce = "a" * 48
        body = _js.dumps({"action": "ping", "nonce": nonce,
                          "at": int(_t.time()), "data": {}}).encode("utf-8")
        mac = _hm.new(key.encode(), body, _hl.sha256).hexdigest()
        anon = Client(self.port)
        status, _h, resp = anon.request(
            "POST", "/api/classroom-bridge", body,
            {"Content-Type": "application/json", "X-Baci": mac})
        self.assertEqual(status, 200)
        data = _js.loads(resp.decode("utf-8"))
        expect = _hm.new(key.encode(), (nonce + data["body"]).encode("utf-8"),
                         _hl.sha256).hexdigest()
        self.assertTrue(_hm.compare_digest(expect, data["mac"]))
        self.assertIn("school-portal", data["body"])
        # replay of the same nonce is rejected; a bad mac is rejected too
        status, _h, _b = anon.request(
            "POST", "/api/classroom-bridge", body,
            {"Content-Type": "application/json", "X-Baci": mac})
        self.assertEqual(status, 409)
        body2 = _js.dumps({"action": "ping", "nonce": "b" * 48,
                           "at": int(_t.time()), "data": {}}).encode("utf-8")
        status, _h, _b = anon.request(
            "POST", "/api/classroom-bridge", body2,
            {"Content-Type": "application/json", "X-Baci": "00"})
        self.assertEqual(status, 403)

    def test_bcrypt_site_password_login(self):
        try:
            import bcrypt
        except Exception:
            self.skipTest("bcrypt module not available")
        h = bcrypt.hashpw(b"sitepass1", bcrypt.gensalt(rounds=4)).decode("ascii")
        h = "$2y$" + h[4:]  # PHP password_hash prefix
        tid = self.db.conn.execute(
            "SELECT id FROM users WHERE username='teacher'").fetchone()["id"]
        self.db.execute("UPDATE users SET password_hash=? WHERE id=?", (h, tid))
        c = Client(self.port)
        status, _h, _b = c.form("/login", {"username": "teacher",
                                           "password": "sitepass1", "next": "/dashboard"})
        self.assertEqual(status, 302)
        status, _h, _b = c.request("GET", "/dashboard")
        self.assertEqual(status, 200)

    def test_bot_sender_chunking(self):
        from portal.bot_sender import chunk_indices, send_recording, split_media
        self.assertEqual(list(chunk_indices(2500, 1000)),
                         [(0, 1000), (1000, 1000), (2000, 500)])
        src = os.path.join(self.tmp.name, "big.mp4")
        with open(src, "wb") as fh:
            fh.write(b"y" * 2500)
        parts = split_media(src, os.path.join(self.tmp.name, "parts"), size=1000)
        self.assertEqual(len(parts), 3)
        for p in parts:
            self.assertLessEqual(os.path.getsize(p), 1000)
        sent = []

        def fake_video(platform, token, chat_id, path, caption, settings):
            sent.append((path, caption))
            return {"ok": True}

        with mock.patch("portal.bot_sender.send_video_file", side_effect=fake_video):
            res = send_recording("bale", "tok", "-1", src, "عنوان", {},
                                 self.tmp.name, chunk_bytes=1000)
        self.assertEqual(res["parts"], 3)
        self.assertEqual(len(sent), 3)
        self.assertIn("قسمت 1 از 3", sent[0][1])

    def test_recording_immediate_render_after_delay(self):
        from portal.recording_worker import requeue_stale_render
        finished = datetime.now().astimezone().replace(second=0, microsecond=0)
        settings = {"recording_offpeak_start": "22:00", "recording_offpeak_end": "06:00",
                    "recording_only_when_no_class": "1"}
        scheduled = compute_scheduled_at(finished, 45, settings)
        self.assertEqual((scheduled - finished).total_seconds(), 45 * 60)

        # queue: not due before the Delay; as soon as it passes, render starts
        # immediately even with legacy off-peak settings and a live class.
        self.db.set_setting("recording_delay_minutes", "30")
        self.db.set_setting("recording_offpeak_start", "22:00")
        self.db.set_setting("recording_offpeak_end", "06:00")
        self.db.set_setting("recording_only_when_no_class", "1")
        src = os.path.join(self.tmp.name, "lesson.webm")
        with open(src, "wb") as fh:
            fh.write(b"fake-webm")  # test fixture file
        job_id = queue_recording(self.db, title="lesson", source_path=src)
        self.assertIsNone(next_due_job(self.db))
        self.db.execute(
            "UPDATE recordings SET scheduled_at=? WHERE id=?",
            ((datetime.now().astimezone() - timedelta(minutes=1)).isoformat(), job_id))
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen) VALUES(?,?,?,?,?)",
            (cls["id"], student["id"], today_str(),
             datetime.now().astimezone().isoformat(), datetime.now().astimezone().isoformat()))
        job = next_due_job(self.db)
        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        out_dir = os.path.join(self.tmp.name, "out")
        with self._fake_ffmpeg(self.tmp.name):
            self.assertTrue(render_job(self.db, job, out_dir))
        done = self.db.conn.execute("SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["output_path"].endswith(".mp4"))
        self.assertTrue(os.path.isfile(done["output_path"]))
        self.assertFalse(os.path.exists(src))

        # A 'rendering' job left by a crashed worker is requeued on startup.
        self.db.execute("UPDATE recordings SET status='rendering' WHERE id=?", (job_id,))
        self.assertEqual(requeue_stale_render(self.db), 1)
        recovered = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(recovered["status"], "scheduled")
        self.assertIn("worker restart", recovered["log"])
        self.assertIsNotNone(next_due_job(self.db))

    def test_tenant_render_mode_applies_to_queue_and_output(self):
        """Selecting Mux/Transcode in /admin/settings must reach the worker."""
        from unittest import mock
        from portal.recording_worker import render_job
        from portal.session_recordings import existing_tracks
        cls = self.create_class()
        # The admin form writes tenant-scoped settings into tenant_settings.
        status, _h, _b = self.admin.form(
            "/admin/settings", {"recording_render_mode": "mux"})
        self.assertEqual(status, 302)
        self.assertEqual(self.db.get_tenant_settings(1).get("recording_render_mode"), "mux")
        self.assertEqual(self.db.get_settings().get("recording_render_mode"), "copy")

        root = os.path.join(self.tmp.name, "galene-rec")
        p1 = os.path.join(root, cls["slug"], "2026-01-01T10:00:00.000-teacher.webm")
        p2 = os.path.join(root, cls["slug"], "2026-01-01T10:00:07.000-student.webm")
        self._write_old_file(p1)
        self._write_old_file(p2)
        with mock.patch.dict(os.environ, {"GALENE_RECORDINGS_DIR": root}):
            status, _h, _b = self.admin.request("POST", "/recordings/scan")
        self.assertEqual(status, 302)
        jobs = self.db.conn.execute(
            "SELECT * FROM recordings ORDER BY id DESC LIMIT 1").fetchall()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["render_mode"], "mux")
        self.assertEqual(len(existing_tracks(job["tracks_json"] or "")), 2)
        out_dir = os.path.join(self.tmp.name, "out-mp4")
        with self._fake_ffmpeg(self.tmp.name):
            self.assertTrue(render_job(self.db, job, out_dir))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["output_path"].endswith(".mp4"))

        # Re-render an old WebM job with the currently selected mode.
        self.admin.form("/admin/settings", {"recording_render_mode": "transcode"})
        status, _h, _b = self.admin.form(
            f"/recordings/{job['id']}/rerender", {})
        self.assertEqual(status, 302)
        again = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(again["status"], "scheduled")
        self.assertEqual(again["render_mode"], "transcode")
        # Raw sources were deleted after the first render; the completed MP4
        # is still a valid input for a real re-render, not a broken queue row.
        old_output = again["output_path"]
        with self._fake_ffmpeg(self.tmp.name):
            self.assertTrue(render_job(self.db, again, out_dir))
        rerendered = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(rerendered["status"], "done")
        self.assertTrue(os.path.isfile(rerendered["output_path"]))
        self.assertFalse(os.path.exists(old_output))

    def test_school_db_sync(self):
        from portal.sync_school_db import sync
        src_path = os.path.join(self.tmp.name, "school.db")
        src = sqlite3.connect(src_path)
        src.execute("CREATE TABLE classes(id INTEGER, title TEXT, grade TEXT, subject TEXT)")
        src.execute("INSERT INTO classes VALUES(1,'ادبیات هشتم','هشتم','ادبیات فارسی')")
        src.execute(
            "CREATE TABLE students(id INTEGER, full_name TEXT, student_code TEXT, "
            "class_name TEXT, phone TEXT)")
        src.execute("INSERT INTO students VALUES(1,'رضا رضایی','8001','ادبیات هشتم','0912')")
        src.commit()
        src.close()
        stats = sync(src_path, self.db)
        self.assertEqual(stats["classes_created"], 1)
        self.assertEqual(stats["users_created"], 1)
        self.assertIsNotNone(self.db.get_user_by_username("8001"))


    # ---- Phase 1: security, monitoring, logs, tenancy, learning features ----

    def test_session_token_hashed_at_rest(self):
        raw = self.admin.cookie.split("=", 1)[1]
        stored = [r[0] for r in self.db.conn.execute("SELECT token FROM sessions")]
        self.assertTrue(stored)
        self.assertNotIn(raw, stored)
        self.assertTrue(all(len(t) == 64 for t in stored))

    def test_login_throttle_and_audit_log(self):
        anon = Client(self.port)
        for _i in range(8):
            status, headers, _b = anon.form(
                "/login", {"username": "student", "password": "wrong-pass",
                           "next": "/dashboard"})
            self.assertEqual(status, 302)
        # correct password is now throttled for username+ip
        status, headers, _b = anon.form(
            "/login", {"username": "student", "password": "student123",
                       "next": "/dashboard"})
        self.assertEqual(status, 302)
        self.assertIn("/login?err=", headers.get("Location", ""))
        logs = [r[0] for r in self.db.conn.execute(
            "SELECT message FROM system_logs WHERE source='auth'")]
        self.assertTrue(any("ناموفق" in m for m in logs))
        self.assertTrue(any("rate-limit" in m for m in logs))

    def test_secure_cookie_and_origin_check(self):
        anon = Client(self.port)
        body = urllib.parse.urlencode(
            {"username": "teacher", "password": "teacher123", "next": "/dashboard"}).encode()
        status, headers, _b = anon.request(
            "POST", "/login", body,
            {"Content-Type": "application/x-www-form-urlencoded",
             "X-Forwarded-Proto": "https"})
        self.assertEqual(status, 302)
        self.assertIn("; Secure", headers.get("Set-Cookie", ""))
        # cross-site Origin on an authenticated POST is rejected
        status, _h, _b = self.admin.request(
            "POST", "/admin/monitoring",
            urllib.parse.urlencode({"capacity_bandwidth_mbps": "100"}).encode(),
            {"Content-Type": "application/x-www-form-urlencoded",
             "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        # same-origin Origin is accepted
        status, _h, _b = self.admin.request(
            "POST", "/admin/monitoring",
            urllib.parse.urlencode({"capacity_bandwidth_mbps": "120"}).encode(),
            {"Content-Type": "application/x-www-form-urlencoded",
             "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 302)
        self.assertEqual(self.db.get_settings()["capacity_bandwidth_mbps"], "120")

    def test_monitoring_page_api_and_capacity_model(self):
        from portal.sysinfo import estimate_capacity
        cap = estimate_capacity(cores=2, mem_avail_mb=8192, disk_free_gb=100,
                                bandwidth_mbps=60, viewer_mbps=1.2, class_size=30)
        self.assertEqual(cap["limits"]["network"], 50)
        self.assertEqual(cap["bottleneck"], "network")
        self.assertEqual(cap["recommended_viewers"], 35)
        self.assertEqual(cap["conservative_viewers"], 25)
        status, _h, body = self.admin.request("GET", "/admin/monitoring")
        self.assertEqual(status, 200)
        self.assertIn("مانیتورینگ".encode("utf-8"), body)
        self.assertIn("ظرفیت پیشنهادی".encode("utf-8"), body)
        status, _h, body = self.admin.request("GET", "/api/admin/monitoring")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertGreaterEqual(data["system"]["cores"], 1)
        self.assertEqual(data["capacity"]["bottleneck"], "network")
        self.assertGreaterEqual(data["portal"]["users_total"], 3)
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, _b = student.request("GET", "/admin/monitoring")
        self.assertEqual(status, 403)
        status, _h, _b = student.request("GET", "/api/admin/monitoring")
        self.assertEqual(status, 403)

    def test_logs_page_filters_download_and_admin_only(self):
        self.db.log_event("error", "test-source", "خطای نمونه برای تست", 1)
        status, _h, body = self.admin.request("GET", "/admin/logs?level=error")
        self.assertEqual(status, 200)
        self.assertIn("خطای نمونه".encode("utf-8"), body)
        status, _h, body = self.admin.request("GET", "/admin/logs?download=1&level=error")
        self.assertEqual(status, 200)
        self.assertIn(b"[error] test-source", body)
        self.assertIn("خطای نمونه".encode("utf-8"), body)
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, _b = student.request("GET", "/admin/logs")
        self.assertEqual(status, 403)

    def test_tenants_page_and_per_school_bridge_key(self):
        status, _h, body = self.admin.request("GET", "/admin/tenants")
        self.assertEqual(status, 200)
        self.assertIn(b"default", body)  # seeded default tenant
        status, headers, _b = self.admin.form("/admin/tenants", {
            "name": "مدرسه دوم", "slug": "school-b",
            "domain": "class-b.example.ir",
            "sync_site_url": "https://school-b.example.ir"})
        self.assertEqual(status, 302)
        tenant = self.db.conn.execute(
            "SELECT * FROM tenants WHERE slug='school-b'").fetchone()
        self.assertIsNotNone(tenant)
        self.assertEqual(tenant["domain"], "class-b.example.ir")
        ts = self.db.get_tenant_settings(tenant["id"])
        self.assertEqual(ts["sync_site_url"], "https://school-b.example.ir")
        self.assertEqual(len(ts["sync_bridge_key"]), 64)
        self.assertNotEqual(ts["sync_bridge_key"],
                            self.db.get_settings().get("sync_bridge_key", ""))
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, _b = student.request("GET", "/admin/tenants")
        self.assertEqual(status, 403)

    def test_quiz_feature_toggle_and_grading_flow(self):
        cls = self.create_class()
        student = Client(self.port)
        student.login("student", "student123")
        # disabled by default: gated page, no create form for anyone
        status, _h, body = student.request("GET", "/quizzes")
        self.assertEqual(status, 200)
        self.assertIn("فعال نشده".encode("utf-8"), body)
        self.db.set_setting("feature_quiz_enabled", "1")
        sid = self.db.get_user_by_username("student")["id"]
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], sid))
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        status, headers, _b = teacher.form("/quizzes/create", {
            "title": "آزمون ریاضی", "class_id": str(cls["id"]), "description": ""})
        self.assertEqual(status, 302)
        quiz_id = int(headers["Location"].rsplit("/", 1)[1])
        teacher.form(f"/quizzes/{quiz_id}/questions", {
            "text": "۲+۲ چند است؟", "opt0": "۳", "opt1": "۴", "opt2": "۵", "opt3": "۶",
            "correct_index": "1", "points": "2"})
        teacher.form(f"/quizzes/{quiz_id}/questions", {
            "text": "۱+۱ چند است؟", "opt0": "۲", "opt1": "۳", "opt2": "۴", "opt3": "۵",
            "correct_index": "0", "points": "1"})
        questions = self.db.conn.execute(
            "SELECT * FROM quiz_questions WHERE quiz_id=? ORDER BY id", (quiz_id,)).fetchall()
        self.assertEqual(len(questions), 2)
        status, _h, body = student.request("GET", f"/quizzes/{quiz_id}")
        self.assertEqual(status, 200)
        self.assertIn("ثبت پاسخ‌ها".encode("utf-8"), body)
        status, _h, _b = student.form(f"/quizzes/{quiz_id}/attempt", {
            f"q_{questions[0]['id']}": "1", f"q_{questions[1]['id']}": "0"})
        self.assertEqual(status, 302)
        attempt = self.db.conn.execute(
            "SELECT * FROM quiz_attempts WHERE quiz_id=? ORDER BY id DESC",
            (quiz_id,)).fetchone()
        self.assertEqual((attempt["score"], attempt["max_score"], attempt["percent"]),
                         (3, 3, 100.0))
        status, _h, body = teacher.request("GET", f"/quizzes/{quiz_id}")
        self.assertIn("✔".encode("utf-8"), body)  # manager sees correct answers
        self.db.set_setting("feature_quiz_enabled", "0")
        status, _h, body = student.request("GET", "/quizzes")
        self.assertIn("فعال نشده".encode("utf-8"), body)

    def test_homework_feature_toggle_and_flow(self):
        cls = self.create_class()
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, body = student.request("GET", "/homework")
        self.assertIn("فعال نشده".encode("utf-8"), body)
        self.db.set_setting("feature_homework_enabled", "1")
        sid = self.db.get_user_by_username("student")["id"]
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], sid))
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        status, headers, _b = teacher.form("/homework/create", {
            "title": "تکلیف فصل اول", "class_id": str(cls["id"]),
            "description": "تمرین ۱ تا ۵", "due_date": "1405-10-05"})
        self.assertEqual(status, 302)
        hw_id = int(headers["Location"].rsplit("/", 1)[1])
        body_bytes, ctype = build_multipart(
            {"body_text": "پاسخ‌های من آماده است"},
            {"hw_file": ("ans.txt", b"homework-file-body", "text/plain")})
        status, _h, _b = student.request(
            "POST", f"/homework/{hw_id}/submit", body_bytes, {"Content-Type": ctype})
        self.assertEqual(status, 302)
        sub = self.db.conn.execute(
            "SELECT * FROM homework_submissions WHERE homework_id=?", (hw_id,)).fetchone()
        self.assertIsNotNone(sub)
        self.assertEqual(sub["file_name"], "ans.txt")
        status, _h, body = student.request("GET", f"/homework-files/{sub['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"homework-file-body")
        status, _h, _b = teacher.form(
            f"/homework/{hw_id}/grade/{sub['id']}",
            {"grade": "عالی", "comment": "آفرین"})
        self.assertEqual(status, 302)
        status, _h, body = student.request("GET", f"/homework/{hw_id}")
        self.assertIn("عالی".encode("utf-8"), body)
        self.db.set_setting("feature_homework_enabled", "0")
        status, _h, body = student.request("GET", "/homework")
        self.assertIn("فعال نشده".encode("utf-8"), body)


    # ---- Phase 3: integrated session recording (mux) ----

    def test_session_title_uses_tehran_jalali(self):
        from portal.db import fa_datetime_str
        from portal.session_recordings import session_title, _file_meta
        meta = _file_meta("/r/2026-01-01T10:00:00.000-teacher.webm")
        title = session_title("math7", [meta])
        self.assertIn(fa_datetime_str(meta["started_at"].isoformat()), title)
        self.assertNotIn("2026-01-01 10:00", title)

    def test_galene_recording_name_parsing(self):
        from portal.session_recordings import parse_galene_recording_name as parse
        info = parse("2026-01-01T10:00:00.000-teacher.webm")
        self.assertEqual(info["username"], "teacher")
        self.assertEqual(info["started_at"].hour, 10)
        info = parse("2026-01-01T10:05:00.000-teacher-01.mkv")
        self.assertEqual((info["username"], info["counter"]), ("teacher", 1))
        info = parse("2026-01-01T10:00:07.000-student-1.webm")
        self.assertEqual(info["username"], "student-1")
        info = parse("random-file.webm")
        self.assertIsNone(info["started_at"])
        info = parse("notes.txt")
        self.assertEqual(info["username"], "")

    def test_session_grouping_and_track_order(self):
        from portal.session_recordings import group_session_files, order_tracks
        base = "/tmp/rec"
        paths = [
            f"{base}/2026-01-01T10:00:00.000-teacher.webm",
            f"{base}/2026-01-01T10:00:07.000-student.webm",
            f"{base}/2026-01-01T10:05:00.000-teacher-01.webm",
            f"{base}/2026-01-01T13:00:00.000-teacher.webm",
        ]
        sessions = group_session_files(paths, gap_minutes=15)
        self.assertEqual([len(x) for x in sessions], [3, 1])
        ordered = order_tracks(sessions[0], teacher_username="teacher")
        self.assertEqual(ordered["primary"]["username"], "teacher")
        self.assertEqual(ordered["primary"]["counter"], 0)
        self.assertIsNotNone(ordered["screen"])
        self.assertEqual(ordered["screen"]["counter"], 1)
        self.assertEqual([m["username"] for m in ordered["students"]], ["student"])
        reconnect = group_session_files(paths[:2] + [paths[2]], gap_minutes=1)
        self.assertEqual(len(reconnect), 1, "five-minute reconnect must stay one session")

    def test_mux_command_structure(self):
        from portal.session_recordings import build_mux_command, _file_meta
        metas = [_file_meta(p) for p in [
            "/r/2026-01-01T10:00:00.000-teacher.webm",
            "/r/2026-01-01T10:00:07.000-student.webm"]]
        probes = {m["path"]: {"has_video": True, "has_audio": True} for m in metas}
        cmd = build_mux_command("/usr/bin/ffmpeg", primary=metas[0], screen=None,
                                students=metas[1:], probes=probes, dst="/out/x.mp4")
        joined = " ".join(cmd)
        self.assertIn("amix=inputs=2", joined)
        self.assertIn("overlay=x=0:y=540", joined)
        self.assertIn("+faststart", cmd)
        self.assertIn("libx264", cmd)
        self.assertIn("600k", cmd)
        self.assertIn("aac", cmd)
        # The mux filtergraph already has a 720p canvas; a second -vf would
        # conflict with -filter_complex.
        self.assertNotIn("-vf", cmd)
        self.assertEqual(cmd[-1], "/out/x.mp4")

    def test_composite_track_label_and_timeline_command(self):
        from portal.session_recordings import (
            _file_meta, build_composite_command, parse_galene_recording_name,
        )
        first = "/r/2026-01-01T10:00:00.000-teacher@classrecording.webm"
        second = "/r/2026-01-01T10:05:00.000-teacher-01@classrecording.webm"
        info = parse_galene_recording_name(second)
        self.assertEqual((info["username"], info["counter"], info["label"]),
                         ("teacher", 1, "classrecording"))
        metas = [_file_meta(first), _file_meta(second)]
        probes = {m["path"]: {"has_video": True, "has_audio": True,
                              "duration": 12.5} for m in metas}
        cmd = build_composite_command("/usr/bin/ffmpeg", tracks=metas,
                                      probes=probes, dst="/out/class.mp4")
        joined = " ".join(cmd)
        self.assertIn("concat=n=2:v=1:a=1", joined)
        self.assertIn("[v0][a0][v1][a1]concat", joined)
        self.assertIn("scale=1280:720", joined)
        self.assertIn("+faststart", cmd)
        self.assertNotIn("-vf", cmd)
        # A partial segment without the classroom mix is rejected rather
        # than silently producing a video without microphone audio.
        probes[first]["has_audio"] = False
        with self.assertRaises(ValueError):
            build_composite_command("/usr/bin/ffmpeg", tracks=metas[:1],
                                    probes=probes, dst="/out/class.mp4")
        probes[first] = {"has_video": True, "has_audio": True, "probed": False}
        with self.assertRaises(ValueError):
            build_composite_command("/usr/bin/ffmpeg", tracks=metas[:1],
                                    probes=probes, dst="/out/class.mp4")

    def _write_old_file(self, path, data=b"x"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        old = datetime.now().timestamp() - 7200
        os.utime(path, (old, old))

    def test_scan_groups_sessions_in_mux_mode(self):
        from portal.session_recordings import scan_recordings
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "recordings")
        group = cls["galene_group"]
        p1 = os.path.join(root, group, "2026-01-01T10:00:00.000-teacher.webm")
        p2 = os.path.join(root, group, "2026-01-01T10:00:07.000-student.webm")
        p3 = os.path.join(root, group, "2026-01-01T10:05:00.000-teacher-01.webm")
        p4 = os.path.join(root, group, "2026-01-02T10:00:00.000-teacher.webm")
        for pth in (p1, p2, p3, p4):
            self._write_old_file(pth)
        self.db.set_setting("recording_render_mode", "mux")
        result = scan_recordings(self.db, root, created_by=1)
        self.assertEqual(result["jobs"], 2)
        self.assertEqual(result["files"], 4)
        jobs = self.db.conn.execute(
            "SELECT * FROM recordings ORDER BY id").fetchall()
        self.assertEqual(len(jobs), 2)
        self.assertEqual(len(json.loads(jobs[0]["tracks_json"])), 3)
        self.assertEqual(jobs[0]["class_id"], cls["id"])
        self.assertEqual(jobs[0]["render_mode"], "mux")
        # rescan is a no-op (files already queued via tracks_json dedupe)
        self.assertEqual(scan_recordings(self.db, root, created_by=1)["jobs"], 0)
        # copy mode: one job per file
        root2 = os.path.join(self.tmp.name, "recordings2")
        for name in ("2026-01-03T10:00:00.000-teacher.webm",
                     "2026-01-03T10:00:05.000-student.webm"):
            self._write_old_file(os.path.join(root2, group, name))
        self.db.set_setting("recording_render_mode", "copy")
        result2 = scan_recordings(self.db, root2, created_by=1)
        self.assertEqual(result2["jobs"], 2)

    def test_scan_keeps_composite_and_raw_tracks_as_one_copy_session(self):
        from portal.session_recordings import scan_recordings
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-recordings")
        group = cls["galene_group"]
        paths = [
            os.path.join(root, group, "2026-01-01T10:00:00.000-teacher.webm"),
            os.path.join(root, group, "2026-01-01T10:00:01.000-teacher@classrecording.webm"),
            os.path.join(root, group, "2026-01-01T10:01:00.000-teacher-01@classrecording.webm"),
        ]
        for path in paths:
            self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "copy")
        result = scan_recordings(self.db, root, created_by=1)
        self.assertEqual(result["jobs"], 1)
        job = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        self.assertEqual(job["render_mode"], "copy")
        self.assertEqual(len(json.loads(job["tracks_json"])), 3)
        self.assertEqual(scan_recordings(self.db, root, created_by=1)["jobs"], 0)

    def test_composite_scan_waits_for_unstable_raw_sibling(self):
        from portal.session_recordings import scan_recordings
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-unstable")
        group = cls["galene_group"]
        raw = os.path.join(root, group, "2026-01-01T10:00:00.000-teacher.webm")
        composite = os.path.join(
            root, group, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        self._write_old_file(raw)
        self._write_old_file(composite)
        now = datetime.now().timestamp()
        os.utime(raw, (now, now))
        self.db.set_setting("recording_render_mode", "copy")
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=120, created_by=1)["jobs"], 0)
        self.assertEqual(self.db.conn.execute(
            "SELECT COUNT(*) FROM recordings").fetchone()[0], 0)
        old = now - 121
        os.utime(raw, (old, old))
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=120, created_by=1)["jobs"], 1)
        job = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        self.assertEqual(set(json.loads(job["tracks_json"])), {raw, composite})

    def test_composite_arrival_upgrades_raw_only_job(self):
        from portal.session_recordings import scan_recordings
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-upgrade")
        group = cls["galene_group"]
        raw = os.path.join(root, group, "2026-01-01T10:00:00.000-teacher@camera.webm")
        # Include an old unlabeled sibling as well as a newly labeled raw
        # track; the composite upgrade must still be atomic for the session.
        screen = os.path.join(root, group, "2026-01-01T10:00:01.000-teacher-01.webm")
        composite = os.path.join(
            root, group, "2026-01-01T10:00:02.000-teacher@classrecording.webm")
        for path in (raw, screen):
            self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "copy")
        self.assertEqual(scan_recordings(self.db, root, created_by=1)["jobs"], 1)
        first = self.db.conn.execute("SELECT * FROM recordings").fetchone()
        self.assertEqual(len(json.loads(first["tracks_json"])), 2)
        self.db.execute("UPDATE recordings SET status='failed', log='missing composite' WHERE id=?",
                        (first["id"],))
        self._write_old_file(composite)
        self.assertEqual(scan_recordings(self.db, root, created_by=1)["jobs"], 1)
        rows = self.db.conn.execute("SELECT * FROM recordings").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual(rows[0]["status"], "scheduled")
        self.assertEqual(set(json.loads(rows[0]["tracks_json"])),
                         {raw, screen, composite})
        self.assertEqual(scan_recordings(self.db, root, created_by=1)["jobs"], 0)

    def test_closed_class_recording_scan_waits_for_stable_files(self):
        from portal.session_recordings import scan_recordings
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "closed-recordings")
        group = app.galene_slug_for(cls)
        path = os.path.join(root, group, "2026-01-01T10:00:00.000-teacher.webm")
        self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "copy")

        # No live period has ended yet; an old file in an active/never-ended
        # group must not be queued by the worker's closed-class scan.
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=0, only_closed=True)["jobs"], 0)
        self.db.execute("UPDATE classes SET live_ends_at=? WHERE id=?",
                        ((datetime.now().astimezone() - timedelta(minutes=1)).isoformat(), cls["id"]))
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=0, only_closed=True)["jobs"], 1)
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=0, only_closed=True)["jobs"], 0)

        # A newly finalized file is retried later, rather than being lost or
        # queued while Galene is still writing it.
        other = os.path.join(root, group, "2026-01-01T10:05:00.000-teacher.webm")
        self._write_old_file(other)
        now = datetime.now().timestamp()
        os.utime(other, (now, now))
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=120, only_closed=True)["jobs"], 0)
        old = now - 121
        os.utime(other, (old, old))
        self.assertEqual(scan_recordings(
            self.db, root, stable_sec=120, only_closed=True)["jobs"], 1)

    def test_closed_class_recorder_stop_retries_after_failure(self):
        from portal import recording_worker as worker
        cls = self.create_class()
        ended = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
        self.db.execute("UPDATE classes SET live_ends_at=? WHERE id=?", (ended, cls["id"]))
        key = (cls["id"], ended)
        worker._recording_stop_succeeded.discard(key)
        worker._recording_stop_last_attempt.pop(key, None)
        self.addCleanup(worker._recording_stop_succeeded.discard, key)
        self.addCleanup(worker._recording_stop_last_attempt.pop, key, None)
        with mock.patch("portal.galene_sync.stop_class_recording",
                        side_effect=[False, True]) as stop:
            worker.stop_closed_class_recorders(self.db)
            worker.stop_closed_class_recorders(self.db)
            self.assertEqual(stop.call_count, 1, "failed request must back off")
            worker._recording_stop_last_attempt[key] = time.monotonic() - 31
            worker.stop_closed_class_recorders(self.db)
            self.assertEqual(stop.call_count, 2)
            worker.stop_closed_class_recorders(self.db)
            self.assertEqual(stop.call_count, 2, "successful stop must be cached")

    def test_end_class_queues_existing_raw_recording(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "end-recordings")
        group = app.galene_slug_for(cls)
        path = os.path.join(root, group, "2026-01-01T10:00:00.000-teacher.webm")
        self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "copy")
        teacher = Client(self.port)
        teacher.login("teacher", "teacher123")
        with mock.patch.dict(os.environ, {"GALENE_RECORDINGS_DIR": root}):
            status, _headers, _body = teacher.request(
                "POST", f"/api/classes/{cls['id']}/end", b"")
        self.assertEqual(status, 200)
        job = self.db.conn.execute(
            "SELECT * FROM recordings WHERE class_id=?", (cls["id"],)).fetchone()
        self.assertIsNotNone(job)
        self.assertEqual(job["source_path"], path)
        self.assertEqual(job["status"], "scheduled")
        self.stop_recording.assert_called_once()
        self.assertEqual(self.stop_recording.call_args.args[1]["id"], cls["id"])

    def test_stop_class_recording_uses_short_lived_record_token(self):
        from portal.galene_sync import stop_class_recording
        cls = self.create_class()
        with mock.patch("portal.galene_sync._api_request",
                        return_value=(204, {}, "")) as request:
            self.assertTrue(stop_class_recording(self.db, cls))
        args, kwargs = request.call_args
        self.assertEqual(args[1], "POST")
        self.assertEqual(args[2], f"/galene-api/v0/.groups/{app.galene_slug_for(cls)}/.recording")
        token = kwargs["extra_headers"]["Authorization"].split(" ", 1)[1]
        payload = verify_jwt(get_or_create_secret(self.db), token)
        self.assertEqual(payload["permissions"], ["record"])
        self.assertEqual(payload["aud"], app.group_url(
            self.db.get_settings(), cls))

    def _fake_ffmpeg(self, dirname, fail_on_mux=False, fail_on_composite=False):
        ff = os.path.join(dirname, "ffmpeg")
        probe = os.path.join(dirname, "ffprobe")
        argv_log = os.path.join(dirname, "argv.log")
        lines = ["#!/bin/sh"]
        if fail_on_mux:
            lines.append('case "$*" in *amix*) exit 1;; esac')
        if fail_on_composite:
            lines.append('case "$*" in *concat=n=*) exit 1;; esac')
        lines.append("for last; do true; done")
        lines.append("printf 'fake-mp4-data' > " + chr(34) + "$last" + chr(34))
        lines.append("printf '%s' \"$*\" >> " + chr(34) + argv_log + chr(34))
        lines.append("exit 0")
        with open(ff, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
            fh.write("echo '{\"streams\":[{\"codec_type\":\"video\"},{\"codec_type\":\"audio\"}]}'\n")
        os.chmod(ff, 0o755)
        os.chmod(probe, 0o755)
        import shutil as _shutil
        real_which = _shutil.which
        from unittest import mock as _mock
        def fake_which(name, *a, **kw):
            if name == "ffmpeg":
                return ff
            if name == "ffprobe":
                return probe
            return real_which(name, *a, **kw)
        return _mock.patch("portal.recording_worker.shutil.which",
                           side_effect=fake_which)

    def test_mux_render_and_fallback_with_fake_ffmpeg(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "raw")
        p_teacher = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        p_screen = os.path.join(root, "2026-01-01T10:05:00.000-teacher-01.webm")
        p_student = os.path.join(root, "2026-01-01T10:00:07.000-student.webm")
        for pth in (p_teacher, p_screen, p_student):
            self._write_old_file(pth)
        self.db.set_setting("recording_render_mode", "mux")
        job_id = queue_recording(
            self.db, title="جلسه تست", source_path=p_teacher,
            tracks=[p_teacher, p_screen, p_student], class_id=cls["id"],
            created_by=1, finished_at=datetime.now().astimezone())
        out_dir = os.path.join(self.tmp.name, "out")
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertTrue(render_job(self.db, job, out_dir))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["output_path"].endswith(".mp4"))
        self.assertTrue(os.path.isfile(done["output_path"]))
        self.assertEqual(done["source_path"], "")
        self.assertEqual(done["tracks_json"], "[]")
        for pth in (p_teacher, p_screen, p_student):
            self.assertFalse(os.path.exists(pth))
        self.assertIn("mux یکپارچه", done["log"])
        with open(os.path.join(self.tmp.name, "argv.log"), encoding="utf-8") as fh:
            argv_log = fh.read()
        self.assertIn("amix=inputs=3", argv_log)
        self.assertIn("overlay", argv_log)
        self.assertIn("libx264", argv_log)
        self.assertIn("600k", argv_log)
        self.assertIn("aac", argv_log)
        # The first successful render removed its raw inputs.  Recreate a
        # separate fixture for the fallback job (shared inputs are protected
        # only while another row actually references them).
        for pth in (p_teacher, p_student):
            self._write_old_file(pth)
        # fallback: mux command fails -> primary transcode still produces MP4
        job_id2 = queue_recording(
            self.db, title="جلسه فال‌بک", source_path=p_teacher,
            tracks=[p_teacher, p_student], class_id=cls["id"],
            created_by=1, finished_at=datetime.now().astimezone())
        with self._fake_ffmpeg(self.tmp.name, fail_on_mux=True):
            job2 = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id2,)).fetchone()
            self.assertTrue(render_job(self.db, job2, out_dir))
        done2 = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id2,)).fetchone()
        self.assertEqual(done2["status"], "done")
        self.assertIn("بازگشت به تبدیل ترک اصلی", done2["log"])

    def test_composite_render_uses_timeline_not_legacy_mux(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-success")
        teacher = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        composite = os.path.join(root, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        resumed = os.path.join(root, "2026-01-01T10:01:00.000-teacher-01@classrecording.webm")
        for path in (teacher, composite, resumed):
            self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "mux")
        job_id = queue_recording(
            self.db, title="تایم‌لاین موفق", source_path=teacher,
            tracks=[teacher, composite, resumed], class_id=cls["id"],
            created_by=1, finished_at=datetime.now().astimezone())
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertTrue(render_job(self.db, job, os.path.join(self.tmp.name, "composite-success-out")))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertIn("composite timeline: 2 segment(s)", done["log"])
        with open(os.path.join(self.tmp.name, "argv.log"), encoding="utf-8") as fh:
            argv = fh.read()
        self.assertIn("concat=n=2:v=1:a=1", argv)
        self.assertNotIn("amix=inputs=3", argv)
        for path in (teacher, composite, resumed):
            self.assertFalse(os.path.exists(path), path)

    def test_composite_render_failure_preserves_sources_without_teacher_fallback(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-render")
        teacher = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        composite = os.path.join(root, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        resumed = os.path.join(root, "2026-01-01T10:01:00.000-teacher-01@classrecording.webm")
        for path in (teacher, composite, resumed):
            self._write_old_file(path)
        self.db.set_setting("recording_render_mode", "mux")
        job_id = queue_recording(
            self.db, title="تایم‌لاین یکپارچه", source_path=teacher,
            tracks=[teacher, composite, resumed], class_id=cls["id"],
            created_by=1, finished_at=datetime.now().astimezone())
        with self._fake_ffmpeg(self.tmp.name, fail_on_composite=True):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertFalse(render_job(self.db, job, os.path.join(self.tmp.name, "composite-out")))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "failed")
        self.assertIn("استریم یکپارچه", done["log"])
        self.assertNotIn("بازگشت به تبدیل ترک اصلی", done["log"])
        for path in (teacher, composite, resumed):
            self.assertTrue(os.path.exists(path), path)


    def test_render_rejects_unscanned_composite_sibling(self):
        root = os.path.join(self.tmp.name, "unscanned-composite")
        raw = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        composite = os.path.join(
            root, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        self._write_old_file(raw, b"raw")
        self._write_old_file(composite, b"composite")
        job_id = queue_recording(self.db, title="old raw job", source_path=raw,
                                 tracks=[raw])
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertFalse(render_job(self.db, job, os.path.join(self.tmp.name, "unscanned-out")))
        failed = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("منابع برچسب‌دار جدید", failed["log"])
        self.assertTrue(os.path.exists(raw))
        self.assertTrue(os.path.exists(composite))

    def test_missing_composite_metadata_is_not_a_legacy_transcode(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "missing-composite")
        raw = os.path.join(root, "2026-01-01T10:00:00.000-teacher.webm")
        missing = os.path.join(
            root, "2026-01-01T10:00:01.000-teacher@classrecording.webm")
        self._write_old_file(raw)
        self.db.set_setting("recording_render_mode", "copy")
        job_id = queue_recording(
            self.db, title="کامپوزیت ناقص", source_path=raw,
            tracks=[raw, missing], class_id=cls["id"], created_by=1,
            finished_at=datetime.now().astimezone())
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertFalse(render_job(self.db, job, os.path.join(self.tmp.name, "missing-composite-out")))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "failed")
        self.assertIn("قطعهٔ استریم یکپارچه", done["log"])
        self.assertTrue(os.path.exists(raw))

    def test_rerender_of_composite_mp4_is_not_mistaken_for_raw(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "composite-rerender")
        previous = os.path.join(
            root, "2026-01-01T10:00:01.000-teacher@classrecording-20260101-100000-000000-1.mp4")
        self._write_old_file(previous, b"previous-composite")
        self.db.set_setting("recording_render_mode", "copy")
        job_id = queue_recording(
            self.db, title="بازرندر کامپوزیت", source_path=previous,
            tracks=[previous], class_id=cls["id"], created_by=1,
            finished_at=datetime.now().astimezone())
        self.db.execute("UPDATE recordings SET output_path=? WHERE id=?", (previous, job_id))
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertTrue(render_job(self.db, job, os.path.join(self.tmp.name, "composite-rerender-out")))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "done")

    def test_new_labeled_raw_recording_is_not_silently_teacher_only(self):
        cls = self.create_class()
        root = os.path.join(self.tmp.name, "labeled-raw")
        raw = os.path.join(
            root, "2026-01-01T10:00:00.000-teacher@camera.webm")
        self._write_old_file(raw)
        job_id = queue_recording(
            self.db, title="ضبط بدون composite", source_path=raw,
            tracks=[raw], class_id=cls["id"], created_by=1,
            finished_at=datetime.now().astimezone())
        with self._fake_ffmpeg(self.tmp.name):
            job = self.db.conn.execute(
                "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
            self.assertFalse(render_job(
                self.db, job, os.path.join(self.tmp.name, "labeled-raw-out")))
        done = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "failed")
        self.assertIn("بدون استریم یکپارچه", done["log"])
        self.assertTrue(os.path.exists(raw))


    # ---- Phase 2: full tenant scope + platform/school admin roles ----

    def _make_tenant(self, slug="school-b", domain="class-b.example.ir"):
        from portal.db import now_iso
        cur = self.db.execute(
            "INSERT INTO tenants(name,slug,domain,created_at) VALUES(?,?,?,?)",
            ("مدرسه دوم", slug, domain, now_iso()))
        return cur.lastrowid

    def _make_tenant_class(self, tenant_id, title, slug):
        from portal.db import now_iso
        cur = self.db.execute(
            "INSERT INTO classes(title,slug,galene_group,created_at,tenant_id) "
            "VALUES(?,?,?,?,?)", (title, slug, slug, now_iso(), tenant_id))
        return self.db.conn.execute(
            "SELECT * FROM classes WHERE id=?", (cur.lastrowid,)).fetchone()

    def test_tenant_isolation_classes_and_classroom(self):
        t1cls = self.create_class("کلاس مدرسه اول")
        tid2 = self._make_tenant()
        principal_id = self.db.create_user(
            "principal2", "principal123", "admin", "مدیر دوم", tenant_id=tid2)
        t2cls = self._make_tenant_class(tid2, "کلاس مدرسه دوم", "math-b")
        from portal.tenancy import is_platform_admin
        self.assertFalse(is_platform_admin(self.db.get_user(principal_id)))
        self.assertTrue(is_platform_admin(self.db.get_user_by_username("admin")))
        principal = Client(self.port)
        principal.login("principal2", "principal123")
        status, _h, body = principal.request("GET", "/classes")
        self.assertEqual(status, 200)
        self.assertIn("کلاس مدرسه دوم".encode("utf-8"), body)
        self.assertNotIn("کلاس مدرسه اول".encode("utf-8"), body)
        # cannot enter the other school's classroom
        status, _h, _b = principal.request("GET", f"/classroom/{t1cls['id']}")
        self.assertEqual(status, 403)
        # platform admin sees both schools
        status, _h, body = self.admin.request("GET", "/classes")
        self.assertIn("کلاس مدرسه اول".encode("utf-8"), body)
        self.assertIn("کلاس مدرسه دوم".encode("utf-8"), body)

    def test_platform_only_pages_vs_school_admin(self):
        tid2 = self._make_tenant()
        self.db.create_user("principal2", "principal123", "admin", "مدیر دوم",
                            tenant_id=tid2)
        self.db.create_user("t2student", "t2student123", "student", "شاگرد دوم",
                            tenant_id=tid2)
        principal = Client(self.port)
        principal.login("principal2", "principal123")
        for path in ("/admin/monitoring", "/admin/logs", "/admin/tenants"):
            status, _h, _b = principal.request("GET", path)
            self.assertEqual(status, 403, path)
        status, _h, body = principal.request("GET", "/admin/users")
        self.assertEqual(status, 200)
        self.assertIn(b"t2student", body)
        self.assertNotIn(b"<td>student</td>", body)
        status, _h, _b = principal.request("GET", "/admin/settings")
        self.assertEqual(status, 200)
        # platform admin still reaches the server-level pages
        status, _h, _b = self.admin.request("GET", "/admin/monitoring")
        self.assertEqual(status, 200)

    def test_per_tenant_feature_toggle_and_settings(self):
        tid2 = self._make_tenant()
        self.db.create_user("principal2", "principal123", "admin", "مدیر دوم",
                            tenant_id=tid2)
        self.db.set_tenant_setting(tid2, "feature_quiz_enabled", "1")
        principal = Client(self.port)
        principal.login("principal2", "principal123")
        status, _h, body = principal.request("GET", "/quizzes")
        self.assertEqual(status, 200)
        self.assertIn("ساخت آزمون جدید".encode("utf-8"), body)
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, body = student.request("GET", "/quizzes")
        self.assertIn("فعال نشده".encode("utf-8"), body)
        # school admin saves branding into tenant_settings only
        global_name = self.db.get_settings()["school_name"]
        status, _h, _b = principal.form("/admin/settings", {
            "school_name": "دبیرستان دوم نمونه",
            "galene_base_url": "https://media2.example.org"})
        self.assertEqual(status, 302)
        self.assertEqual(self.db.get_tenant_settings(tid2)["school_name"],
                         "دبیرستان دوم نمونه")
        self.assertEqual(self.db.get_settings()["school_name"], global_name)
        self.assertEqual(self.db.get_settings()["galene_base_url"],
                         "https://media2.example.org")

    def test_galene_group_slug_per_tenant(self):
        from portal.galene_sync import sync_class_to_galene, galene_slug_for
        tid2 = self._make_tenant()
        c1 = self._make_tenant_class(1, "ریاضی اول", "math-a")
        c2 = self._make_tenant_class(tid2, "ریاضی دوم", "math-b")
        self.db.execute("UPDATE classes SET galene_group='math' WHERE id IN (?,?)",
                        (c1["id"], c2["id"]))
        c1 = self.db.conn.execute("SELECT * FROM classes WHERE id=?", (c1["id"],)).fetchone()
        c2 = self.db.conn.execute("SELECT * FROM classes WHERE id=?", (c2["id"],)).fetchone()
        self.assertEqual(galene_slug_for(c1), "math")
        self.assertEqual(galene_slug_for(c2), f"t{tid2}-math")
        self.assertTrue(sync_class_to_galene(self.db, c1)["ok"])
        self.assertTrue(sync_class_to_galene(self.db, c2)["ok"])
        self.assertTrue(os.path.isfile(os.path.join(self.groups, "math.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.groups, f"t{tid2}-math.json")))

    def test_tenant_creation_with_school_admin_account(self):
        status, _h, _b = self.admin.form("/admin/tenants", {
            "name": "مدرسه سوم", "slug": "school-c",
            "domain": "class-c.example.ir",
            "sync_site_url": "https://school-c.example.ir",
            "admin_username": "chief3", "admin_password": "chief12345",
            "admin_name": "مدیر سوم"})
        self.assertEqual(status, 302)
        chief = self.db.get_user_by_username("chief3")
        self.assertIsNotNone(chief)
        self.assertEqual(chief["role"], "admin")
        self.assertNotEqual(int(chief["tenant_id"]), 1)
        self.assertEqual(int(chief["is_platform_admin"]), 0)
        client = Client(self.port)
        client.login("chief3", "chief12345")
        status, _h, _b = client.request("GET", "/admin/tenants")
        self.assertEqual(status, 403)
        status, _h, _b = client.request("GET", "/admin/users")
        self.assertEqual(status, 200)

    def test_bridge_server_accepts_per_tenant_key(self):
        import hashlib as _hl
        import hmac as _hm
        import json as _js
        import time as _t
        tid2 = self._make_tenant()
        tenant_key = "ab" * 32
        self.db.set_tenant_setting(tid2, "sync_bridge_key", tenant_key)
        self.db.set_setting("sync_bridge_key", "cd" * 32)
        nonce = "e" * 48
        body = _js.dumps({"action": "ping", "nonce": nonce,
                          "at": int(_t.time()), "data": {}}).encode("utf-8")
        mac = _hm.new(tenant_key.encode(), body, _hl.sha256).hexdigest()
        anon = Client(self.port)
        status, _h, resp = anon.request(
            "POST", "/api/classroom-bridge", body,
            {"Content-Type": "application/json", "X-Baci": mac,
             "Host": "class-b.example.ir"})
        self.assertEqual(status, 200)
        data = _js.loads(resp.decode("utf-8"))
        expect = _hm.new(tenant_key.encode(),
                         (nonce + data["body"]).encode("utf-8"), _hl.sha256).hexdigest()
        self.assertTrue(_hm.compare_digest(expect, data["mac"]))


    # ---- v10 UI redesign + student-leave regression ----

    def test_student_leave_targets_dashboard_not_class_detail(self):
        # Regression: the leave anchor pointed at /classes/<id>, which
        # redirects students straight back into /classroom/<id> — the
        # student disconnected, reconnected, and could never leave.
        from datetime import timedelta as _td
        cls = self.create_class()
        end = (datetime.now().astimezone() + _td(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        student = Client(self.port)
        student.login("student", "student123")
        sid = self.db.get_user_by_username("student")["id"]
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], sid))
        status, _h, body = student.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b'id="btnLeave" href="/dashboard"', body)
        # entering via the class-detail URL still lands in the classroom
        status, headers, _b = student.request("GET", f"/classes/{cls['id']}")
        self.assertEqual(status, 302)
        self.assertIn(f"/classroom/{cls['id']}", headers.get("Location", ""))
        # the JS leave/eject flows navigate to the dashboard explicitly
        status, _h, js = self.admin.request("GET", "/static/classroom.js")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(js.count(b"location.href = '/dashboard'"), 2)
        self.assertIn(b"data-label", js)

    def test_design_system_v10_assets(self):
        status, _h, css = self.admin.request("GET", "/static/style.css?v=10")
        self.assertEqual(status, 200)
        for token in (b"--shadow-md", b"--grad", b".stat-ic",
                      b".tbtn[data-label]::after", b"prefers-reduced-motion",
                      b"body.classroom-page{background:"):
            self.assertIn(token, css)
        status, _h, body = self.admin.request("GET", "/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(b"style.css?v=26", body)
        self.assertIn(b"stat-ic", body)


    # ---- v11: board-centric classroom, no mirroring, mobile nav modal ----

    def test_mobile_nav_modal_markup(self):
        status, _h, body = self.admin.request("GET", "/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(b'id="navBurger"', body)
        self.assertIn(b'id="navModal"', body)
        self.assertIn(b'nav-modal-links', body)
        self.assertIn(b"style.css?v=26", body)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        self.assertIn(b".nav-modal-backdrop", css)
        self.assertIn(b".nav-burger{display:grid", css)

    def test_no_video_mirroring(self):
        # Regression: .tile.local-tile video{transform:scaleX(-1)} mirrored
        # the teacher's own webcam AND screen-share preview.
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        self.assertNotIn(b".tile.local-tile video{transform:scaleX(-1)}", css)
        self.assertIn(b".tile.tile-screen video{transform:none!important}", css)
        self.assertIn(b"videos are never mirrored", css)
        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        # the local-tile class (self preview marker) is camera-only now
        self.assertIn(b"if (kind === 'camera') entry.tile.classList.add('local-tile')", js)

    def test_classroom_board_centric_layout(self):
        from datetime import timedelta as _td
        cls = self.create_class()
        end = (datetime.now().astimezone() + _td(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        status, _h, body = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        # controls moved into the stage header; video strip follows; board last
        i_head = body.index(b"stage-head")
        i_ctrl = body.index(b'id="liveControls"')
        i_grid = body.index(b'id="videoGrid"')
        self.assertLess(i_head, i_ctrl)
        self.assertLess(i_ctrl, i_grid)
        # board section exists after the video strip and the filmstrip CSS
        # keeps tiles compact while the board flexes to fill the stage
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertIn(b"body.classroom-page .board-wrap{flex:1 1 auto", css)
        self.assertIn(b"body.classroom-page .video-grid{flex:none;display:flex", css)


    # ---- v12: board sync, period picker, expiry, Tehran/Jalali, design ----

    def test_board_placeholder_text_removed(self):
        html = app.book_background_html(self.db, None)
        self.assertNotIn("تخته سفید خالی", html)
        self.assertIn("board-empty", html)
        cls = self.create_class()
        status, _h, body = self.admin.request("GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertEqual(status, 200)
        self.assertNotIn("تخته سفید خالی".encode("utf-8"), body)

    def test_period_picker_distinct_labels(self):
        # Regression: synced schedules repeating period 1 made the join
        # picker show the first period once per lesson of the day.
        rows = app._normalize_schedule_rows([
            {"day": "شنبه", "period": 1, "subject": "ریاضی"},
            {"day": "شنبه", "period": 1, "subject": "علوم"},
            {"day": "شنبه", "period": 1, "subject": "ادبیات"}])
        self.assertEqual([r["period"] for r in rows], [1, 2, 3])
        cls = self.create_class()
        today = app.FA_WEEKDAYS.get(app._now().weekday(), "")
        sched = json.dumps([
            {"day": today, "period": 1, "subject": "ریاضی"},
            {"day": today, "period": 1, "subject": "علوم"},
            {"day": today, "period": 1, "subject": "ادبیات"}], ensure_ascii=False)
        self.db.execute("UPDATE classes SET schedules=? WHERE id=?", (sched, cls["id"]))
        status, _h, body = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn("زنگ 2".encode("utf-8"), body)
        self.assertIn("زنگ 3".encode("utf-8"), body)

    def test_jalali_and_tehran_clock(self):
        from portal.db import gregorian_to_jalali, fa_datetime_str, tehran_now
        self.assertEqual(gregorian_to_jalali(2024, 3, 20), (1403, 1, 1))
        self.assertEqual(gregorian_to_jalali(2026, 12, 29), (1405, 10, 8))
        self.assertEqual(fa_datetime_str("2026-03-21T10:30:00+03:30"),
                         "۱۴۰۵/۰۱/۰۱ · ۱۰:۳۰")
        self.assertEqual(tehran_now().utcoffset().total_seconds(), 3.5 * 3600)
        status, _h, body = self.admin.request("GET", "/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(b'id="platformClock"', body)
        self.assertIn(b"Asia/Tehran", body)

    def test_expired_class_books_purged_bank_books_kept(self):
        cls = self.create_class()
        os.makedirs(self.uploads, exist_ok=True)
        expired_path = os.path.join(self.uploads, "expired.pdf")
        bank_path = os.path.join(self.uploads, "bank.pdf")
        for path in (expired_path, bank_path):
            with open(path, "wb") as fh:
                fh.write(b"%PDF-test")
        exp_id = self.db.execute(
            "INSERT INTO books(title,kind,stored_name,class_id,expires_at) VALUES(?,?,?,?,?)",
            ("کهنه", "pdf", "expired.pdf", cls["id"], "2020-01-01T00:00:00+03:30")).lastrowid
        bank_id = self.db.execute(
            "INSERT INTO books(title,kind,stored_name,class_id,expires_at) VALUES(?,?,?,?,?)",
            ("بانکی", "pdf", "bank.pdf", None, "")).lastrowid
        app.ensure_whiteboard(self.db, cls["id"])
        self.db.execute("UPDATE whiteboards SET background_book_id=? WHERE class_id=?",
                        (exp_id, cls["id"]))
        self.assertEqual(app.purge_expired_books(self.db), 1)
        self.assertFalse(os.path.exists(expired_path))
        self.assertTrue(os.path.exists(bank_path))
        self.assertIsNone(self.db.conn.execute(
            "SELECT 1 FROM books WHERE id=?", (exp_id,)).fetchone())
        self.assertIsNotNone(self.db.conn.execute(
            "SELECT 1 FROM books WHERE id=?", (bank_id,)).fetchone())
        wb = self.db.conn.execute(
            "SELECT background_book_id FROM whiteboards WHERE class_id=?",
            (cls["id"],)).fetchone()
        self.assertIsNone(wb["background_book_id"])

    def test_classroom_upload_expires_in_14_days(self):
        cls = self.create_class()
        end = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=2 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        body, ctype = build_multipart({}, {"file": ("جزوه.pdf", b"%PDF-1.4 fake", "application/pdf")})
        status, _h, resp = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/upload", body,
            {"Content-Type": ctype})
        self.assertEqual(status, 200)
        data = json.loads(resp)
        self.assertTrue(data.get("ok"), resp)
        book = self.db.conn.execute(
            "SELECT * FROM books WHERE id=?", (data["book_id"],)).fetchone()
        self.assertEqual(int(book["period"]), 2)
        self.assertTrue(book["expires_at"])
        created = datetime.fromisoformat(book["created_at"])
        expires = datetime.fromisoformat(book["expires_at"])
        self.assertEqual((expires - created).days, 14)

    def test_books_scoped_by_period_and_subject(self):
        cls = self.create_class()  # subject ریاضی
        for title, subj, per in [("کتاب زنگ۲ ریاضی", "ریاضی", 2),
                                 ("کتاب علوم", "علوم", 1),
                                 ("کتاب عمومی", "", 0)]:
            self.db.execute(
                "INSERT INTO books(title,subject,kind,period) VALUES(?,?,?,?)",
                (title, subj, "pdf", per))
        end = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        status, _h, body = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn("کتاب عمومی".encode("utf-8"), body)
        self.assertNotIn("کتاب زنگ۲ ریاضی".encode("utf-8"), body)
        self.assertNotIn("کتاب علوم".encode("utf-8"), body)

    def test_board_view_sync_teacher_only(self):
        cls = self.create_class()
        payload = json.dumps({"space": "baci-board-16x9-v1", "s": 1.5, "txr": -0.2, "tyr": 0.1, "page": 3}).encode()
        status, _h, body = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/view", payload,
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["view"]["page"], 3)
        self.assertEqual(data["view"]["space"], "baci-board-16x9-v1")
        self.assertIn("view_version", data)
        status, _h, body = self.admin.request(
            "GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["view"]["page"], 3)
        self.assertEqual(data["bg_page"], 3)
        # delta poll with a stale view_version hands back the view at once
        q = (f"?since_seq={data['last_seq']}&bg_version={data['bg_version']}"
             f"&stroke_gen={data['stroke_gen']}&view_version=0")
        status, _h, body = self.admin.request(
            "GET", f"/api/classes/{cls['id']}/whiteboard" + q)
        data2 = json.loads(body)
        self.assertTrue(data2.get("changed"))
        self.assertEqual(data2["view"]["page"], 3)
        # students may not drive the shared view
        student = Client(self.port)
        student.login("student", "student123")
        status, _h, _b = student.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/view", payload,
            {"Content-Type": "application/json"})
        self.assertIn(status, (403, 404))

    def test_fixed_whiteboard_coordinate_space_contract(self):
        # The board has one logical 16:9 coordinate plane; screen pixels
        # only affect fit-to-container, never the stored drawing coordinates.
        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        for marker in (b"baci-board-16x9-v1", b"WB_LOGICAL_W = 1600",
                       b"WB_LOGICAL_H = 900", b"WB_BITMAP_W = 1920",
                       b"function wbFitMetrics()", b"view.space !== WB_SPACE",
                       b"function wbZoomClamp()"):
            self.assertIn(marker, js)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        self.assertIn(b"aspect-ratio:16/9", css)
        self.assertIn(b"body.classroom-page .board-inner", css)

    def test_v12_design_and_mobile_classroom_css(self):
        status, _h, body = self.admin.request("GET", "/dashboard")
        self.assertIn(b"style.css?v=26", body)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b"Modern skeuomorphism", b".board-empty",
                       b"ClassroomVazir", b"--accent:#b5ec63",
                       b".board-footer", b".room-panel-head",
                       b".stage-burger{display:inline-flex", b".platform-clock",
                       b"backdrop-filter:blur(16px)"):
            self.assertIn(marker, css)
        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        self.assertIn(b"wbApplyView", js)
        self.assertIn(b"whiteboard/view", js)

    def test_installer_fast_update_path(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = open(os.path.join(root, "deploy", "install.sh"),
                      encoding="utf-8").read()
        self.assertIn("skipping apt (fast update path)", script)
        self.assertIn(".build-fingerprint", script)
        self.assertIn("skipping rebuild (fast update path)", script)


    # ---- v13: classroom framing ported from bacirat-function ----

    def test_v13_classroom_bacirat_framing(self):
        cls = self.create_class()
        end = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        status, _h, body = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        for marker in (b'class="video-grid camera-strip"', b"room-indicators",
                       b"room-panel-head", b'id="boardPageLabel"',
                       b'id="tabParticipants"', b'id="partCount"',
                       b"Vazirmatn-FD-Regular.woff2", b"style.css?v=26",
                       b"classroom.js?v=42", b"board-heading"):
            self.assertIn(marker, body)
        # toolbar bar sits above the board wrap, footer pill below it
        self.assertLess(body.index(b"board-heading"), body.index(b'id="boardWrap"'))
        self.assertLess(body.index(b'id="boardWrap"'), body.index(b'id="boardPageLabel"'))
        # every JS hook the engine relies on is still present
        for hook in (b'id="liveControls"', b'id="videoGrid"', b'id="boardToolbar"',
                     b'id="wbToolPen"', b'id="wbPagePrev"', b'id="brushColor"',
                     b'id="stageBurger"', b'id="navModal"', b'id="chatBox"',
                     b'id="chatSend"', b'id="participants"'):
            self.assertIn(hook, body)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b"--accent:#b5ec63", b"ClassroomVazir", b".board-page{",
                       b"camera strip", b".room-panel{", b"tactile"):
            self.assertIn(marker, css)
        status, _h, font = self.admin.request(
            "GET", "/static/fonts/Vazirmatn-FD-Regular.woff2")
        self.assertEqual(status, 200)
        self.assertGreater(len(font), 10000)


    def test_v14_classroom_topbar_menu_present_and_layout(self):
        # v14: top bar drops lesson info/status; brand before class name;
        # class menu = access switches only; single present-file entry
        # with hidden files panel; ink tools top, view tools bottom;
        # 95% shell + desktop 3-column layout.
        self.db.set_setting("school_name", "مدرسه نمونه نور")
        cls = self.create_class()
        end = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (datetime.now().astimezone().isoformat(timespec="seconds"), end, cls["id"]))
        status, _h, body = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertNotIn(b'id="lessonBar"', body)
        self.assertNotIn(b'class="live-badge"', body)
        self.assertNotIn("کلاس فعال است".encode("utf-8"), body)
        self.assertIn(b'class="school-name"', body)
        self.assertLess(body.index(b'class="school-name"'),
                        body.index(b'class="class-name"'))
        self.assertNotIn(b'id="navModalLink"', body)
        for key in (b"mic", b"camera", b"chat", b"raise"):
            self.assertIn(b'data-acc-key="' + key + b'"', body)
        self.assertIn(b"window.__access", body)
        self.assertIn(b'id="presentFileBtn"', body)
        self.assertIn("ارائه فایل".encode("utf-8"), body)
        seg = body[body.index(b'id="boardFilesPanel"'):body.index(b'id="boardFilesPanel"') + 80]
        self.assertIn(b"hidden", seg)
        self.assertLess(body.index(b'id="wbToolPen"'), body.index(b'id="boardWrap"'))
        self.assertLess(body.index(b'id="boardWrap"'), body.index(b'id="wbZoomIn"'))
        self.assertLess(body.index(b'id="boardWrap"'), body.index(b'id="presentFileBtn"'))
        self.assertIn(b'id="stageBurger"', body)
        self.assertNotIn(b'id="stageLeaveBtn"', body)
        _stu = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], _stu["id"]))
        stu = Client(self.port)
        stu.login("student", "student123")
        status, _h, sbody = stu.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b'id="stageLeaveBtn"', sbody)
        self.assertNotIn(b'id="stageBurger"', sbody)
        pg = body[body.index(b'id="wbPageGroup"'):body.index(b'id="wbPageGroup"') + 40]
        self.assertIn(b"hidden", pg)
        # v15+: session timer and present preview are gone; the explicit hand
        # tool and the restored screen-share button are part of the toolbar.
        self.assertIn(b'id="wbToolHand"', body)
        for gone in (b'id="sessionTimer"', b'id="presentPreview"'):
            self.assertNotIn(gone, body)
        for here in (b'id="btnScreen"', b'id="boardVideoLayer"',
                     b'id="boardVideoControls"', b'id="wbFullscreen"',
                     b'window.__names', b'id="deleteBoardFileBtn"'):
            self.assertIn(here, body)
        # Screen sharing is available to both teachers and students.
        self.assertIn(b'id="btnScreen"', sbody)
        self.assertLess(body.index(b'id="btnMic"'), body.index(b'id="btnScreen"'))
        self.assertLess(body.index(b'id="btnScreen"'), body.index(b'id="btnRaise"'))
        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        for marker_ in (b"accessall", b"accessForUser", b"acc-toggle",
                        b"presentVideoFile", b"captureStream", b"opts.stream",
                        b"setGlobalAccess", b"wbLaserAddLocal", b"wbRenderPdfs",
                        b"computeQualityLevel", b"data-quality-for", b"panDrag",
                        b"board-video-el", b"'cancel'", b"getCoalescedEvents",
                        b"<= 2000", b"noTile", b"tile-screen",
                        b"updateTileVis", b"tile-hidden", b"syncBoardVideoRemote",
                        b"wbBgPages", b"'vid'", b"pfSet", b"stageLeaveBtn",
                        b"toggleScreen", b"getDisplayMedia", b"btnScreen"):
            self.assertIn(marker_, js)
        self.assertNotIn("ارسال اخطار".encode("utf-8"), js)
        self.assertNotIn(b"pdfjsLib", js)
        self.assertNotIn(b"60000", js)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker_ in (b"width:95%", b".acc-switch", b".acc-toggle.on",
                        b".present-file-btn", b"grid-template-columns:320px",
                        b".antenna", b".board-video-layer", b".pdf-page-img",
                        b".wb-laser-canvas", b":fullscreen",
                        b".tile-screen", b".tile-hidden", b".board-files-popup",
                        b".stage-leave-btn"):
            self.assertIn(marker_, css)

    def test_v14_access_api_and_helpers(self):
        # v14: global switches + per-user grants persist; effective access
        # = global AND per-user; managers exempt; students forbidden.
        cls = self.create_class()
        payload = json.dumps({"scope": "global", "key": "chat",
                              "value": 0}).encode()
        status, _h, body = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/access", payload,
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["global"]["chat"])
        fresh = self.db.conn.execute("SELECT * FROM classes WHERE id=?",
                                      (cls["id"],)).fetchone()
        self.assertEqual(int(fresh["acc_chat"]), 0)
        payload = json.dumps({"scope": "user", "username": "student",
                              "key": "mic", "value": 0}).encode()
        status, _h, body = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/access", payload,
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["access"]["mic"])
        student = self.db.get_user_by_username("student")
        self.assertFalse(app._user_access_row(
            self.db, cls["id"], student["id"])["mic"])
        eff = app._effective_access(self.db, fresh, student)
        self.assertFalse(eff["chat"])
        self.assertFalse(eff["mic"])
        self.assertTrue(eff["camera"])
        mgr = self.db.get_user_by_username("admin")
        self.assertTrue(all(app._effective_access(self.db, fresh, mgr).values()))
        payload = json.dumps({"scope": "global", "key": "nope",
                              "value": 0}).encode()
        status, _h, _b = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/access", payload,
            {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        student_client = Client(self.port)
        student_client.login("student", "student123")
        payload = json.dumps({"scope": "global", "key": "mic",
                              "value": 0}).encode()
        status, _h, _b = student_client.request(
            "POST", f"/api/classes/{cls['id']}/access", payload,
            {"Content-Type": "application/json"})
        self.assertEqual(status, 403)


    def test_v15_book_delete_and_pdf_surface(self):
        # v15: PDF board background is a PDF.js surface (no iframe), and
        # class files can be deleted both in-class and from /books.
        cls = self.create_class()
        os.makedirs(self.uploads, exist_ok=True)
        stored = "v15testbook.pdf"
        pdf_data = make_minimal_pdf()
        with open(os.path.join(self.uploads, stored), "wb") as fh:
            fh.write(pdf_data)
        self.db.execute(
            "INSERT INTO books(title,subject,grade,author,description,kind,"
            "original_name,stored_name,size,class_id,uploaded_by,created_at,"
            "tenant_id,period,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("کتاب تست", "ریاضی", "هفتم", "", "", "pdf", "t.pdf", stored, len(pdf_data),
             cls["id"], 1, app.now_iso(), 1, 1, ""))
        book = self.db.conn.execute(
            "SELECT * FROM books WHERE stored_name=?", (stored,)).fetchone()
        html = app.book_background_html(self.db, book, 2)
        self.assertIn("pdf-page-frame", html)
        self.assertIn("pdf-page-img", html)
        self.assertIn(f'data-book="{book["id"]}"', html)
        self.assertIn(f"/files/books/{book['id']}/page/2", html)
        self.assertNotIn("<iframe", html)
        self.assertNotIn("pdf-view", html)
        # Poppler renders a real PNG, not a raw PDF response.
        status, headers, body = self.admin.request(
            "GET", f"/files/books/{book['id']}/page/1")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"), body[:20])
        cached = app._render_pdf_page(book, 1)
        self.assertTrue(cached and os.path.isfile(cached))
        self.assertEqual(app._pdf_page_count(book), 1)
        # total page count is exposed and the view page is clamped
        self.assertEqual(app._pdf_page_count(book), 1)
        app.ensure_whiteboard(self.db, cls["id"])
        self.db.execute(
            "UPDATE whiteboards SET background_book_id=? WHERE class_id=?",
            (book["id"], cls["id"]))
        status, _h, body = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/whiteboard/view",
            json.dumps({"s": 0.5, "page": 99}).encode(),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["view"]["page"], 1)
        status, _h, body = self.admin.request(
            "GET", f"/api/classes/{cls['id']}/whiteboard")
        self.assertEqual(json.loads(body).get("bg_pages"), 1)

        # A PDF selected on a class board must be readable by its students
        # even when the source library entry belongs to another tenant.
        student_user = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], student_user["id"]))
        self.db.execute("UPDATE books SET tenant_id=999 WHERE id=?", (book["id"],))
        student_client = Client(self.port)
        student_client.login("student", "student123")
        status, headers, student_png = student_client.request(
            "GET", f"/files/books/{book['id']}/page/1")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertTrue(student_png.startswith(b"\x89PNG\r\n\x1a\n"), student_png[:20])
        self.assertIn("private", (headers.get("Cache-Control") or "").lower())

        # in-class delete (manager)
        status, _h, body = self.admin.request(
            "POST", f"/api/classes/{cls['id']}/books/{book['id']}/delete", b"", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertIsNone(self.db.conn.execute(
            "SELECT id FROM books WHERE id=?", (book["id"],)).fetchone())
        self.assertFalse(os.path.isfile(os.path.join(self.uploads, stored)))
        # admin books page delete (bank book)
        stored2 = "v15bank.pdf"
        with open(os.path.join(self.uploads, stored2), "wb") as fh:
            fh.write(b"%PDF-bank")
        self.db.execute(
            "INSERT INTO books(title,subject,grade,author,description,kind,"
            "original_name,stored_name,size,class_id,uploaded_by,created_at,"
            "tenant_id,period,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("کتاب بانک", "", "", "", "", "pdf", "b.pdf", stored2, 9,
             None, 1, app.now_iso(), 1, 0, ""))
        book2 = self.db.conn.execute(
            "SELECT * FROM books WHERE stored_name=?", (stored2,)).fetchone()
        form = urllib.parse.urlencode({"book_id": str(book2["id"])}).encode()
        status, _h, _b = self.admin.request(
            "POST", "/books/delete", form,
            {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertIn(status, (200, 302))
        self.assertIsNone(self.db.conn.execute(
            "SELECT id FROM books WHERE id=?", (book2["id"],)).fetchone())
        self.assertFalse(os.path.isfile(os.path.join(self.uploads, stored2)))



    def test_v21_mobile_navigation_and_pdf_error_handling(self):
        status, _h, body = self.admin.request("GET", "/dashboard")
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertLess(page.index('id="navModal"'), page.index('class="layout portal-layout"'))
        self.assertIn("style.css?v=26", page)
        status, _h, users = self.admin.request("GET", "/admin/users")
        self.assertEqual(status, 200)
        self.assertIn(b'class="users-page"', users)

        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b"body:not(.classroom-page) .nav-modal-backdrop[hidden]",
                       b"position:relative!important", b"place-items:center!important",
                       b"object-position:center center!important", b".pdf-page-error",
                       b".users-hero", b".users-stats", b".users-table-scroll"):
            self.assertIn(marker, css)

        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        self.assertIn(b"__pdfRetryCount", js)
        self.assertIn(b"pdf-page-error", js)
        self.assertNotIn(b"img.src = '/files/books/' + bid;", js)


    def test_v22_mobile_whiteboard_gestures_and_desktop_portal_frame(self):
        cls = self.create_class()
        now = datetime.now().astimezone()
        end = (now + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (now.isoformat(timespec="seconds"), end, cls["id"]))
        self.db.set_setting("whiteboard_enabled", "1")
        student_user = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT OR IGNORE INTO class_members(class_id,user_id) VALUES(?,?)",
            (cls["id"], student_user["id"]))

        status, _h, teacher_page = self.admin.request(
            "GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b'data-can-draw="1"', teacher_page)
        self.assertIn(b'style="pointer-events:auto"', teacher_page)

        student = Client(self.port)
        student.login("student", "student123")
        status, _h, student_page = student.request(
            "GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b'data-can-draw="0"', student_page)
        self.assertIn(b'id="wbZoomIn"', student_page)
        self.assertIn(b'class="board-viewer-hint"', student_page)
        self.assertNotIn(b'id="wbToolPen"', student_page)

        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        for marker in (b"Read-only users may navigate", b"viewPointers",
                       b"wbViewerPointerEnd", b"e.pointerType === 'touch'",
                       b"e.pointerType === 'pen'", b"e.preventDefault()"):
            self.assertIn(marker, js)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b"body.classroom-page #boardCanvas",
                       b"touch-action:none!important",
                       b"body.classroom-page .board-viewer-hint",
                       b"grid-template-columns:220px minmax(0,1fr)",
                       b"max-width:1440px"):
            self.assertIn(marker, css)


    def test_v23_public_desktop_layout_and_centered_pdf_frame(self):
        anon = Client(self.port)
        for path in ("/", "/login"):
            status, _h, body = anon.request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(b'class="layout public-layout"', body)
        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b".layout.public-layout", b"grid-template-columns:repeat(3,minmax(0,1fr))",
                       b".pdf-page-frame", b"justify-content:center!important",
                       b"object-position:center center!important"):
            self.assertIn(marker, css)


    def test_v24_whiteboard_page_fit_hand_tool_and_mobile_toolbar(self):
        cls = self.create_class()
        self.db.set_setting("whiteboard_enabled", "1")
        now = datetime.now().astimezone()
        end = (now + timedelta(hours=1)).isoformat(timespec="seconds")
        self.db.execute(
            "UPDATE classes SET live_started_at=?, live_ends_at=?, live_period=1 WHERE id=?",
            (now.isoformat(timespec="seconds"), end, cls["id"]))
        status, _h, teacher_page = self.admin.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        self.assertIn(b'id="wbToolHand"', teacher_page)
        self.assertIn(b'id="wbToolPen"', teacher_page)
        self.assertIn(b'id="boardInner"', teacher_page)
        self.assertIn(b'class="board-viewer-hint"', teacher_page)

        status, _h, js = self.admin.request("GET", "/static/classroom.js?v=39")
        self.assertEqual(status, 200)
        for marker in (b"function wbFitPdfPage", b"wbObservePdfFrames",
                       b"function wbToolCursor", b"setTool('hand')",
                       b"wbTool === 'hand'", b"orientationchange",
                       b"object-fit', 'fill'",
                       b"inner.style.setProperty('inset', '0 auto auto 0', 'important')",
                       b"wbHost.clientWidth", b"wbHost.clientHeight",
                       b"width', WB_LOGICAL_W + 'px'",
                       b"wbZoom.tx = (parseFloat(view.txr) || 0) * width",
                       b"wbZoom.ty = (parseFloat(view.tyr) || 0) * height",
                       b"dw > m.width", b"dh > m.height",
                       b"var rect = wbHost.getBoundingClientRect()",
                       b"var scaledWidth = WB_LOGICAL_W * total, scaledHeight = WB_LOGICAL_H * total",
                       b"var x = (m.width - scaledWidth) / 2 + wbZoom.tx",
                       b"var y = (m.height - scaledHeight) / 2 + wbZoom.ty",
                       b"var originX = (m.width - oldWidth) / 2 + wbZoom.tx",
                       b"var originY = (m.height - oldHeight) / 2 + wbZoom.ty",
                       b"wbZoom.tx = px - (px - originX) * ratio - baseX",
                       b"wbZoom.ty = py - (py - originY) * ratio - baseY",
                       b"var baseX = (m.width - dw) / 2, baseY = (m.height - dh) / 2",
                       b"Math.min(-baseX, Math.max(baseX, wbZoom.tx))",
                       b"Math.min(-baseY, Math.max(baseY, wbZoom.ty))",
                       b"var WB_ZOOM_MIN = 0.8, WB_ZOOM_MAX = 4",
                       b"Math.max(WB_ZOOM_MIN, parseFloat(view.s) || 1)",
                       b"Math.max(WB_ZOOM_MIN, wbZoom.s * factor)",
                       b"wbZoom.s <= WB_ZOOM_MIN + 0.001",
                       b"wbZoom.s >= WB_ZOOM_MAX - 0.001",
                       b"pinch.d > 0 && d > 0",
                       b"wbZoomStep(d / pinch.d, pinch.cx, pinch.cy)",
                       b"wbZoomStep(distance / viewPinch.d, viewPinch.cx, viewPinch.cy)",
                       b"if (wbTool === 'hand')",
                       b"if (ptrs[e.pointerId]) ptrs[e.pointerId] = {x: e.clientX, y: e.clientY}",
                       b"wbZoom.tx += cx - pinch.cx",
                       b"wbZoom.ty += cy - pinch.cy"):
            self.assertIn(marker, js)

        status, _h, css = self.admin.request("GET", "/static/style.css?v=26")
        self.assertEqual(status, 200)
        for marker in (b"v24 \xe2\x80\x94 unified classroom whiteboard workspace",
                       b"pdf-page-frame", b"aspect-ratio:16/9!important",
                       b"min-width:44px!important", b"board-footer",
                       "v25 — lock the transformed board".encode("utf-8"),
                       b"body.classroom-page .board-inner #boardCanvas",
                       b"width:1600px!important;height:900px!important"):
            self.assertIn(marker, css)
        self.assertNotIn(b"inner.style.inset = 'auto'", js)

if __name__ == "__main__":
    unittest.main()
