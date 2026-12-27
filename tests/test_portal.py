"""End-to-end tests for the school portal (stdlib unittest)."""
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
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
        self.assertIn(f"/files/books/{book['id']}", data["background_html"])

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
        status, _h, body = teacher.request("GET", f"/classroom/{cls['id']}")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('<body class="classroom-page">', html)
        self.assertIn("presencePill", html)
        self.assertIn("tabBtnParticipants", html)
        self.assertIn("tabBtnChat", html)
        self.assertNotIn("presence-list", html)
        self.assertNotIn('class="topbar"', html)
        self.assertNotIn('class="sidebar"', html)
        self.assertNotIn('class="layout"', html)

    def test_font_served_locally(self):
        # Shabnam-FD ships with the portal (no CDN) with a proper MIME.
        anon = Client(self.port)
        status, headers, body = anon.request("GET", "/static/fonts/Shabnam-FD.woff2")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"wOF2"))
        self.assertIn("font/woff2", headers.get("Content-Type", ""))

    def test_recording_delete_removes_file(self):
        cls = self.create_class()
        out = os.path.join(self.tmp.name, "rendered.mp4")
        with open(out, "wb") as fh:
            fh.write(b"x" * 2048)
        cur = self.db.execute(
            "INSERT INTO recordings(class_id,title,source_path,output_path,status,created_by) "
            "VALUES(?,?,?,?,?,?)",
            (cls["id"], "ضبط تست", out, out, "done", 1))
        rec_id = cur.lastrowid
        status, _h, _b = self.admin.form(f"/recordings/{rec_id}/delete", {})
        self.assertIn(status, (200, 302))
        self.assertFalse(os.path.exists(out))
        row = self.db.conn.execute(
            "SELECT * FROM recordings WHERE id=?", (rec_id,)).fetchone()
        self.assertIsNone(row)

    def test_bot_group_and_attendance_send(self):
        cls = self.create_class()
        status, _h, _b = self.admin.form("/recordings/groups/add", {
            "class_id": str(cls["id"]), "platform": "bale",
            "chat_id": "-100999", "title": "گروه ریاضی"})
        self.assertIn(status, (200, 302))
        row = self.db.conn.execute(
            "SELECT * FROM class_bot_groups WHERE class_id=?", (cls["id"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["platform"], "bale")
        self.db.set_setting("bot_bale_token", "TESTTOKEN")
        with mock.patch("portal.app.send_text") as fake_send:
            fake_send.return_value = {"ok": True}
            status, _h, _b = self.admin.form(
                "/recordings/attendance-send", {"class_id": str(cls["id"])})
        self.assertIn(status, (200, 302))
        fake_send.assert_called_once()
        args = fake_send.call_args[0]
        self.assertEqual(args[0], "bale")
        self.assertEqual(args[2], "-100999")
        self.assertIn(cls["title"], args[3])
        logs = self.db.conn.execute("SELECT * FROM bot_send_log").fetchall()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "ok")
        self.assertEqual(logs[0]["kind"], "attendance")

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

    def test_site_sync_pull_upserts_everything(self):
        from portal import site_sync
        self.db.set_setting("bot_telegram_token", "KEEP-ME")
        self.db.set_setting("sync_site_url", "https://site.example.org")
        self.db.set_setting("sync_api_token", "tok123")
        payloads = {
            "teachers": {"teachers": [{"id": 11, "national_id": "0011111111",
                                        "personnel_code": "T101", "full_name": "دبیر ریاضی",
                                        "mobile": "09120000001", "status": 1}]},
            "management": {"management": [{"id": 2, "username": "mgr", "name": "مدیر مدرسه",
                                            "mobile": "09120000002", "status": 1}]},
            "classes": {"classes": [{"id": 5, "name": "ریاضی هفتم", "grade": "هفتم",
                                      "academic_year": "1405-1406", "teacher_name": "دبیر ریاضی"}]},
            "students": {"students": [{"id": 21, "national_id": "0022222222",
                                        "student_code": "S201", "first_name": "علی",
                                        "last_name": "رضایی", "phone": "09120000003",
                                        "class_name": "ریاضی هفتم", "grade_level": "هفتم",
                                        "status": "active"}]},
            "bot-settings": {"settings": {"bale_bot_token": "TOK-BALE",
                                           "telegram_bot_token": "",
                                           "rubika_bot_token": "TOK-RUBIKA"}},
        }

        def fake_fetch(url, token, timeout=30):
            self.assertEqual(token, "tok123")
            return payloads[url.rsplit("/", 1)[-1]]

        with mock.patch.object(site_sync, "fetch_json", side_effect=fake_fetch):
            summary = site_sync.run_site_sync(self.db)
        self.assertEqual(summary["teachers"], 1)
        self.assertEqual(summary["management"], 1)
        self.assertEqual(summary["classes"], 1)
        self.assertEqual(summary["students"], 1)
        self.assertEqual(summary["memberships"], 1)
        teacher = self.db.get_user_by_username("T101")
        self.assertIsNotNone(teacher)
        self.assertEqual(teacher["role"], "teacher")
        mgr = self.db.get_user_by_username("mgr")
        self.assertIsNotNone(mgr)
        self.assertEqual(mgr["role"], "admin")
        stu = self.db.get_user_by_username("S201")
        self.assertIsNotNone(stu)
        self.assertEqual(stu["full_name"], "علی رضایی")
        self.assertEqual(stu["national_id"], "0022222222")
        cls = self.db.conn.execute("SELECT * FROM classes WHERE site_id=5").fetchone()
        self.assertIsNotNone(cls)
        self.assertEqual(cls["teacher_id"], teacher["id"])
        member = self.db.conn.execute(
            "SELECT 1 FROM class_members WHERE class_id=? AND user_id=?",
            (cls["id"], stu["id"])).fetchone()
        self.assertIsNotNone(member)
        s = self.db.get_settings()
        self.assertEqual(s["bot_bale_token"], "TOK-BALE")
        self.assertEqual(s["bot_rubika_token"], "TOK-RUBIKA")
        # an empty site value must never wipe a configured portal token
        self.assertEqual(s["bot_telegram_token"], "KEEP-ME")
        self.assertTrue(s["sync_last_run"])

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

    def test_recording_delay_and_offpeak(self):
        finished = datetime.now().astimezone().replace(second=0, microsecond=0)
        settings = {"recording_offpeak_start": "", "recording_offpeak_end": ""}
        scheduled = compute_scheduled_at(finished, 45, settings)
        self.assertGreaterEqual((scheduled - finished).total_seconds(), 44 * 60)

        # off-peak window: 22:00-06:00; finished 10:00 + 0 delay -> next 22:00
        settings2 = {"recording_offpeak_start": "22:00", "recording_offpeak_end": "06:00"}
        morning = finished.replace(hour=10, minute=0)
        scheduled2 = compute_scheduled_at(morning, 0, settings2)
        self.assertEqual(scheduled2.hour, 22)
        self.assertGreater(scheduled2, morning)

        # queue: not due before its time; deferred while a class is live
        self.db.set_setting("recording_delay_minutes", "30")
        self.db.set_setting("recording_offpeak_start", "")
        self.db.set_setting("recording_offpeak_end", "")
        src = os.path.join(self.tmp.name, "lesson.webm")
        open(src, "wb").write(b"fake-webm")  # test fixture file
        job_id = queue_recording(self.db, title="lesson", source_path=src)
        self.assertIsNone(next_due_job(self.db))
        self.db.execute(
            "UPDATE recordings SET scheduled_at=? WHERE id=?",
            ((datetime.now().astimezone() - timedelta(minutes=1)).isoformat(), job_id))
        # simulate a live class heartbeat -> must defer
        cls = self.create_class()
        student = self.db.get_user_by_username("student")
        self.db.execute(
            "INSERT INTO attendance(class_id,user_id,date,first_seen,last_seen) VALUES(?,?,?,?,?)",
            (cls["id"], student["id"], today_str(),
             datetime.now().astimezone().isoformat(), datetime.now().astimezone().isoformat()))
        self.assertIsNone(next_due_job(self.db))
        # class ended (stale heartbeat) -> job is due
        self.db.execute("UPDATE attendance SET last_seen='2000-01-01T00:00:00+00:00'")
        job = next_due_job(self.db)
        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        out_dir = os.path.join(self.tmp.name, "out")
        self.assertTrue(render_job(self.db, job, out_dir))
        done = self.db.conn.execute("SELECT * FROM recordings WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertTrue(os.path.isfile(done["output_path"]))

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


if __name__ == "__main__":
    unittest.main()
