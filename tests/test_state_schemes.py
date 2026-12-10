import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid

_TMP_DIR = tempfile.mkdtemp(prefix="lms_state_test_")
_TEST_DB = os.path.join(_TMP_DIR, "test_state.db")
shutil.copyfile("/Users/rocket/.gemini/antigravity/scratch/lms/lms.db", _TEST_DB)
os.environ["LMS_DB_PATH"] = _TEST_DB

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app
from app.auth import hash_password
from app.database import init_db, upsert_state_config
from app.seed import seed_data
from app.cache import settings_cache, auth_user_cache, analytics_cache
from tests.test_e2e_features import ASGIClient


async def run_state_tests():
    settings_cache.clear()
    auth_user_cache.clear()
    analytics_cache.clear()
    init_db()
    seed_data()

    # Prepare isolated super admin login
    conn = sqlite3.connect(_TEST_DB)
    cur = conn.cursor()
    cur.execute("SELECT email FROM users WHERE role = 'super_admin' LIMIT 1")
    sa_email = cur.fetchone()[0]
    sa_pw = "EphemeralStateAdmin!26"
    cur.execute("UPDATE users SET password_hash = ? WHERE email = ?", (hash_password(sa_pw), sa_email))
    cur.execute("SELECT id, title, code FROM courses WHERE status = 'published' AND is_published = 1 ORDER BY id ASC")
    courses = cur.fetchall()
    assert len(courses) >= 3, f"Need at least 3 published courses, found {len(courses)}"
    c_punjab = courses[0][0]
    c_uk = courses[1][0]
    c_mh = courses[2][0]
    conn.commit()
    conn.close()

    sa = ASGIClient(app)
    st, _, _ = await sa.post("/login", data={"user_id": sa_email, "password": sa_pw}, follow_redirects=False)
    assert st == 303

    print("=== 1. Super Admin Maps Courses Across States ===")
    st, res, _ = await sa.post("/department/states/map-courses", json_data={"state_name": "Punjab", "course_ids": [c_punjab]})
    assert st == 200 and len(json.loads(res)["mapped_courses"]) == 1
    st, res, _ = await sa.post("/department/states/map-courses", json_data={"state_name": "Uttarakhand", "course_ids": [c_uk]})
    assert st == 200 and len(json.loads(res)["mapped_courses"]) == 1
    st, res, _ = await sa.post("/department/states/map-courses", json_data={"state_name": "Maharashtra", "course_ids": [c_mh]})
    assert st == 200 and len(json.loads(res)["mapped_courses"]) == 1
    print(f"  ✓ Mapped Punjab -> #{c_punjab}, Uttarakhand -> #{c_uk}, Maharashtra -> #{c_mh}")

    print("\n=== 2. Student Signup Filters Courses Strictly by State ===")
    anon = ASGIClient(app)
    st, signup_html, _ = await anon.get("/signup")
    assert st == 200 and "Select Your State" in signup_html and "My course is not listed" in signup_html

    for state_name, expected_cid, unexpected_cid in [
        ("Punjab", c_punjab, c_uk),
        ("Uttarakhand", c_uk, c_punjab),
        ("Maharashtra", c_mh, c_punjab),
    ]:
        st, body, _ = await anon.get(f"/api/public/states/{state_name}/courses")
        assert st == 200
        ids = [c["id"] for c in json.loads(body)["courses"]]
        assert expected_cid in ids and unexpected_cid not in ids
    print("  ✓ Public state course lookup strictly isolates state-specific programs.")

    # Attempt cross-state bypass signup (Punjab student requesting Uttarakhand course) -> Rejected
    bypass_client = ASGIClient(app)
    st, body, _ = await bypass_client.post("/signup", data={
        "full_name": "Cross State Bypass",
        "email": "bypass.state@student.test",
        "state": "Punjab",
        "course_id": str(c_uk),
        "password": "Password!123",
        "confirm_password": "Password!123"
    }, follow_redirects=False)
    assert st == 400 and "not available for Punjab" in body
    print("  ✓ Cross-state course signup strictly blocked (HTTP 400).")

    print("\n=== 3. Optional UDISE + Admin Approval Gate + State Branding Rules ===")
    # Punjab student signs up BEFORE branding logo/banner are uploaded AND leaves UDISE blank
    pj_student = ASGIClient(app)
    st, _, _ = await pj_student.post("/signup", data={
        "full_name": "Harpreet Singh",
        "email": "harpreet.pj@student.test",
        "state": "Punjab",
        "course_id": str(c_punjab),
        "udise_code": "",
        "password": "Password!123",
        "confirm_password": "Password!123"
    }, follow_redirects=False)
    assert st == 303

    # Before Admin approval: student sees "Waiting for approval" and CANNOT view courses or content
    st, pj_dash_pending, _ = await pj_student.get("/student")
    assert st == 200
    assert "Welcome Harpreet Singh!" in pj_dash_pending
    assert "Waiting for approval" in pj_dash_pending
    assert "Start Course" not in pj_dash_pending and "Continue Learning" not in pj_dash_pending

    # Direct access to course player & content APIs strictly blocked while pending approval
    st, blocked_course_html, _ = await pj_student.get(f"/course/{c_punjab}")
    assert st == 403 and "Waiting for Approval" in blocked_course_html
    st, _, _ = await pj_student.post("/api/quiz/1/start")
    assert st == 403

    # Profile also shows "Waiting for approval" and lets student leave UDISE blank cleanly
    st, prof_pending_html, _ = await pj_student.get("/profile")
    assert st == 200 and "Waiting for approval" in prof_pending_html and "UDISE No." in prof_pending_html
    st, _, _ = await pj_student.post("/profile/update", data={"full_name": "Harpreet Singh", "udise_code": ""}, follow_redirects=False)
    assert st == 303

    # Ensure neither state logo <img> nor state banner background-image is shown when NOT uploaded
    assert "/static/uploads/states/" not in pj_dash_pending
    assert 'alt="Punjab Logo"' not in pj_dash_pending
    assert 'alt="Punjab Scheme Logo"' not in pj_dash_pending
    assert "background-image: url(" not in pj_dash_pending
    print("  ✓ Optional blank UDISE & pre-approval 'Waiting for approval' block (HTTP 403) + hidden state branding verified.")

    # Super Admin inspects Pending Approvals queue and approves Harpreet Singh
    st, pend_json, _ = await sa.get("/api/department/pending-approvals")
    assert st == 200
    pend_rows = json.loads(pend_json)["students"]
    harpreet_row = next((r for r in pend_rows if r["email"] == "harpreet.pj@student.test"), None)
    assert harpreet_row is not None and harpreet_row["requested_course_id"] == c_punjab

    st, appr_res, _ = await sa.post(f"/department/students/{harpreet_row['user_id']}/approve", json_data={})
    assert st == 200 and json.loads(appr_res)["student"]["approval_status"] == "approved"

    # Now Harpreet Singh sees the course & can open course content
    st, pj_dash_approved, _ = await pj_student.get("/student")
    assert st == 200 and "Waiting for approval" not in pj_dash_approved
    st, course_ok_html, _ = await pj_student.get(f"/course/{c_punjab}")
    assert st == 200 and "Waiting for Approval" not in course_ok_html
    print("  ✓ Admin approval unlocks student's course dashboard & /course content.")

    # Now Super Admin configures Punjab colour scheme, logo, and banner
    upsert_state_config(
        state_name="Punjab",
        scheme_title="Punjab Mission Excellence",
        banner_url="/static/uploads/states/punjab_test_banner.png",
        logo_url="/static/uploads/states/punjab_test_logo.png",
        primary_color="#b91c1c",
        secondary_color="#f59e0b",
        welcome_message="Welcome to Punjab State Learning Portal!"
    )
    st, pj_dash_after, _ = await pj_student.get("/student")
    assert st == 200
    assert "/static/uploads/states/punjab_test_banner.png" in pj_dash_after
    assert "/static/uploads/states/punjab_test_logo.png" in pj_dash_after
    assert "#b91c1c" in pj_dash_after and "#f59e0b" in pj_dash_after
    assert "Punjab Mission Excellence" in pj_dash_after
    print("  ✓ Uploaded state banner, state logo, and colour scheme render dynamically for Punjab student.")

    print("\n=== 4. 'My course is not listed' -> Approval + Global Pool Visibility & Rejection Check ===")
    gp_student = ASGIClient(app)
    st, _, _ = await gp_student.post("/signup", data={
        "full_name": "Meera Nair",
        "email": "meera.gp@student.test",
        "state": "Kerala",
        "course_id": "unlisted",
        "password": "Password!123",
        "confirm_password": "Password!123"
    }, follow_redirects=False)
    assert st == 303

    # Before approval: waiting for approval
    st, gp_wait, _ = await gp_student.get("/student")
    assert st == 200 and "Waiting for approval" in gp_wait

    # Approve Meera -> enters active Global Pool (no course assigned yet)
    st, pend_json2, _ = await sa.get("/api/department/pending-approvals")
    meera_row = next(r for r in json.loads(pend_json2)["students"] if r["email"] == "meera.gp@student.test")
    st, _, _ = await sa.post(f"/department/students/{meera_row['user_id']}/approve", json_data={})
    assert st == 200

    st, gp_dash, _ = await gp_student.get("/student")
    assert st == 200 and "Global Pool" in gp_dash and "No Course Assigned Yet" in gp_dash

    # Super Admin inspects Global Pool API & Unassigned Filter
    st, gp_json, _ = await sa.get("/api/department/global-pool-students")
    assert st == 200
    gp_data = json.loads(gp_json)
    assert any(r["email"] == "meera.gp@student.test" and r["signup_course_unlisted"] == 1 for r in gp_data["students"])

    st, dept_unassigned_html, _ = await sa.get("/department", query_params={"tab": "students", "unassigned_only": "1"})
    assert st == 200 and "Meera Nair" in dept_unassigned_html and "Unassigned (Global Pool)" in dept_unassigned_html

    # Verify reject flow keeps course blocked
    rej_student = ASGIClient(app)
    st, _, _ = await rej_student.post("/signup", data={
        "full_name": "Test Rejected Student",
        "email": "rej.student@student.test",
        "state": "Punjab",
        "course_id": str(c_punjab),
        "password": "Password!123",
        "confirm_password": "Password!123"
    }, follow_redirects=False)
    assert st == 303
    st, pend_json3, _ = await sa.get("/api/department/pending-approvals")
    rej_row = next(r for r in json.loads(pend_json3)["students"] if r["email"] == "rej.student@student.test")
    st, _, _ = await sa.post(f"/department/students/{rej_row['user_id']}/reject", json_data={})
    assert st == 200
    st, rej_dash, _ = await rej_student.get("/student")
    assert st == 200 and "Account Approval Declined" in rej_dash
    st, _, _ = await rej_student.get(f"/course/{c_punjab}")
    assert st == 403
    print("  ✓ Global Pool approval & rejection access gating verified.")

    print("\n=== 5. State & Program-Wise Dashboards ===")
    st, sp_html, _ = await sa.get("/department", query_params={"tab": "state-programs"})
    assert st == 200
    assert "1. Total Programs &amp; Students — State-Wise Summary" in sp_html or "Total Programs &amp; Students" in sp_html
    assert "2. State Program-Wise Breakdown" in sp_html
    assert "Punjab" in sp_html
    assert "Kerala" in sp_html

    # Filtered single-state dashboard
    st, pj_sp_html, _ = await sa.get("/department", query_params={"tab": "state-programs", "state_filter": "Punjab"})
    assert st == 200 and "Punjab" in pj_sp_html
    print("  ✓ Separate State & Program-Wise Dashboards render total programs state-wise & students per program.")

    print("\n========================================================")
    print("  ALL STATE SCHEMES, SIGNUP & DASHBOARD TESTS PASSED!")
    print("========================================================")
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_state_tests())
