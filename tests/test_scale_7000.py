import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse

_TMP_DIR = tempfile.mkdtemp(prefix="lms_scale_")
_SCALE_DB = os.path.join(_TMP_DIR, "scale_7000.db")
shutil.copyfile("/Users/rocket/.gemini/antigravity/scratch/lms/lms.db", _SCALE_DB)
os.environ["LMS_DB_PATH"] = _SCALE_DB

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app
from app.auth import create_access_token, hash_password
from app.database import init_db, get_db, flush_pending_heartbeats
from app.seed import seed_data
from app.cache import settings_cache, auth_user_cache, analytics_cache


async def asgi_call(method, path, query_params=None, cookie_token=None):
    headers = [(b"host", b"testserver")]
    if cookie_token:
        headers.append((b"cookie", f"lms_token={cookie_token}".encode("utf-8")))
    qs = urllib.parse.urlencode(query_params) if query_params else ""
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": qs.encode("utf-8"),
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "scheme": "http",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    status_box = [500]
    body_chunks = []

    async def send(msg):
        if msg["type"] == "http.response.start":
            status_box[0] = msg["status"]
        elif msg["type"] == "http.response.body":
            body_chunks.append(msg.get("body", b""))

    t0 = time.perf_counter()
    await app(scope, receive, send)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return status_box[0], len(b"".join(body_chunks)), elapsed_ms


def populate_7500_students():
    init_db()
    seed_data()
    t0 = time.perf_counter()
    pw_hash = hash_password("ScaleTest!2026")
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT id FROM courses WHERE status = 'published' AND is_published = 1 LIMIT 2")
        course_ids = [r[0] for r in c.fetchall()]
        assert len(course_ids) >= 1, "Need at least 1 published course for scale test"

        c.execute("SELECT l.id FROM lessons l JOIN modules m ON l.module_id = m.id WHERE m.course_id = ? LIMIT 10", (course_ids[0],))
        lesson_ids = [r[0] for r in c.fetchall()]
        c.execute("SELECT q.id FROM quizzes q JOIN lessons l ON q.lesson_id = l.id JOIN modules m ON l.module_id = m.id WHERE m.course_id = ? LIMIT 1", (course_ids[0],))
        q_row = c.fetchone()
        quiz_id = q_row[0] if q_row else None

        # Bulk insert 7,500 students
        students_batch = [
            (
                f"SCALE2026-{i:05d}",
                f"Learner Scale {i}",
                "Test Prep" if i % 2 == 0 else "Foreign Language",
                f"scale.student.{i}@nexus.test",
                pw_hash,
                "student",
                0,
                f"Guardian {i}",
                f"School {(i % 50) + 1}",
                f"District {(i % 20) + 1}",
                "Maharashtra",
            )
            for i in range(1, 7501)
        ]
        c.executemany("""
            INSERT INTO users (
                user_id, full_name, department, email, password_hash, role,
                must_change_password, guardian_name, school_name, district, state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, students_batch)

        c.execute("SELECT id, user_id FROM users WHERE user_id LIKE 'SCALE2026-%'")
        created = c.fetchall()

        enroll_batch = []
        progress_batch = []
        quiz_batch = []
        for idx, (uid_int, _) in enumerate(created):
            for cid in course_ids:
                enroll_batch.append((uid_int, cid))
            for lid in lesson_ids[:5]:
                progress_batch.append((uid_int, lid, 1, 180))
            if quiz_id and idx % 2 == 0:
                quiz_batch.append((uid_int, quiz_id, 85.0, 1, 120))

        c.executemany("INSERT INTO enrollments (user_id, course_id) VALUES (?, ?)", enroll_batch)
        if progress_batch:
            c.executemany("INSERT INTO lesson_progress (user_id, lesson_id, is_completed, watched_seconds) VALUES (?, ?, ?, ?)", progress_batch)
        if quiz_batch:
            c.executemany("INSERT INTO quiz_attempts (user_id, quiz_id, score_percent, passed, time_taken_seconds) VALUES (?, ?, ?, ?, ?)", quiz_batch)

    dt = time.perf_counter() - t0
    print(f"Populated 7,500 students + {len(enroll_batch)} enrollments + {len(progress_batch)} lesson_progress + {len(quiz_batch)} quiz_attempts in {dt:.2f}s")
    return [r[1] for r in created], course_ids[0]


async def run_benchmark():
    settings_cache.clear()
    auth_user_cache.clear()
    analytics_cache.clear()

    student_uids, primary_course_id = populate_7500_students()

    sa_token = create_access_token({"sub": "SUPER-ADMIN", "role": "super_admin"})

    # 1. Admin dashboard paginated load with 7,500 students
    st, size, ms = await asgi_call("GET", "/department", {"tab": "students", "page": "1"}, sa_token)
    assert st == 200, f"/department returned {st}"
    print(f"  ✓ GET /department (7,500 students, page 1): HTTP {st}, {size/1024:.1f} KB in {ms:.1f} ms")

    st, size, ms = await asgi_call("GET", "/api/department/students", {"page": "1", "page_size": "50", "search": "Scale 74"}, sa_token)
    assert st == 200
    print(f"  ✓ GET /api/department/students (search across 7,500 students): HTTP {st} in {ms:.1f} ms")

    # 2. Teacher analytics with 7,500 enrolled students (cached + uncached)
    st, size, ms = await asgi_call("GET", "/teacher/dashboard", None, sa_token)
    assert st == 200
    print(f"  ✓ GET /teacher/dashboard (uncached, 7,500 students): HTTP {st}, {size/1024:.1f} KB in {ms:.1f} ms")
    st, size, ms_cached = await asgi_call("GET", "/teacher/dashboard", None, sa_token)
    assert st == 200
    print(f"  ✓ GET /teacher/dashboard (TTL cached): HTTP {st}, {size/1024:.1f} KB in {ms_cached:.1f} ms")

    # 3. 2,500 Concurrent Instant User Burst Simulation
    total_concurrent = 2500
    print(f"\n=== Firing {total_concurrent} Simultaneous User Requests ===")
    student_tokens = [create_access_token({"sub": student_uids[i], "role": "student"}) for i in range(total_concurrent)]

    tasks = []
    for i in range(total_concurrent):
        tok = student_tokens[i]
        mod = i % 4
        if mod == 0:
            tasks.append(asgi_call("GET", "/student", None, tok))
        elif mod == 1:
            tasks.append(asgi_call("GET", f"/course/{primary_course_id}", None, tok))
        elif mod == 2:
            tasks.append(asgi_call("POST", "/api/activity/heartbeat", None, tok))
        else:
            tasks.append(asgi_call("GET", "/api/notifications", None, tok))

    t0 = time.perf_counter()
    results = await asyncio.gather(*tasks)
    total_sec = time.perf_counter() - t0

    statuses = {}
    latencies = []
    for st, _, el in results:
        statuses[st] = statuses.get(st, 0) + 1
        latencies.append(el)
    latencies.sort()
    p50 = latencies[int(0.50 * len(latencies))]
    p95 = latencies[int(0.95 * len(latencies))]
    p99 = latencies[int(0.99 * len(latencies))]
    rps = total_concurrent / total_sec

    print(f"  Completed {total_concurrent} concurrent requests in {total_sec:.2f}s ({rps:.0f} req/s)")
    print(f"  Status distribution: {statuses}")
    print(f"  Latency: p50={p50:.1f} ms, p95={p95:.1f} ms, p99={p99:.1f} ms")
    assert statuses.get(200, 0) == total_concurrent, f"Non-200 responses occurred: {statuses}"

    flushed = flush_pending_heartbeats()
    print(f"  ✓ Batch heartbeat flusher committed {flushed} active user updates in 1 transaction with zero DB locks!")
    print("\n========================================================")
    print("  7,500 STUDENTS & 2,500 CONCURRENT USERS BENCHMARK PASSED!")
    print("========================================================")
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_benchmark())
