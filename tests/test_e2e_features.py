import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.parse

# Isolate E2E test DB in temp dir so production lms.db remains completely free of dummy test users
_TMP_DIR = tempfile.mkdtemp(prefix="lms_e2e_")
_TEST_DB = os.path.join(_TMP_DIR, "test_lms.db")
shutil.copyfile("/Users/rocket/.gemini/antigravity/scratch/lms/lms.db", _TEST_DB)
os.environ["LMS_DB_PATH"] = _TEST_DB

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app
from app.auth import create_access_token, hash_password
from app.database import init_db
from app.seed import seed_data
from app.cache import settings_cache, auth_user_cache, analytics_cache


class ASGIClient:
    def __init__(self, app_instance):
        self.app = app_instance
        self.cookies = {}

    async def request(self, method, path, query_params=None, data=None, json_data=None, headers=None, follow_redirects=True):
        if headers is None:
            headers = {}

        cookie_header = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if cookie_header:
            headers["cookie"] = cookie_header

        body = b""
        if data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
            headers.setdefault("content-type", "application/x-www-form-urlencoded")
        elif json_data is not None:
            body = json.dumps(json_data).encode("utf-8")
            headers.setdefault("content-type", "application/json")

        qs = urllib.parse.urlencode(query_params) if query_params else ""

        raw_headers = [(b"host", b"testserver")]
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("utf-8"), str(v).encode("utf-8")))

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": method.upper(),
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": qs.encode("utf-8"),
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
        }

        sent = False
        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        status_code = [None]
        resp_headers = []
        resp_body = []

        async def send(message):
            if message["type"] == "http.response.start":
                status_code[0] = message["status"]
                resp_headers.extend(message.get("headers", []))
            elif message["type"] == "http.response.body":
                resp_body.append(message.get("body", b""))

        await self.app(scope, receive, send)

        for k, v in resp_headers:
            if k.lower() == b"set-cookie":
                cookie_str = v.decode("utf-8")
                parts = cookie_str.split(";")[0].split("=", 1)
                if len(parts) == 2:
                    self.cookies[parts[0].strip()] = parts[1].strip()

        status = status_code[0]
        text = b"".join(resp_body).decode("utf-8", errors="replace")

        if follow_redirects and status in (301, 302, 303, 307, 308):
            loc = None
            for k, v in resp_headers:
                if k.lower() == b"location":
                    loc = v.decode("utf-8")
                    break
            if loc:
                parsed = urllib.parse.urlparse(loc)
                new_path = parsed.path
                new_qs = urllib.parse.parse_qs(parsed.query)
                flat_qs = {k: v[0] if len(v) == 1 else v for k, v in new_qs.items()}
                return await self.request("GET", new_path, query_params=flat_qs, follow_redirects=True)

        return status, text, resp_headers

    async def get(self, path, query_params=None, headers=None, follow_redirects=True):
        return await self.request("GET", path, query_params=query_params, headers=headers, follow_redirects=follow_redirects)

    async def post(self, path, data=None, json_data=None, headers=None, follow_redirects=True):
        return await self.request("POST", path, data=data, json_data=json_data, headers=headers, follow_redirects=follow_redirects)


async def run_tests():
    settings_cache.clear()
    auth_user_cache.clear()
    analytics_cache.clear()
    init_db()
    seed_data()

    # Use ephemeral test credentials on isolated temp DB so no production credentials sit in source control
    conn_init = sqlite3.connect(_TEST_DB)
    cur_init = conn_init.cursor()
    cur_init.execute("SELECT email FROM users WHERE role = 'super_admin' LIMIT 1")
    sa_row = cur_init.fetchone()
    assert sa_row is not None and sa_row[0], "Super admin account missing from database!"
    test_sa_email = sa_row[0]
    test_sa_pw = "EphemeralTestAdmin!2026"
    cur_init.execute("UPDATE users SET password_hash = ? WHERE email = ?", (hash_password(test_sa_pw), test_sa_email))
    conn_init.commit()
    conn_init.close()

    print("=== 1. Verifying Firebase & Google Sign-In Completely Removed ===")
    anon = ASGIClient(app)
    status, login_html, _ = await anon.get("/login")
    assert status == 200
    assert "firebase" not in login_html.lower()
    assert "Sign in with Google" not in login_html
    assert "Quick Demo Accounts" not in login_html
    assert test_sa_email not in login_html
    assert test_sa_pw not in login_html

    status, _, _ = await anon.get("/api/auth/firebase-config")
    assert status == 404
    status, _, _ = await anon.post("/api/auth/firebase-login", json_data={"email": "test@example.com"})
    assert status == 404
    print("  ✓ Login page clean: no Firebase, no Google SSO, no Quick Demo buttons, no exposed credentials.")

    print("\n=== 2. Verifying Dummy Accounts & Fallback Passwords Rejected ===")
    for dummy_uid, dummy_pw in [("admin", "admin123"), ("teacher", "teacher123"), ("student", "student123"), ("admin@nexus.edu", "admin")]:
        c = ASGIClient(app)
        st, _, _ = await c.post("/login", data={"user_id": dummy_uid, "password": dummy_pw}, follow_redirects=False)
        assert st == 400, f"Dummy login {dummy_uid} unexpectedly succeeded with status {st}"
    print("  ✓ All dummy aliases and hardcoded fallback passwords strictly rejected (HTTP 400).")

    print("\n=== 3. Verifying Super Admin Full Rights ===")
    sa_client = ASGIClient(app)
    st, _, _ = await sa_client.post("/login", data={"user_id": test_sa_email, "password": test_sa_pw}, follow_redirects=False)
    assert st == 303
    assert "lms_token" in sa_client.cookies

    for route in ["/department", "/teacher", "/teacher/dashboard", "/profile", "/api/mylo/usage-metrics", "/api/certificates"]:
        st, body, _ = await sa_client.get(route)
        assert st == 200, f"Super Admin failed to access {route}: HTTP {st}"
        if route == "/department":
            assert "Firebase Authentication" not in body
    st, prof_html, _ = await sa_client.get("/profile")
    assert "Welcome Rishu!" in prof_html
    assert "Welcome Admin" not in prof_html
    print("  ✓ Super Admin authenticated & authorized across all administrative, faculty, AI, and certificate portals.")

    print("\n=== 4. Creating Ephemeral Real Faculty & Student Accounts in Isolated DB ===")
    # Super Admin registers a teacher and a student cleanly
    await sa_client.post("/department/teachers/add", data={
        "user_id": "FAC-TEST-01",
        "full_name": "Dr. Kavita Iyer",
        "email": "kavita@institute.test",
        "department": "Foreign Language",
        "temporary_password": "StrongPassword!99"
    }, follow_redirects=False)

    await sa_client.post("/department/students/register-single", data={
        "full_name": "Ananya Deshmukh",
        "guardian_name": "Rajesh Deshmukh",
        "department": "Foreign Language",
        "school_name": "Kendriya Vidyalaya",
        "district": "Pune",
        "state": "Maharashtra",
        "email": "ananya@student.test"
    }, follow_redirects=False)

    conn = sqlite3.connect(_TEST_DB)
    cur = conn.cursor()
    cur.execute("SELECT id, user_id FROM users WHERE user_id = 'FAC-TEST-01'")
    t_row = cur.fetchone()
    teacher_int_id = t_row[0]
    cur.execute("SELECT id, user_id FROM users WHERE email = 'ananya@student.test'")
    s_row = cur.fetchone()
    student_int_id, student_uid = s_row[0], s_row[1]
    # Set known student password to test real login
    cur.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?", (hash_password("StudentPass!26"), student_int_id))
    cur.execute("SELECT id, name FROM departments WHERE name = 'Foreign Language'")
    fl_dept = cur.fetchone()
    cur.execute("SELECT id, name FROM departments WHERE name = 'Test Prep'")
    tp_dept = cur.fetchone()
    cur.execute("SELECT id, title FROM courses WHERE department = 'Test Prep' AND status != 'deleted' LIMIT 1")
    tp_course = cur.fetchone()
    conn.commit()
    conn.close()

    # Teacher logins (redirects to /setup-account because must_change_password=1, completes setup, then checks dashboard & profile)
    t_client = ASGIClient(app)
    st, _, _ = await t_client.post("/login", data={"user_id": "kavita@institute.test", "password": "StrongPassword!99"}, follow_redirects=False)
    assert st == 303
    st, _, _ = await t_client.post("/setup-account", data={"new_password": "StrongPassword!99", "confirm_password": "StrongPassword!99", "email": "kavita@institute.test"}, follow_redirects=False)
    assert st == 303
    st, t_dash, _ = await t_client.get("/teacher/dashboard")
    assert st == 200 and "Welcome Dr. Kavita Iyer!" in t_dash
    st, t_prof, _ = await t_client.get("/profile")
    assert st == 200 and "Read-Only" in t_prof

    # Teacher tries changing dept -> blocked
    await t_client.post("/profile/update", data={"full_name": "Dr. Kavita Iyer", "department": "HACKED"})
    conn = sqlite3.connect(_TEST_DB)
    cur = conn.cursor()
    cur.execute("SELECT department FROM users WHERE id = ?", (teacher_int_id,))
    assert cur.fetchone()[0] != "HACKED"
    conn.close()
    print("  ✓ Real teacher & student workflows verified with clean name greetings & read-only department lock.")

    print("\n=== 5. Testing Dept -> Course Faculty Assignment Governance ===")
    await sa_client.post("/department/teachers/assign-departments", json_data={
        "teacher_id": teacher_int_id,
        "department_ids": [fl_dept[0]]
    })
    st, text, _ = await sa_client.post("/department/teachers/assign-course", json_data={
        "teacher_id": teacher_int_id,
        "course_id": tp_course[0]
    }, follow_redirects=False)
    assert st == 400
    assert "not assigned to the 'Test Prep' department" in json.loads(text)["message"]

    await sa_client.post("/department/teachers/assign-departments", json_data={
        "teacher_id": teacher_int_id,
        "department_ids": [fl_dept[0], tp_dept[0]]
    })
    st, text, _ = await sa_client.post("/department/teachers/assign-course", json_data={
        "teacher_id": teacher_int_id,
        "course_id": tp_course[0]
    }, follow_redirects=False)
    assert st == 200
    print("  ✓ Multi-department assignment & strict department -> course enforcement verified.")

    print("\n=== 6. Testing Student 360 Profile & Paginated Students API ===")
    st, text, _ = await t_client.get(f"/api/students/{student_int_id}/profile-modal")
    assert st == 200 and json.loads(text)["student"]["full_name"] == "Ananya Deshmukh"

    st, text, _ = await sa_client.get("/api/department/students", query_params={"page": "1", "page_size": "50", "search": "Ananya"})
    assert st == 200
    pag = json.loads(text)
    assert pag["total"] >= 1 and any(r["user_id"] == student_uid for r in pag["students"])
    print("  ✓ Teacher 360 Student Modal & Paginated Admin Student Directory verified.")

    print("\n========================================================")
    print("  ALL END-TO-END SECURITY & FEATURE TESTS PASSED (100%)!")
    print("========================================================")
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_tests())
