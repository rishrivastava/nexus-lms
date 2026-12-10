from fastapi import APIRouter, Request, Form, UploadFile, File, HTTPException, status, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from app.templates_config import templates
from app.database import (
    get_db, get_read_db, UPLOAD_DIR, log_audit, notify_users,
    get_live_classes_for_course, get_department_by_name, get_all_departments,
    get_course_answer_sheet_submissions, evaluate_answer_sheet_submission,
    get_teacher_pending_answer_sheets, complete_answer_sheet_evaluation,
    create_teacher_mentoring_request, get_teacher_mentoring_sessions,
    complete_mentoring_session, is_ans_writing_enabled_for_course,
    is_ans_writing_enabled_for_department, map_course_to_states, get_course_states_map
)
from app.auth import get_current_user, ADMIN_ROLES
from app.cache import analytics_cache
from app.gemini_service import generate_ai_quiz
import os
import shutil
import uuid
import io
import csv
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from typing import Optional, List

router = APIRouter()

def require_teacher_or_admin(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    if user["must_change_password"]:
        raise HTTPException(status_code=303, headers={"Location": "/setup-account"})
    if user["role"] == "student":
        raise HTTPException(status_code=303, headers={"Location": "/student"})
    if user["role"] != "teacher" and user["role"] not in ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only teachers or administrators can access this area.")
    return user

@router.get("/teacher", response_class=HTMLResponse)
@router.get("/teacher/studio", response_class=HTMLResponse)
async def teacher_dashboard(request: Request):
    """Teacher Studio - Central workspace for managing courses, content & quizzes."""
    user = require_teacher_or_admin(request)
    is_admin_user = user["role"] in ADMIN_ROLES
    
    with get_read_db() as conn:
        cursor = conn.cursor()
        
        # If admin, can view all courses; if teacher, strictly their assigned courses
        if is_admin_user:
            cursor.execute("""
                SELECT c.*, u.full_name as teacher_name,
                       (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as enrolled_count,
                       (SELECT COUNT(*) FROM lessons l JOIN modules m ON l.module_id = m.id WHERE m.course_id = c.id) as lesson_count
                FROM courses c
                JOIN users u ON c.teacher_id = u.id
                WHERE c.status != 'deleted'
                ORDER BY c.created_at DESC
            """)
        else:
            # Teachers can only view their explicitly assigned classes/courses
            cursor.execute("""
                SELECT c.*, u.full_name as teacher_name,
                       (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as enrolled_count,
                       (SELECT COUNT(*) FROM lessons l JOIN modules m ON l.module_id = m.id WHERE m.course_id = c.id) as lesson_count
                FROM courses c
                JOIN users u ON c.teacher_id = u.id
                WHERE c.teacher_id = ? AND c.status != 'deleted'
                ORDER BY c.created_at DESC
            """, (user["id"],))
            
        courses = [dict(c) for c in cursor.fetchall()]

        # Student queries visible to teachers (filtered by department bucket)
        user_dept = user.get("department") or ""
        if is_admin_user or not user_dept:
            cursor.execute("""
                SELECT * FROM support_queries 
                WHERE visibility = 'teachers_and_admin' 
                ORDER BY created_at DESC 
                LIMIT 50
            """)
        else:
            cursor.execute("""
                SELECT sq.* FROM support_queries sq
                JOIN users u ON sq.user_id = u.user_id
                WHERE sq.visibility = 'teachers_and_admin' AND u.department = ?
                ORDER BY sq.created_at DESC 
                LIMIT 50
            """, (user_dept,))
        student_queries = [dict(q) for q in cursor.fetchall()]
        open_student_queries = sum(1 for q in student_queries if q["status"] == "open")

        # Department info & branding
        dept_info = get_department_by_name(user.get("department") or "Foreign Language")
        all_departments = get_all_departments()

        # Teacher live classes
        if is_admin_user:
            cursor.execute("""
                SELECT lc.*, c.title as course_title, c.code as course_code,
                       (SELECT COUNT(*) FROM live_class_questions WHERE live_class_id = lc.id) as question_count
                FROM live_classes lc
                JOIN courses c ON lc.course_id = c.id
                ORDER BY lc.scheduled_at ASC
                LIMIT 100
            """)
        else:
            cursor.execute("""
                SELECT lc.*, c.title as course_title, c.code as course_code,
                       (SELECT COUNT(*) FROM live_class_questions WHERE live_class_id = lc.id) as question_count
                FROM live_classes lc
                JOIN courses c ON lc.course_id = c.id
                WHERE lc.teacher_id = ?
                ORDER BY lc.scheduled_at ASC
                LIMIT 100
            """, (user["id"],))
        teacher_live_classes = [dict(r) for r in cursor.fetchall()]

        # Pending answer copy submissions for teacher's review
        ans_writing_enabled = is_ans_writing_enabled_for_department(dept_info.get("name") if dept_info else user.get("department")) if not is_admin_user else True
        pending_answer_sheets = get_teacher_pending_answer_sheets(user["id"]) if ans_writing_enabled else []

        # 1-on-1 mentoring sessions assigned to or initiated by this teacher
        mentoring_sessions = get_teacher_mentoring_sessions(user["id"])

        # Paginated/capped enrolled students list (prevents 7,000+ DOM node freeze in browser)
        if is_admin_user:
            cursor.execute("""
                SELECT COUNT(DISTINCT e.user_id) FROM enrollments e JOIN courses c ON e.course_id = c.id WHERE c.status != 'deleted'
            """)
            total_enrolled_students = cursor.fetchone()[0]
            cursor.execute("""
                SELECT DISTINCT u.id, u.user_id, u.full_name, u.email, u.phone, u.avatar_url,
                       u.school_name, u.guardian_name, u.district, u.state,
                       c.id as course_id, c.title as course_title, c.code as course_code
                FROM enrollments e
                JOIN users u ON e.user_id = u.id
                JOIN courses c ON e.course_id = c.id
                WHERE c.status != 'deleted'
                ORDER BY u.full_name ASC
                LIMIT 60
            """)
        else:
            cursor.execute("""
                SELECT COUNT(DISTINCT e.user_id) FROM enrollments e JOIN courses c ON e.course_id = c.id WHERE c.teacher_id = ? AND c.status != 'deleted'
            """, (user["id"],))
            total_enrolled_students = cursor.fetchone()[0]
            cursor.execute("""
                SELECT DISTINCT u.id, u.user_id, u.full_name, u.email, u.phone, u.avatar_url,
                       u.school_name, u.guardian_name, u.district, u.state,
                       c.id as course_id, c.title as course_title, c.code as course_code
                FROM enrollments e
                JOIN users u ON e.user_id = u.id
                JOIN courses c ON e.course_id = c.id
                WHERE c.teacher_id = ? AND c.status != 'deleted'
                ORDER BY u.full_name ASC
                LIMIT 60
            """, (user["id"],))
        enrolled_students = [dict(r) for r in cursor.fetchall()]

    return templates.TemplateResponse("teacher_dashboard.html", {
        "request": request,
        "user": user,
        "courses": courses,
        "student_queries": student_queries,
        "open_student_queries": open_student_queries,
        "department_info": dept_info,
        "all_departments": all_departments,
        "live_classes": teacher_live_classes,
        "pending_answer_sheets": pending_answer_sheets,
        "ans_writing_enabled": ans_writing_enabled,
        "mentoring_sessions": mentoring_sessions,
        "enrolled_students": enrolled_students,
        "total_enrolled_students": total_enrolled_students,
        "active_tab": "studio"
    })


def compute_teacher_analytics(user: dict, course_id: Optional[int] = None, date_range: str = "30d", search: Optional[str] = None) -> dict:
    """Computes comprehensive KPIs and analytics restricted strictly to courses assigned to the teacher."""
    from datetime import datetime, timedelta
    import json

    cache_key = f"t_analytics:{user['id']}:{user['role']}:{course_id}:{date_range}:{(search or '').strip().lower()}"
    cached = analytics_cache.get(cache_key)
    if cached is not None:
        return cached

    with get_read_db() as conn:
        cursor = conn.cursor()
        
        # 1. Fetch assigned courses for this teacher (or all courses if admin)
        if user["role"] in ADMIN_ROLES:
            cursor.execute("""
                SELECT c.*, u.full_name as teacher_name,
                       (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as enrolled_count
                FROM courses c
                JOIN users u ON c.teacher_id = u.id
                WHERE c.status != 'deleted'
                ORDER BY c.title ASC
            """)
        else:
            cursor.execute("""
                SELECT c.*, u.full_name as teacher_name,
                       (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as enrolled_count
                FROM courses c
                JOIN users u ON c.teacher_id = u.id
                WHERE c.teacher_id = ? AND c.status != 'deleted'
                ORDER BY c.title ASC
            """, (user["id"],))
            
        assigned_courses = [dict(c) for c in cursor.fetchall()]
        assigned_course_ids = [c["id"] for c in assigned_courses]

        if not assigned_course_ids:
            return {
                "assigned_courses": [],
                "selected_course_id": None,
                "has_courses": False,
                "all_students": [],
                "live_students": [],
                "course_comparison_matrix": [],
                "kpis": {
                    "total_enrolled": 0,
                    "active_count": 0,
                    "inactive_count": 0,
                    "overall_avg_score": 0.0,
                    "pass_percentage": 0.0,
                    "highest_score": 0.0,
                    "lowest_score": 0.0,
                    "overall_completion_pct": 0.0,
                    "students_completed": 0,
                    "students_in_progress": 0,
                    "live_total": 0,
                    "live_video_count": 0,
                    "live_quiz_count": 0,
                    "live_module_count": 0,
                    "total_learning_hours": 0.0,
                    "avg_time_per_student_mins": 0.0,
                    "avg_daily_engagement_mins": 0.0,
                    "avg_weekly_engagement_hours": 0.0,
                    "video_completion_rate": 0.0,
                    "quiz_participation_rate": 0.0
                },
                "top_5_students": [],
                "bottom_5_students": [],
                "chapter_engagement": [],
                "most_accessed_topics": []
            }

        selected_course_id = int(course_id) if course_id and int(course_id) in assigned_course_ids else None
        active_ids = [selected_course_id] if selected_course_id else assigned_course_ids
        placeholders = ",".join("?" * len(active_ids))

        # 2. Student Enrollment & Performance in Active Courses
        cursor.execute(f"""
            SELECT COUNT(DISTINCT user_id) 
            FROM enrollments 
            WHERE course_id IN ({placeholders})
        """, active_ids)
        total_enrolled = cursor.fetchone()[0] or 0

        cursor.execute(f"""
            SELECT DISTINCT u.id, u.user_id, u.full_name, u.email, u.phone, u.avatar_url, u.last_active_at,
                   u.guardian_name, u.school_name, u.district, u.state, u.udise_code,
                   e.course_id, c.title as course_title, c.code as course_code
            FROM users u
            JOIN enrollments e ON u.id = e.user_id
            JOIN courses c ON e.course_id = c.id
            WHERE e.course_id IN ({placeholders})
            ORDER BY u.full_name ASC
        """, active_ids)
        student_rows = [dict(r) for r in cursor.fetchall()]

        # Query all lessons and quizzes in active courses
        cursor.execute(f"""
            SELECT l.id as lesson_id, l.content_type, l.module_id, m.course_id, m.title as module_title,
                   q.id as quiz_id, q.passing_score
            FROM lessons l
            JOIN modules m ON l.module_id = m.id
            LEFT JOIN quizzes q ON l.id = q.lesson_id
            WHERE m.course_id IN ({placeholders})
        """, active_ids)
        course_lessons = [dict(r) for r in cursor.fetchall()]
        total_lessons_count = len(course_lessons)
        course_quiz_ids = [l["quiz_id"] for l in course_lessons if l["quiz_id"]]

        # Progress tracking map
        cursor.execute(f"""
            SELECT lp.user_id, lp.lesson_id, lp.is_completed, lp.watched_seconds, lp.completed_at
            FROM lesson_progress lp
            JOIN lessons l ON lp.lesson_id = l.id
            JOIN modules m ON l.module_id = m.id
            WHERE m.course_id IN ({placeholders})
        """, active_ids)
        progress_data = cursor.fetchall()
        user_progress_map = {}
        for p in progress_data:
            uid = p["user_id"]
            if uid not in user_progress_map:
                user_progress_map[uid] = {"completed": 0, "watched_sec": 0, "lessons": set()}
            if p["is_completed"]:
                user_progress_map[uid]["completed"] += 1
            user_progress_map[uid]["watched_sec"] += (p["watched_seconds"] or 0)
            user_progress_map[uid]["lessons"].add(p["lesson_id"])

        # Quiz attempts map
        cursor.execute(f"""
            SELECT qa.id, qa.user_id, qa.quiz_id, qa.score_percent, qa.passed, qa.time_taken_seconds, qa.attempted_at, qa.attempt_data,
                   l.title as quiz_title, m.title as module_title, c.code as course_code
            FROM quiz_attempts qa
            JOIN quizzes q ON qa.quiz_id = q.id
            JOIN lessons l ON q.lesson_id = l.id
            JOIN modules m ON l.module_id = m.id
            JOIN courses c ON m.course_id = c.id
            WHERE m.course_id IN ({placeholders})
            ORDER BY qa.attempted_at DESC
        """, active_ids)
        raw_attempts = [dict(r) for r in cursor.fetchall()]

        user_attempts_map = {}
        for a in raw_attempts:
            uid = a["user_id"]
            if uid not in user_attempts_map:
                user_attempts_map[uid] = []
            user_attempts_map[uid].append(a)

        cutoff_7d = datetime.now() - timedelta(days=7)
        student_profiles = []
        active_student_ids = set()
        completed_student_ids = set()
        student_quiz_scores = []
        total_time_seconds = 0

        for s in student_rows:
            uid = s["id"]
            prog = user_progress_map.get(uid, {"completed": 0, "watched_sec": 0, "lessons": set()})
            attempts = user_attempts_map.get(uid, [])
            
            completion_pct = round((prog["completed"] / max(1, total_lessons_count)) * 100, 1)
            quiz_scores = [a["score_percent"] for a in attempts]
            avg_score = round(sum(quiz_scores) / max(1, len(quiz_scores)), 1) if quiz_scores else None
            time_spent_sec = prog["watched_sec"] + sum(a.get("time_taken_seconds", 0) for a in attempts)
            total_time_seconds += time_spent_sec

            is_active = False
            if s.get("last_active_at"):
                try:
                    last_act_dt = datetime.fromisoformat(str(s["last_active_at"]).replace("Z", ""))
                    if last_act_dt >= cutoff_7d:
                        is_active = True
                except Exception:
                    pass

            if is_active:
                active_student_ids.add(uid)
            if completion_pct >= 100:
                completed_student_ids.add(uid)
            if avg_score is not None:
                student_quiz_scores.append(avg_score)

            # Filter if search applied
            if search and search.strip():
                term = search.strip().lower()
                if term not in s["full_name"].lower() and term not in s["user_id"].lower():
                    continue

            student_profiles.append({
                "id": s["id"],
                "user_id": s["user_id"],
                "full_name": s["full_name"],
                "course_title": s["course_title"],
                "course_code": s["course_code"],
                "completion_pct": min(100.0, completion_pct),
                "avg_score": avg_score if avg_score is not None else 0.0,
                "has_attempts": len(attempts) > 0,
                "attempts_count": len(attempts),
                "passed_count": sum(1 for a in attempts if a["passed"]),
                "time_spent_mins": round(time_spent_sec / 60, 1),
                "time_spent_hours": round(time_spent_sec / 3600, 2),
                "is_active": is_active,
                "last_active": s["last_active_at"],
                "recent_attempts": attempts[:5]
            })

        active_count = len(active_student_ids)
        inactive_count = max(0, total_enrolled - active_count)
        students_completed = len(completed_student_ids)
        students_in_progress = max(0, total_enrolled - students_completed)

        overall_avg_score = round(sum(student_quiz_scores) / max(1, len(student_quiz_scores)), 1) if student_quiz_scores else 0.0
        all_score_percents = [a["score_percent"] for a in raw_attempts]
        highest_score = max(all_score_percents) if all_score_percents else 0.0
        lowest_score = min(all_score_percents) if all_score_percents else 0.0
        pass_percentage = round((sum(1 for a in raw_attempts if a["passed"]) / max(1, len(raw_attempts))) * 100, 1) if raw_attempts else 0.0
        overall_completion_pct = round(sum(s["completion_pct"] for s in student_profiles) / max(1, len(student_profiles)), 1) if student_profiles else 0.0

        # 3. Live Student Activity (Real-time within last 5 minutes)
        cursor.execute(f"""
            SELECT DISTINCT u.id, u.user_id, u.full_name, u.last_active_at, c.title as course_title, c.code as course_code, c.id as course_id
            FROM users u
            JOIN enrollments e ON u.id = e.user_id
            JOIN courses c ON e.course_id = c.id
            WHERE e.course_id IN ({placeholders}) 
              AND u.last_active_at >= datetime('now', '-5 minutes')
            ORDER BY u.last_active_at DESC
        """, active_ids)
        live_rows = [dict(r) for r in cursor.fetchall()]

        live_students = []
        live_video_count = 0
        live_quiz_count = 0
        live_module_count = 0
        course_live_map = {}

        for lr in live_rows:
            cid = lr["course_id"]
            course_live_map[cid] = course_live_map.get(cid, 0) + 1

            uid = lr["id"]
            user_atts = user_attempts_map.get(uid, [])
            user_prog = user_progress_map.get(uid, None)

            action = "Exploring Modules & Lessons"
            icon = "fa-book-open"
            if user_atts and (datetime.now() - cutoff_7d).total_seconds() < 900:
                latest_att = user_atts[0]
                action = f"Attempting Quiz: {latest_att['quiz_title']}"
                icon = "fa-clipboard-question"
                live_quiz_count += 1
            elif user_prog and user_prog["watched_sec"] > 0:
                action = "Streaming Video Lecture"
                icon = "fa-video"
                live_video_count += 1
            else:
                live_module_count += 1

            live_students.append({
                "user_id": lr["user_id"],
                "full_name": lr["full_name"],
                "course_code": lr["course_code"],
                "course_title": lr["course_title"],
                "action": action,
                "icon": icon,
                "last_active": lr["last_active_at"]
            })

        # 4. Student Performance Rankings (Top 5 & Bottom 5)
        students_with_scores = [s for s in student_profiles if s["has_attempts"]]
        students_with_scores.sort(key=lambda x: (x["avg_score"], x["completion_pct"]), reverse=True)
        top_5_students = students_with_scores[:5]

        students_needing_attention = list(student_profiles)
        students_needing_attention.sort(key=lambda x: (x["avg_score"] if x["has_attempts"] else -1, x["completion_pct"]))
        bottom_5_students = students_needing_attention[:5]

        # 5. Learning Engagement & Usage Analytics
        total_learning_hours = round(total_time_seconds / 3600, 1)
        avg_time_per_student_mins = round((total_time_seconds / max(1, total_enrolled)) / 60, 1)
        avg_daily_engagement_mins = round(avg_time_per_student_mins / 7, 1)
        avg_weekly_engagement_hours = round(avg_time_per_student_mins / 60, 1)

        # Precompute single-pass lesson completion & access counts for O(N) performance on 7,000+ students
        lesson_completed_counts = {}
        lesson_access_counts = {}
        for p in progress_data:
            lid = p["lesson_id"]
            lesson_access_counts[lid] = lesson_access_counts.get(lid, 0) + 1
            if p["is_completed"]:
                lesson_completed_counts[lid] = lesson_completed_counts.get(lid, 0) + 1

        video_lesson_ids = {l["lesson_id"] for l in course_lessons if l["content_type"] == "youtube"}
        total_video_slots = len(video_lesson_ids) * max(1, total_enrolled)
        completed_video_slots = sum(lesson_completed_counts.get(lid, 0) for lid in video_lesson_ids)
        video_completion_rate = round((completed_video_slots / max(1, total_video_slots)) * 100, 1) if total_video_slots else 0.0
        quiz_participation_rate = round((len(students_with_scores) / max(1, total_enrolled)) * 100, 1)

        # Chapter-wise Engagement (O(M) lookup using precomputed counts)
        cursor.execute(f"""
            SELECT m.id, m.title, m.course_id, c.title as course_title, c.code as course_code,
                   (SELECT COUNT(*) FROM lessons WHERE module_id = m.id) as lesson_count
            FROM modules m
            JOIN courses c ON m.course_id = c.id
            WHERE m.course_id IN ({placeholders})
            ORDER BY m.position ASC
        """, active_ids)
        modules_list = [dict(r) for r in cursor.fetchall()]

        mod_attempts_map = {}
        for a in raw_attempts:
            mt = a["module_title"]
            mod_attempts_map.setdefault(mt, []).append(a["score_percent"])

        chapter_engagement = []
        for m in modules_list:
            mid = m["id"]
            mod_lesson_ids = [l["lesson_id"] for l in course_lessons if l["module_id"] == mid]
            mod_completions = sum(lesson_completed_counts.get(lid, 0) for lid in mod_lesson_ids)
            max_possible = len(mod_lesson_ids) * max(1, total_enrolled)
            comp_rate = round((mod_completions / max(1, max_possible)) * 100, 1) if max_possible else 0.0

            mod_quiz_attempts = mod_attempts_map.get(m["title"], [])
            mod_avg_score = round(sum(mod_quiz_attempts) / max(1, len(mod_quiz_attempts)), 1) if mod_quiz_attempts else None

            chapter_engagement.append({
                "module_id": m["id"],
                "module_title": m["title"],
                "course_title": m["course_title"],
                "course_code": m["course_code"],
                "lesson_count": m["lesson_count"],
                "completion_rate": comp_rate,
                "avg_quiz_score": mod_avg_score
            })

        cursor.execute(f"""
            SELECT l.id, l.title, l.content_type, m.title as module_title, c.code as course_code
            FROM lessons l
            JOIN modules m ON l.module_id = m.id
            JOIN courses c ON m.course_id = c.id
            WHERE m.course_id IN ({placeholders})
        """, active_ids)
        all_active_lessons = [dict(r) for r in cursor.fetchall()]
        for l in all_active_lessons:
            l["views"] = lesson_access_counts.get(l["id"], 0)

        all_active_lessons.sort(key=lambda x: x["views"], reverse=True)
        most_accessed_topics = all_active_lessons[:5]
        least_accessed_topics = sorted(all_active_lessons, key=lambda x: x["views"])[:5]
        inactive_students_list = [s for s in student_profiles if not s["is_active"]][:10]

        # 6. Assessment Analytics & Question Accuracy
        total_quizzes = len(course_quiz_ids)
        total_attempts_count = len(raw_attempts)

        cursor.execute(f"""
            SELECT qq.id, qq.question_text, qq.correct_option, qq.quiz_id, l.title as quiz_title
            FROM quiz_questions qq
            JOIN quizzes q ON qq.quiz_id = q.id
            JOIN lessons l ON q.lesson_id = l.id
            JOIN modules m ON l.module_id = m.id
            WHERE m.course_id IN ({placeholders})
        """, active_ids)
        all_questions = [dict(r) for r in cursor.fetchall()]
        
        question_stats = {}
        for q in all_questions:
            question_stats[str(q["id"])] = {
                "question_id": q["id"],
                "question_text": q["question_text"],
                "correct_option": q["correct_option"],
                "quiz_title": q["quiz_title"],
                "correct_count": 0,
                "total_attempts": 0
            }

        for a in raw_attempts:
            if a.get("attempt_data"):
                try:
                    att_json = json.loads(a["attempt_data"])
                    review = att_json.get("review", {})
                    for qid, rev in review.items():
                        if qid in question_stats:
                            question_stats[qid]["total_attempts"] += 1
                            if rev.get("correct"):
                                question_stats[qid]["correct_count"] += 1
                except Exception:
                    pass

        question_accuracy_list = []
        for qid, qst in question_stats.items():
            if qst["total_attempts"] > 0:
                acc = round((qst["correct_count"] / qst["total_attempts"]) * 100, 1)
                question_accuracy_list.append({
                    "question_id": qst["question_id"],
                    "question_text": qst["question_text"],
                    "correct_option": qst["correct_option"],
                    "quiz_title": qst["quiz_title"],
                    "accuracy": acc,
                    "attempts": qst["total_attempts"],
                    "incorrect_pct": round(100 - acc, 1)
                })

        question_accuracy_list.sort(key=lambda x: x["accuracy"])
        most_difficult_questions = question_accuracy_list[:5]

        # 7. Multi-Course Comparison Feature (O(N) grouped dict)
        course_students_map = {}
        for s in student_profiles:
            course_students_map.setdefault(s.get("course_code"), []).append(s)

        course_comparison_matrix = []
        for c in assigned_courses:
            cid = c["id"]
            c_students = course_students_map.get(c["code"], [])
            c_enrolled = len(c_students)
            c_active = sum(1 for s in c_students if s["is_active"])
            c_live = course_live_map.get(cid, 0)
            c_scores = [s["avg_score"] for s in c_students if s["has_attempts"]]
            c_avg_score = round(sum(c_scores) / max(1, len(c_scores)), 1) if c_scores else 0.0
            c_comp = round(sum(s["completion_pct"] for s in c_students) / max(1, len(c_students)), 1) if c_students else 0.0
            c_time_hours = round(sum(s["time_spent_hours"] for s in c_students), 1)

            course_comparison_matrix.append({
                "id": c["id"],
                "code": c["code"],
                "title": c["title"],
                "subject": c.get("subject") or c.get("department", "Language"),
                "enrolled": c_enrolled,
                "active": c_active,
                "active_pct": round((c_active / max(1, c_enrolled)) * 100, 1) if c_enrolled else 0.0,
                "live": c_live,
                "avg_score": c_avg_score,
                "completion_rate": c_comp,
                "learning_hours": c_time_hours
            })

        result_payload = {
            "assigned_courses": assigned_courses,
            "selected_course_id": selected_course_id,
            "has_courses": True,
            "kpis": {
                "total_enrolled": total_enrolled,
                "active_count": active_count,
                "inactive_count": inactive_count,
                "overall_avg_score": overall_avg_score,
                "highest_score": highest_score,
                "lowest_score": lowest_score,
                "pass_percentage": pass_percentage,
                "overall_completion_pct": overall_completion_pct,
                "students_completed": students_completed,
                "students_in_progress": students_in_progress,
                "total_learning_hours": total_learning_hours,
                "avg_time_per_student_mins": avg_time_per_student_mins,
                "avg_daily_engagement_mins": avg_daily_engagement_mins,
                "avg_weekly_engagement_hours": avg_weekly_engagement_hours,
                "video_completion_rate": video_completion_rate,
                "quiz_participation_rate": quiz_participation_rate,
                "total_quizzes": total_quizzes,
                "total_attempts_count": total_attempts_count,
                "live_total": len(live_students),
                "live_video_count": live_video_count,
                "live_quiz_count": live_quiz_count,
                "live_module_count": live_module_count
            },
            "live_students": live_students[:100],
            "top_5_students": top_5_students,
            "bottom_5_students": bottom_5_students,
            "all_students": student_profiles[:250],
            "total_students_listed": len(student_profiles),
            "chapter_engagement": chapter_engagement,
            "most_accessed_topics": most_accessed_topics,
            "least_accessed_topics": least_accessed_topics,
            "inactive_students_list": inactive_students_list,
            "most_difficult_questions": most_difficult_questions,
            "course_comparison_matrix": course_comparison_matrix
        }
        analytics_cache.set(cache_key, result_payload, ttl=20.0)
        return result_payload


@router.get("/teacher/dashboard", response_class=HTMLResponse)
async def teacher_analytics_view(
    request: Request,
    course_id: Optional[int] = None,
    chapter_id: Optional[int] = None,
    date_range: Optional[str] = "30d",
    search: Optional[str] = None
):
    """Teacher Analytics Dashboard - Dedicated multi-course academic & student performance monitor."""
    user = require_teacher_or_admin(request)
    data = compute_teacher_analytics(user, course_id=course_id, date_range=date_range or "30d", search=search)
    return templates.TemplateResponse("teacher_analytics.html", {
        "request": request,
        "user": user,
        "analytics": data,
        "active_tab": "dashboard",
        "selected_course_id": course_id,
        "date_range": date_range or "30d",
        "search_term": search or ""
    })


@router.get("/api/teacher/dashboard-data")
async def teacher_dashboard_data_api(
    request: Request,
    course_id: Optional[int] = None,
    date_range: Optional[str] = "30d",
    search: Optional[str] = None
):
    """API for live refreshing and filtering the Teacher Dashboard."""
    user = require_teacher_or_admin(request)
    data = compute_teacher_analytics(user, course_id=course_id, date_range=date_range or "30d", search=search)
    return JSONResponse(data)

@router.post("/teacher/course/create")
async def create_course(
    request: Request,
    title: str = Form(...),
    code: str = Form(...),
    department: str = Form(...),
    description: str = Form(...),
    subject: str = Form(None),
    thumbnail_url: str = Form(None),
    thumbnail_file: Optional[UploadFile] = File(None)
):
    user = require_teacher_or_admin(request)
    
    thumb = thumbnail_url.strip() if isinstance(thumbnail_url, str) and thumbnail_url.strip() else ""
    if hasattr(thumbnail_file, "filename") and thumbnail_file.filename:
        ext = os.path.splitext(thumbnail_file.filename)[1].lower()
        if ext in [".png", ".jpg", ".jpeg", ".webp", ".svg"]:
            courses_dir = os.path.join(UPLOAD_DIR, "courses")
            os.makedirs(courses_dir, exist_ok=True)
            safe_name = f"course_{uuid.uuid4().hex[:8]}{ext}"
            file_path = os.path.join(courses_dir, safe_name)
            contents = await thumbnail_file.read()
            if contents:
                with open(file_path, "wb") as buffer:
                    buffer.write(contents)
                thumb = f"/static/uploads/courses/{safe_name}"

    if not thumb:
        thumb = "https://images.unsplash.com/photo-1516321318423-f06f85e504b3?w=800&auto=format&fit=crop&q=60"

    subj = subject.strip() if isinstance(subject, str) and subject.strip() else (department.strip() if isinstance(department, str) else "")

    with get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO courses (title, code, department, subject, description, thumbnail_url, teacher_id, is_published, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'published')
            """, (title.strip(), code.strip().upper(), department.strip(), subj, description.strip(), thumb, user["id"]))
            course_id = cursor.lastrowid
            log_audit(user["id"], "COURSE_CREATE", "courses", str(course_id), f"Created course {title} ({code})", conn=conn)
        except Exception as e:
            if "UNIQUE constraint failed: courses.code" in str(e):
                raise HTTPException(status_code=400, detail="A course with this code already exists.")
            raise e

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/course/{course_id}/edit")
async def edit_course(
    request: Request,
    course_id: int,
    title: str = Form(...),
    code: str = Form(...),
    department: Optional[str] = Form(None),
    subject: Optional[str] = Form(None),
    subtitle: Optional[str] = Form(None),
    learning_path: Optional[str] = Form(None),
    instructions: Optional[str] = Form(None),
    description: Optional[str] = Form(""),
    thumbnail_url: Optional[str] = Form(None),
    thumbnail_file: Optional[UploadFile] = File(None),
    duration_hours: Optional[int] = Form(None),
    status_val: str = Form("published"),
    teacher_id: Optional[int] = Form(None),
    notify_students: int = Form(0),
    state_mapping_submitted: Optional[str] = Form(None),
    mapped_states: List[str] = Form([])
):
    user = require_teacher_or_admin(request)
    
    if hasattr(department, "default"): department = None
    if hasattr(subject, "default"): subject = None
    if hasattr(subtitle, "default"): subtitle = None
    if hasattr(learning_path, "default"): learning_path = None
    if hasattr(instructions, "default"): instructions = None
    if hasattr(description, "default"): description = ""
    if hasattr(thumbnail_url, "default"): thumbnail_url = None
    if hasattr(duration_hours, "default"): duration_hours = None
    if hasattr(status_val, "default"): status_val = "published"
    if hasattr(teacher_id, "default"): teacher_id = None
    if hasattr(notify_students, "default"): notify_students = 0

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")

        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        # Ensure course code is unique across other courses
        cursor.execute("SELECT id FROM courses WHERE code = ? AND id != ?", (code.strip().upper(), course_id))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail=f"A course with code '{code.strip().upper()}' already exists. Please choose a unique code.")

        thumb = course["thumbnail_url"]
        if hasattr(thumbnail_file, "filename") and thumbnail_file.filename:
            ext = os.path.splitext(thumbnail_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".svg"]:
                courses_dir = os.path.join(UPLOAD_DIR, "courses")
                os.makedirs(courses_dir, exist_ok=True)
                safe_name = f"course_{uuid.uuid4().hex[:8]}{ext}"
                file_path = os.path.join(courses_dir, safe_name)
                contents = await thumbnail_file.read()
                if contents:
                    with open(file_path, "wb") as buffer:
                        buffer.write(contents)
                    thumb = f"/static/uploads/courses/{safe_name}"
        elif thumbnail_url and thumbnail_url.strip():
            thumb = thumbnail_url.strip()
        dept = department.strip() if department and department.strip() else (course["department"] or "Foreign Language")
        subj = subject.strip() if subject and subject.strip() else dept
        desc = description.strip() if description else (course["description"] or "")
        is_pub = 1 if status_val == "published" else (2 if status_val == "archived" else 0)

        new_teacher_id = course["teacher_id"]
        if user["role"] in ADMIN_ROLES and teacher_id:
            try:
                candidate_id = int(teacher_id)
                if candidate_id != course["teacher_id"]:
                    # Verify candidate teacher is assigned to the department
                    cursor.execute("""
                        SELECT td.id
                        FROM teacher_departments td
                        JOIN departments d ON td.department_id = d.id
                        WHERE td.teacher_id = ? AND d.name = ? COLLATE NOCASE
                    """, (candidate_id, dept))
                    if not cursor.fetchone():
                        cursor.execute("SELECT department FROM users WHERE id = ? AND role = 'teacher'", (candidate_id,))
                        u_row = cursor.fetchone()
                        if not u_row or (dept not in (u_row["department"] or "")):
                            raise HTTPException(
                                status_code=400,
                                detail=f"Cannot assign course: Teacher is not assigned to the '{dept}' department. First assign the teacher to the department."
                            )
                        else:
                            cursor.execute("SELECT id FROM departments WHERE name = ? COLLATE NOCASE", (dept,))
                            d_row = cursor.fetchone()
                            if d_row:
                                cursor.execute("INSERT OR IGNORE INTO teacher_departments (teacher_id, department_id) VALUES (?, ?)", (candidate_id, d_row["id"]))
                    new_teacher_id = candidate_id
            except HTTPException:
                raise
            except (ValueError, TypeError):
                pass

        sub = subtitle.strip() if subtitle else ""
        lp = learning_path.strip() if learning_path else ""
        inst = instructions.strip() if instructions else ""

        cursor.execute("""
            UPDATE courses 
            SET title = ?, subtitle = ?, code = ?, department = ?, subject = ?, description = ?, 
                learning_path = ?, instructions = ?, thumbnail_url = ?, teacher_id = ?, is_published = ?, status = ?
            WHERE id = ?
        """, (title.strip(), sub, code.strip().upper(), dept, subj, desc, lp, inst, thumb, new_teacher_id, is_pub, status_val, course_id))

        log_audit(
            user["id"],
            "COURSE_EDIT",
            "courses",
            str(course_id),
            f"Edited course details for {title} (Code: {code}, Assigned Teacher ID: {new_teacher_id})",
            conn=conn
        )

        if notify_students:
            cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
            enrolled_ids = [r[0] for r in cursor.fetchall()]
            notify_users(enrolled_ids, f"Course Update: {title}", f"The course details and learning materials for '{title}' have been updated.", f"/course/{course_id}", "course", "content_published", conn=conn)

    if user["role"] in ADMIN_ROLES and state_mapping_submitted:
        map_course_to_states(course_id, mapped_states or [], admin_user_id=user["id"])

    analytics_cache.clear()
    return RedirectResponse(url=f"/teacher/course/{course_id}?saved=1", status_code=303)

@router.post("/teacher/course/{course_id}/archive")
async def archive_course(request: Request, course_id: int):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")

        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("UPDATE courses SET is_published = 2, status = 'archived', archived_at = CURRENT_TIMESTAMP WHERE id = ?", (course_id,))
        
        # Notify enrolled students
        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"Course Archived: {course['title']}", f"The course '{course['title']}' has been archived by the department.", None, "course", "course_status_changed", conn=conn)
        
        log_audit(user["id"], "COURSE_ARCHIVE", "courses", str(course_id), f"Archived course {course['title']} ({len(enrolled_ids)} enrolled students affected)", conn=conn)

    return RedirectResponse(url="/department?tab=courses&course_archived=1", status_code=303)

@router.post("/teacher/course/{course_id}/unpublish")
async def unpublish_course(request: Request, course_id: int):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")

        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("UPDATE courses SET is_published = 0, status = 'draft' WHERE id = ?", (course_id,))
        log_audit(user["id"], "COURSE_UNPUBLISH", "courses", str(course_id), f"Unpublished course {course['title']} to draft", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}?unpublished=1", status_code=303)

@router.post("/teacher/course/{course_id}/delete")
async def delete_course(
    request: Request,
    course_id: int,
    deletion_mode: str = Form("delete") # 'archive', 'unpublish', 'delete'
):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")

        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]

        if deletion_mode == "archive":
            cursor.execute("UPDATE courses SET is_published = 2, status = 'archived', archived_at = CURRENT_TIMESTAMP WHERE id = ?", (course_id,))
            notify_users(enrolled_ids, f"Course Archived: {course['title']}", f"The course '{course['title']}' has been archived by the department.", None, "course", "course_status_changed", conn=conn)
            log_audit(user["id"], "COURSE_ARCHIVE", "courses", str(course_id), f"Archived course {course['title']} ({len(enrolled_ids)} students)", conn=conn)
        elif deletion_mode == "unpublish":
            cursor.execute("UPDATE courses SET is_published = 0, status = 'draft' WHERE id = ?", (course_id,))
            notify_users(enrolled_ids, f"Course Unpublished: {course['title']}", f"The course '{course['title']}' has been temporarily unpublished.", None, "course", "course_status_changed", conn=conn)
            log_audit(user["id"], "COURSE_UNPUBLISH", "courses", str(course_id), f"Unpublished course {course['title']} to draft", conn=conn)
        else:
            # Soft delete to preserve audit & analytics history without breaking foreign keys
            cursor.execute("UPDATE courses SET is_published = 0, status = 'deleted', deleted_at = CURRENT_TIMESTAMP WHERE id = ?", (course_id,))
            cursor.execute("DELETE FROM enrollments WHERE course_id = ?", (course_id,))
            notify_users(enrolled_ids, f"Course Removed: {course['title']}", f"The course '{course['title']}' has been removed from your active curriculum.", None, "course", "course_status_changed", conn=conn)
            log_audit(user["id"], "COURSE_DELETE", "courses", str(course_id), f"Deleted course {course['title']} ({len(enrolled_ids)} enrolled students affected)", conn=conn)

    return RedirectResponse(url="/department?tab=courses&course_deleted=1", status_code=303)

@router.get("/api/course/{course_id}/enrolled-count")
async def get_course_enrolled_count(request: Request, course_id: int):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, title, code, (SELECT COUNT(*) FROM enrollments WHERE course_id = ?) as count FROM courses WHERE id = ?", (course_id, course_id))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Course not found")
        return JSONResponse({"course_id": row["id"], "title": row["title"], "code": row["code"], "enrolled_count": row["count"]})

@router.get("/teacher/course/{course_id}", response_class=HTMLResponse)
async def course_editor(request: Request, course_id: int):
    user = require_teacher_or_admin(request)
    
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")
            
        # Verify ownership unless admin
        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="You do not have permission to edit this course.")

        # Get modules and lessons
        cursor.execute("SELECT * FROM modules WHERE course_id = ? ORDER BY position ASC, id ASC", (course_id,))
        modules_raw = cursor.fetchall()
        
        # If course has no modules, auto-create Module 1 so lessons can always be added seamlessly
        if not modules_raw:
            cursor.execute("INSERT INTO modules (course_id, title, position) VALUES (?, 'Module 1: General Lessons', 1)", (course_id,))
            cursor.execute("SELECT * FROM modules WHERE course_id = ? ORDER BY position ASC, id ASC", (course_id,))
            modules_raw = cursor.fetchall()
        
        modules = []
        for m in modules_raw:
            mod_dict = dict(m)
            cursor.execute("""
                SELECT l.*, q.id as quiz_id, q.passing_score, q.time_limit_minutes,
                       (SELECT COUNT(*) FROM quiz_questions WHERE quiz_id = q.id) as question_count
                FROM lessons l
                LEFT JOIN quizzes q ON l.id = q.lesson_id
                WHERE l.module_id = ?
                ORDER BY l.position ASC, l.id ASC
            """, (m["id"],))
            lessons_list = []
            for l in cursor.fetchall():
                ld = dict(l)
                if ld.get("quiz_id"):
                    cursor.execute("""
                        SELECT * FROM quiz_questions WHERE quiz_id = ? ORDER BY id ASC
                    """, (ld["quiz_id"],))
                    ld["questions"] = [dict(q) for q in cursor.fetchall()]
                lessons_list.append(ld)
            mod_dict["lessons"] = lessons_list
            modules.append(mod_dict)

        cursor.execute("""
            SELECT DISTINCT u.id, u.user_id, u.full_name, u.email 
            FROM users u
            JOIN teacher_departments td ON u.id = td.teacher_id
            JOIN departments d ON td.department_id = d.id
            WHERE u.role = 'teacher' AND d.name = ? COLLATE NOCASE
            ORDER BY u.full_name ASC
        """, (course["department"],))
        teachers_list = [dict(t) for t in cursor.fetchall()]

        # Ensure current assigned teacher is included in dropdown even if edge-case unassigned
        if course["teacher_id"] and not any(t["id"] == course["teacher_id"] for t in teachers_list):
            cursor.execute("SELECT id, user_id, full_name, email FROM users WHERE id = ?", (course["teacher_id"],))
            curr_t = cursor.fetchone()
            if curr_t:
                teachers_list.insert(0, dict(curr_t))

        cursor.execute("SELECT value FROM system_settings WHERE key = 'allow_teacher_ai_quiz'")
        ai_quiz_row = cursor.fetchone()
        allow_teacher_ai_quiz = ai_quiz_row[0] if ai_quiz_row else "1"

        ans_writing_enabled = is_ans_writing_enabled_for_course(course_id)
        live_classes = get_live_classes_for_course(course_id)
        answer_sheets = get_course_answer_sheet_submissions(course_id) if ans_writing_enabled else []
        mapped_states = get_course_states_map().get(course_id, [])

    return templates.TemplateResponse("course_editor.html", {
        "request": request,
        "user": user,
        "course": dict(course),
        "modules": modules,
        "teachers_list": teachers_list,
        "allow_teacher_ai_quiz": allow_teacher_ai_quiz,
        "live_classes": live_classes,
        "answer_sheets": answer_sheets,
        "ans_writing_enabled": ans_writing_enabled,
        "mapped_states": mapped_states
    })

@router.post("/teacher/course/{course_id}/module")
async def add_module(request: Request, course_id: int, title: str = Form(...), description: Optional[str] = Form(None)):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        course = cursor.fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")
        if user["role"] not in ADMIN_ROLES and course["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("SELECT MAX(position) FROM modules WHERE course_id = ?", (course_id,))
        max_pos = cursor.fetchone()[0] or 0
        desc = description.strip() if description else ""
        cursor.execute("INSERT INTO modules (course_id, title, description, position) VALUES (?, ?, ?, ?)", (course_id, title.strip(), desc, max_pos + 1))
        mod_id = cursor.lastrowid
        log_audit(user["id"], "MODULE_ADD", "modules", str(mod_id), f"Added chapter '{title}' to course #{course_id}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/module/{module_id}/edit")
async def edit_module(
    request: Request,
    module_id: int,
    title: str = Form(...),
    description: Optional[str] = Form(None)
):
    user = require_teacher_or_admin(request)
    if hasattr(description, "default"): description = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT m.*, c.teacher_id, c.id as course_id FROM modules m JOIN courses c ON m.course_id = c.id WHERE m.id = ?", (module_id,))
        m = cursor.fetchone()
        if not m:
            raise HTTPException(status_code=404, detail="Module not found")
        if user["role"] not in ADMIN_ROLES and m["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("UPDATE modules SET title = ?, description = ? WHERE id = ?", (title.strip(), description.strip() if description else "", module_id))
        log_audit(user["id"], "MODULE_EDIT", "modules", str(module_id), f"Edited chapter '{title}' in course #{m['course_id']}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{m['course_id']}", status_code=303)

@router.post("/teacher/module/{module_id}/delete")
async def delete_module(request: Request, module_id: int):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT m.*, c.teacher_id, c.id as course_id FROM modules m JOIN courses c ON m.course_id = c.id WHERE m.id = ?", (module_id,))
        m = cursor.fetchone()
        if not m:
            raise HTTPException(status_code=404, detail="Module not found")
        if user["role"] not in ADMIN_ROLES and m["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("DELETE FROM modules WHERE id = ?", (module_id,))
        log_audit(user["id"], "MODULE_DELETE", "modules", str(module_id), f"Deleted chapter '{m['title']}' from course #{m['course_id']}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{m['course_id']}", status_code=303)

@router.post("/teacher/lesson/{lesson_id}/edit")
async def edit_lesson(
    request: Request,
    lesson_id: int,
    title: str = Form(...),
    subtitle: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    duration_minutes: int = Form(10),
    content_value: Optional[str] = Form(None)
):
    user = require_teacher_or_admin(request)
    if hasattr(subtitle, "default"): subtitle = None
    if hasattr(description, "default"): description = None
    if hasattr(duration_minutes, "default"): duration_minutes = 10
    if hasattr(content_value, "default"): content_value = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT l.*, m.course_id, c.teacher_id 
            FROM lessons l 
            JOIN modules m ON l.module_id = m.id 
            JOIN courses c ON m.course_id = c.id 
            WHERE l.id = ?
        """, (lesson_id,))
        l = cursor.fetchone()
        if not l:
            raise HTTPException(status_code=404, detail="Lesson not found")
        if user["role"] not in ADMIN_ROLES and l["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        final_val = content_value.strip() if content_value and content_value.strip() else l["content_value"]
        if l["content_type"] == "youtube" and content_value:
            from app.utils import extract_youtube_id
            final_val = extract_youtube_id(content_value.strip())

        cursor.execute("""
            UPDATE lessons 
            SET title = ?, subtitle = ?, description = ?, duration_minutes = ?, content_value = ?
            WHERE id = ?
        """, (title.strip(), subtitle.strip() if subtitle else "", description.strip() if description else "", duration_minutes, final_val, lesson_id))
        log_audit(user["id"], "LESSON_EDIT", "lessons", str(lesson_id), f"Edited lesson '{title}' in course #{l['course_id']}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{l['course_id']}", status_code=303)

@router.post("/teacher/lesson/{lesson_id}/delete")
async def delete_lesson(request: Request, lesson_id: int):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT l.*, m.course_id, c.teacher_id 
            FROM lessons l 
            JOIN modules m ON l.module_id = m.id 
            JOIN courses c ON m.course_id = c.id 
            WHERE l.id = ?
        """, (lesson_id,))
        l = cursor.fetchone()
        if not l:
            raise HTTPException(status_code=404, detail="Lesson not found")
        if user["role"] not in ADMIN_ROLES and l["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("DELETE FROM lessons WHERE id = ?", (lesson_id,))
        log_audit(user["id"], "LESSON_DELETE", "lessons", str(lesson_id), f"Deleted lesson '{l['title']}' from course #{l['course_id']}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{l['course_id']}", status_code=303)

@router.post("/teacher/quiz/{quiz_id}/edit")
async def edit_quiz_details(
    request: Request,
    quiz_id: int,
    course_id: int = Form(...),
    title: str = Form(...),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10)
):
    user = require_teacher_or_admin(request)
    if hasattr(passing_score, "default"): passing_score = 70
    if hasattr(duration_minutes, "default"): duration_minutes = 10
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT q.*, l.id as lesson_id, c.teacher_id FROM quizzes q JOIN lessons l ON q.lesson_id = l.id JOIN modules m ON l.module_id = m.id JOIN courses c ON m.course_id = c.id WHERE q.id = ?", (quiz_id,))
        q = cursor.fetchone()
        if not q:
            raise HTTPException(status_code=404, detail="Quiz not found")
        if user["role"] not in ADMIN_ROLES and q["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("UPDATE lessons SET title = ?, duration_minutes = ? WHERE id = ?", (title.strip(), duration_minutes, q["lesson_id"]))
        cursor.execute("UPDATE quizzes SET passing_score = ?, time_limit_minutes = ? WHERE id = ?", (passing_score, duration_minutes, quiz_id))
        log_audit(user["id"], "QUIZ_EDIT", "quizzes", str(quiz_id), f"Updated quiz '{title}' in course #{course_id}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/question/{question_id}/edit")
async def edit_quiz_question(
    request: Request,
    question_id: int,
    course_id: int = Form(...),
    question_text: str = Form(...),
    option_a: str = Form(...),
    option_b: str = Form(...),
    option_c: str = Form(...),
    option_d: str = Form(...),
    correct_option: str = Form(...),
    explanation: Optional[str] = Form(None)
):
    user = require_teacher_or_admin(request)
    if hasattr(explanation, "default"): explanation = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        c = cursor.fetchone()
        if not c:
            raise HTTPException(status_code=404, detail="Course not found")
        if user["role"] not in ADMIN_ROLES and c["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("""
            UPDATE quiz_questions 
            SET question_text = ?, option_a = ?, option_b = ?, option_c = ?, option_d = ?, correct_option = ?, explanation = ?
            WHERE id = ?
        """, (
            question_text.strip(), option_a.strip(), option_b.strip(), option_c.strip(), option_d.strip(),
            correct_option.strip().upper(), explanation.strip() if explanation else "", question_id
        ))
        log_audit(user["id"], "QUESTION_EDIT", "quiz_questions", str(question_id), f"Updated quiz question #{question_id} in course #{course_id}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/question/{question_id}/delete")
async def delete_quiz_question(
    request: Request,
    question_id: int,
    course_id: int = Form(...)
):
    user = require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
        c = cursor.fetchone()
        if not c:
            raise HTTPException(status_code=404, detail="Course not found")
        if user["role"] not in ADMIN_ROLES and c["teacher_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Permission denied")

        cursor.execute("DELETE FROM quiz_questions WHERE id = ?", (question_id,))
        log_audit(user["id"], "QUESTION_DELETE", "quiz_questions", str(question_id), f"Deleted quiz question #{question_id} from course #{course_id}", conn=conn)
    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.get("/teacher/module/{module_id}/lesson/youtube")
async def get_youtube_lesson_redirect(request: Request, module_id: int):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT course_id FROM modules WHERE id = ?", (module_id,))
        row = cursor.fetchone()
        if row:
            return RedirectResponse(url=f"/teacher/course/{row[0]}", status_code=303)
    return RedirectResponse(url="/teacher", status_code=303)

@router.get("/teacher/module/{module_id}/lesson/pdf")
async def get_pdf_lesson_redirect(request: Request, module_id: int):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT course_id FROM modules WHERE id = ?", (module_id,))
        row = cursor.fetchone()
        if row:
            return RedirectResponse(url=f"/teacher/course/{row[0]}", status_code=303)
    return RedirectResponse(url="/teacher", status_code=303)

@router.get("/teacher/module/{module_id}/lesson/quiz")
async def get_quiz_lesson_redirect(request: Request, module_id: int):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT course_id FROM modules WHERE id = ?", (module_id,))
        row = cursor.fetchone()
        if row:
            return RedirectResponse(url=f"/teacher/course/{row[0]}", status_code=303)
    return RedirectResponse(url="/teacher", status_code=303)

@router.post("/teacher/course/{course_id}/lesson/youtube")
@router.post("/teacher/course/{course_id}")
async def add_course_level_youtube_lesson(
    request: Request,
    course_id: int,
    title: str = Form(...),
    youtube_url: str = Form(...),
    duration_minutes: int = Form(10),
    module_id: int = Form(None)
):
    require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        target_mod_id = module_id
        if not target_mod_id:
            cursor.execute("SELECT id FROM modules WHERE course_id = ? ORDER BY position ASC, id ASC LIMIT 1", (course_id,))
            mod_row = cursor.fetchone()
            if mod_row:
                target_mod_id = mod_row[0]
            else:
                cursor.execute("INSERT INTO modules (course_id, title, position) VALUES (?, 'Module 1: General Lessons', 1)", (course_id,))
                target_mod_id = cursor.lastrowid

        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (target_mod_id,))
        max_pos = cursor.fetchone()[0] or 0
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'youtube', ?, ?, ?)
        """, (target_mod_id, title.strip(), youtube_url.strip(), max_pos + 1, duration_minutes))

        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"New Lecture Video: {title.strip()}", "A new video lecture has been added to your curriculum.", f"/course/{course_id}", "course", "content_published", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/module/{module_id}/lesson/youtube")
async def add_youtube_lesson(
    request: Request,
    module_id: int,
    course_id: int = Form(...),
    title: str = Form(...),
    youtube_url: str = Form(...),
    duration_minutes: int = Form(10)
):
    require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (module_id,))
        max_pos = cursor.fetchone()[0] or 0
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'youtube', ?, ?, ?)
        """, (module_id, title.strip(), youtube_url.strip(), max_pos + 1, duration_minutes))

        # Notify enrolled students
        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"New Lecture Video: {title.strip()}", f"A new video lecture has been added to your curriculum.", f"/course/{course_id}", "course", "content_published", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/course/{course_id}/lesson/pdf")
async def add_course_level_pdf_lesson(
    request: Request,
    course_id: int,
    title: str = Form(...),
    pdf_file: UploadFile = File(...),
    duration_minutes: int = Form(15),
    module_id: int = Form(None)
):
    require_teacher_or_admin(request)
    ext = os.path.splitext(pdf_file.filename)[1].lower()
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
        
    safe_filename = f"{uuid.uuid4().hex}_{pdf_file.filename}"
    file_path = os.path.join(UPLOAD_DIR, safe_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(pdf_file.file, buffer)

    with get_db() as conn:
        cursor = conn.cursor()
        target_mod_id = module_id
        if not target_mod_id:
            cursor.execute("SELECT id FROM modules WHERE course_id = ? ORDER BY position ASC, id ASC LIMIT 1", (course_id,))
            mod_row = cursor.fetchone()
            if mod_row:
                target_mod_id = mod_row[0]
            else:
                cursor.execute("INSERT INTO modules (course_id, title, position) VALUES (?, 'Module 1: General Lessons', 1)", (course_id,))
                target_mod_id = cursor.lastrowid

        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (target_mod_id,))
        max_pos = cursor.fetchone()[0] or 0
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'pdf', ?, ?, ?)
        """, (target_mod_id, title.strip(), safe_filename, max_pos + 1, duration_minutes))

        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"New Reading Material: {title.strip()}", "A new PDF study document has been uploaded.", f"/course/{course_id}", "course", "content_published", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/module/{module_id}/lesson/pdf")
async def add_pdf_lesson(
    request: Request,
    module_id: int,
    course_id: int = Form(...),
    title: str = Form(...),
    pdf_file: UploadFile = File(...),
    duration_minutes: int = Form(15)
):
    require_teacher_or_admin(request)
    
    # Save PDF securely
    ext = os.path.splitext(pdf_file.filename)[1].lower()
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
        
    safe_filename = f"{uuid.uuid4().hex}_{pdf_file.filename}"
    file_path = os.path.join(UPLOAD_DIR, safe_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(pdf_file.file, buffer)

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (module_id,))
        max_pos = cursor.fetchone()[0] or 0
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'pdf', ?, ?, ?)
        """, (module_id, title.strip(), safe_filename, max_pos + 1, duration_minutes))

        # Notify enrolled students
        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"New Reading Material: {title.strip()}", f"A new PDF study document has been uploaded.", f"/course/{course_id}", "course", "content_published", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/module/{module_id}/lesson/quiz")
async def add_quiz_lesson(
    request: Request,
    module_id: int,
    course_id: int = Form(...),
    title: str = Form(...),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10)
):
    require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (module_id,))
        max_pos = cursor.fetchone()[0] or 0
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'quiz', 'Interactive Quiz', ?, ?)
        """, (module_id, title.strip(), max_pos + 1, duration_minutes))
        lesson_id = cursor.lastrowid
        
        cursor.execute("""
            INSERT INTO quizzes (lesson_id, passing_score, time_limit_minutes)
            VALUES (?, ?, ?)
        """, (lesson_id, passing_score, duration_minutes))

        # Notify enrolled students
        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(enrolled_ids, f"New Timed Assessment: {title.strip()}", f"A new {duration_minutes}-minute quiz assessment is now available.", f"/course/{course_id}", "quiz", "quiz_published", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)

@router.post("/teacher/quiz/{quiz_id}/question")
async def add_quiz_question(
    request: Request,
    quiz_id: int,
    course_id: int = Form(...),
    question_text: str = Form(...),
    option_a: str = Form(...),
    option_b: str = Form(...),
    option_c: str = Form(...),
    option_d: str = Form(...),
    correct_option: str = Form(...),
    explanation: str = Form(None)
):
    require_teacher_or_admin(request)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO quiz_questions (quiz_id, question_text, option_a, option_b, option_c, option_d, correct_option, explanation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            quiz_id,
            question_text.strip(),
            option_a.strip(),
            option_b.strip(),
            option_c.strip(),
            option_d.strip(),
            correct_option.strip().upper(),
            explanation.strip() if explanation else ""
        ))
    return RedirectResponse(url=f"/teacher/course/{course_id}", status_code=303)


# =========================================================================
# SPREADSHEET & GEMINI AI QUIZ CREATION
# =========================================================================

def parse_quiz_spreadsheet(file_bytes: bytes, filename: str) -> list:
    """Parses .xlsx, .xls, or .csv and extracts list of question dictionaries."""
    filename_lower = (filename or "").lower()
    raw_rows = []
    
    if filename_lower.endswith(".xlsx") or filename_lower.endswith(".xls"):
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        sheet = wb.active
        for row in sheet.iter_rows(values_only=True):
            if any(cell is not None and str(cell).strip() != "" for cell in row):
                raw_rows.append([str(c).strip() if c is not None else "" for c in row])
    else: # assume CSV
        try:
            text = file_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = file_bytes.decode("latin1", errors="replace")
        reader = csv.reader(io.StringIO(text))
        for row in reader:
            if any(cell.strip() != "" for cell in row):
                raw_rows.append([cell.strip() for cell in row])

    if not raw_rows:
        raise ValueError("Uploaded file is empty.")

    header = [c.lower() for c in raw_rows[0]]
    def find_col(aliases, default_idx=None):
        for idx, col in enumerate(header):
            for a in aliases:
                if a in col:
                    return idx
        return default_idx

    q_idx = find_col(["question", "prompt", "item"], default_idx=0)
    opt_a_idx = find_col(["option a", "opt a", "choice a", "option_a"], default_idx=1)
    opt_b_idx = find_col(["option b", "opt b", "choice b", "option_b"], default_idx=2)
    opt_c_idx = find_col(["option c", "opt c", "choice c", "option_c"], default_idx=3)
    opt_d_idx = find_col(["option d", "opt d", "choice d", "option_d"], default_idx=4)
    ans_idx = find_col(["correct", "answer", "key", "solution"], default_idx=5)
    exp_idx = find_col(["explanation", "note", "rationale", "reason"], default_idx=6)

    is_header = any(keyword in " ".join(header) for keyword in ["question", "option", "choice", "correct", "answer"])
    data_rows = raw_rows[1:] if is_header else raw_rows

    questions = []
    for r in data_rows:
        def get_val(idx):
            return r[idx].strip() if (idx is not None and idx < len(r)) else ""

        q_text = get_val(q_idx)
        opt_a = get_val(opt_a_idx)
        opt_b = get_val(opt_b_idx)
        opt_c = get_val(opt_c_idx)
        opt_d = get_val(opt_d_idx)
        ans = get_val(ans_idx).upper()
        exp = get_val(exp_idx)

        if ans not in ["A", "B", "C", "D"]:
            if ans in ["1", "OPTION A", "OPT A"] or (ans and ans.lower() == opt_a.lower()):
                ans = "A"
            elif ans in ["2", "OPTION B", "OPT B"] or (ans and ans.lower() == opt_b.lower()):
                ans = "B"
            elif ans in ["3", "OPTION C", "OPT C"] or (ans and ans.lower() == opt_c.lower()):
                ans = "C"
            elif ans in ["4", "OPTION D", "OPT D"] or (ans and ans.lower() == opt_d.lower()):
                ans = "D"
            else:
                ans = "A"

        if q_text and (opt_a or opt_b):
            if not opt_c: opt_c = "None of the above"
            if not opt_d: opt_d = "All of the above"
            questions.append({
                "question_text": q_text,
                "option_a": opt_a,
                "option_b": opt_b,
                "option_c": opt_c,
                "option_d": opt_d,
                "correct_option": ans,
                "explanation": exp
            })

    return questions


@router.get("/teacher/quiz/template/download")
async def download_quiz_template(request: Request, format: str = "xlsx"):
    """Provides a downloadable sample template for quiz uploads in .xlsx or .csv format."""
    require_teacher_or_admin(request)
    
    sample_rows = [
        ["What is the Spanish word for 'Water'?", "Agua", "Fuego", "Tierra", "Aire", "A", "'Agua' is the standard Spanish translation of 'water'."],
        ["Which of the following is the German word for 'Thank you'?", "Bitte", "Danke", "Guten Tag", "Hallo", "B", "'Danke' expresses gratitude in German."],
        ["In French, which is the correct definite article for feminine singular nouns?", "Le", "Les", "La", "Un", "C", "'La' is the singular feminine article (e.g., la pomme)."],
        ["What does the Spanish phrase '¿Cómo estás?' mean in English?", "What time is it?", "How are you?", "Where are you going?", "How much is it?", "B", "'¿Cómo estás?' is the informal way to ask 'How are you?'."],
        ["Which verb means 'to be' in French?", "Avoir", "Faire", "Être", "Aller", "C", "'Être' is the fundamental French verb for 'to be'."]
    ]
    
    if format.lower() == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Question", "Option A", "Option B", "Option C", "Option D", "Correct Option", "Explanation"])
        for r in sample_rows:
            writer.writerow(r)
        csv_bytes = "\ufeff" + out.getvalue()
        return Response(
            content=csv_bytes.encode("utf-8"),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="nexus_lms_quiz_template.csv"'}
        )
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Quiz Template"
        
        headers = ["Question", "Option A", "Option B", "Option C", "Option D", "Correct Option", "Explanation"]
        ws.append(headers)
        
        header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
        align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)
        
        for col_idx, col_name in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = align_center if col_name == "Correct Option" else align_left
        
        for r in sample_rows:
            ws.append(r)
            
        for row in ws.iter_rows(min_row=2, max_row=len(sample_rows)+1):
            for cell in row:
                cell.font = Font(name="Calibri", size=10)
                if cell.column == 6:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.font = Font(name="Calibri", size=10, bold=True)
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")
                    
        col_widths = {"A": 45, "B": 22, "C": 22, "D": 22, "E": 22, "F": 16, "G": 45}
        for col_letter, width in col_widths.items():
            ws.column_dimensions[col_letter].width = width
            
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        
        return Response(
            content=out.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="nexus_lms_quiz_template.xlsx"'}
        )


async def upload_spreadsheet_quiz(
    request: Request,
    file: UploadFile = File(...),
    title: Optional[str] = None,
    passing_score: int = 70,
    duration_minutes: int = 10,
    module_id: Optional[int] = None,
    course_id: Optional[int] = None
):
    """Parses an uploaded .xlsx, .xls, or .csv spreadsheet and generates a full quiz lesson with questions."""
    user = require_teacher_or_admin(request)
    
    # Handle Form parameter defaults if invoked directly
    if hasattr(module_id, "default"):
        module_id = None
    elif module_id is not None:
        try:
            module_id = int(module_id)
        except (ValueError, TypeError):
            module_id = None

    if hasattr(course_id, "default"):
        course_id = None
    elif course_id is not None:
        try:
            course_id = int(course_id)
        except (ValueError, TypeError):
            course_id = None

    if hasattr(title, "default"):
        title = None

    if hasattr(passing_score, "default"):
        passing_score = 70
    else:
        passing_score = int(passing_score)

    if hasattr(duration_minutes, "default"):
        duration_minutes = 10
    else:
        duration_minutes = int(duration_minutes)

    path_params = request.path_params
    if not course_id and "course_id" in path_params:
        course_id = int(path_params["course_id"])
    if not module_id and "module_id" in path_params:
        module_id = int(path_params["module_id"])
        
    with get_db() as conn:
        cursor = conn.cursor()
        
        if not course_id and module_id:
            cursor.execute("SELECT course_id FROM modules WHERE id = ?", (module_id,))
            m_row = cursor.fetchone()
            if m_row:
                course_id = m_row[0]
                
        if not course_id:
            raise HTTPException(status_code=400, detail="Invalid course identifier.")
            
        if not module_id:
            cursor.execute("SELECT id FROM modules WHERE course_id = ? ORDER BY position ASC LIMIT 1", (course_id,))
            m_row = cursor.fetchone()
            if m_row:
                module_id = m_row[0]
            else:
                cursor.execute("INSERT INTO modules (course_id, title, position) VALUES (?, 'Module 1: Assessments', 1)", (course_id,))
                module_id = cursor.lastrowid

    file_bytes = await file.read()
    try:
        parsed_questions = parse_quiz_spreadsheet(file_bytes, file.filename)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse spreadsheet quiz: {str(e)}")

    if not parsed_questions:
        raise HTTPException(status_code=400, detail="No valid questions found in file. Please ensure columns: Question, Option A, Option B, Option C, Option D, Correct Option.")

    final_title = title.strip() if (title and title.strip()) else os.path.splitext(file.filename)[0].replace("_", " ").title()

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (module_id,))
        max_pos = cursor.fetchone()[0] or 0
        
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'quiz', 'Interactive Quiz', ?, ?)
        """, (module_id, final_title, max_pos + 1, duration_minutes))
        lesson_id = cursor.lastrowid
        
        cursor.execute("""
            INSERT INTO quizzes (lesson_id, passing_score, time_limit_minutes)
            VALUES (?, ?, ?)
        """, (lesson_id, passing_score, duration_minutes))
        quiz_id = cursor.lastrowid
        
        for q in parsed_questions:
            cursor.execute("""
                INSERT INTO quiz_questions (quiz_id, question_text, option_a, option_b, option_c, option_d, correct_option, explanation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                quiz_id,
                q["question_text"],
                q["option_a"],
                q["option_b"],
                q["option_c"],
                q["option_d"],
                q["correct_option"],
                q["explanation"]
            ))

        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(
            enrolled_ids,
            f"New Quiz Assessment: {final_title}",
            f"A new assessment with {len(parsed_questions)} questions has been published.",
            f"/course/{course_id}",
            "quiz",
            "quiz_published",
            conn=conn
        )
        log_audit(user["id"], "UPLOAD_QUIZ_SPREADSHEET", "quizzes", str(quiz_id), f"Created quiz '{final_title}' with {len(parsed_questions)} questions via {file.filename}", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}?msg=quiz_uploaded", status_code=303)


@router.post("/teacher/course/{course_id}/quiz/upload")
async def upload_course_spreadsheet_quiz(
    request: Request,
    course_id: int,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10),
    module_id: Optional[int] = Form(None)
):
    return await upload_spreadsheet_quiz(
        request=request, file=file, title=title, passing_score=passing_score,
        duration_minutes=duration_minutes, module_id=module_id, course_id=course_id
    )


@router.post("/teacher/module/{module_id}/quiz/upload")
async def upload_module_spreadsheet_quiz(
    request: Request,
    module_id: int,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10),
    course_id: Optional[int] = Form(None)
):
    return await upload_spreadsheet_quiz(
        request=request, file=file, title=title, passing_score=passing_score,
        duration_minutes=duration_minutes, module_id=module_id, course_id=course_id
    )


async def ai_generate_quiz(
    request: Request,
    topic: str,
    num_questions: int = 5,
    difficulty: str = "Medium",
    passing_score: int = 70,
    duration_minutes: int = 10,
    module_id: Optional[int] = None,
    course_id: Optional[int] = None
):
    """Automatically generates an interactive quiz from a curriculum topic using Gemini AI."""
    user = require_teacher_or_admin(request)
    
    if hasattr(module_id, "default"):
        module_id = None
    elif module_id is not None:
        try:
            module_id = int(module_id)
        except (ValueError, TypeError):
            module_id = None

    if hasattr(course_id, "default"):
        course_id = None
    elif course_id is not None:
        try:
            course_id = int(course_id)
        except (ValueError, TypeError):
            course_id = None

    if hasattr(num_questions, "default"):
        num_questions = 5
    else:
        num_questions = int(num_questions)

    if hasattr(difficulty, "default"):
        difficulty = "Medium"

    if hasattr(passing_score, "default"):
        passing_score = 70
    else:
        passing_score = int(passing_score)

    if hasattr(duration_minutes, "default"):
        duration_minutes = 10
    else:
        duration_minutes = int(duration_minutes)
    
    # Administrator governance check (Option 2: AI for Teachers)
    with get_db() as conn:
        cursor = conn.cursor()
        if user["role"] == "teacher":
            cursor.execute("SELECT value FROM system_settings WHERE key = 'teacher_can_generate_quiz'")
            row = cursor.fetchone()
            allowed = row[0] if row else None
            if not allowed:
                cursor.execute("SELECT value FROM system_settings WHERE key = 'allow_teacher_ai_quiz'")
                r2 = cursor.fetchone()
                allowed = r2[0] if r2 else "1"
            if allowed != "1":
                raise HTTPException(status_code=403, detail="Mylo AI assessment & quiz creation for teachers is currently disabled by the administrator.")

    path_params = request.path_params
    if not course_id and "course_id" in path_params:
        course_id = int(path_params["course_id"])
    if not module_id and "module_id" in path_params:
        module_id = int(path_params["module_id"])
        
    with get_db() as conn:
        cursor = conn.cursor()
        if not course_id and module_id:
            cursor.execute("SELECT course_id FROM modules WHERE id = ?", (module_id,))
            m_row = cursor.fetchone()
            if m_row:
                course_id = m_row[0]
                
        if not course_id:
            raise HTTPException(status_code=400, detail="Invalid course identifier.")

        cursor.execute("SELECT title, subject, department FROM courses WHERE id = ?", (course_id,))
        c_row = cursor.fetchone()
        course_title = c_row[0] if c_row and c_row[0] else "Curriculum Course"
        course_subject = c_row[1] if c_row and c_row[1] else ""
        course_dept = c_row[2] if c_row and c_row[2] else ""

        if not module_id:
            cursor.execute("SELECT id, title, description FROM modules WHERE course_id = ? ORDER BY position ASC LIMIT 1", (course_id,))
            m_row = cursor.fetchone()
            if m_row:
                module_id = m_row[0]
                module_title = m_row[1] or ""
                module_desc = m_row[2] or ""
            else:
                cursor.execute("INSERT INTO modules (course_id, title, position) VALUES (?, 'Module 1: Assessments', 1)", (course_id,))
                module_id = cursor.lastrowid
                module_title = "Module 1: Assessments"
                module_desc = ""
        else:
            cursor.execute("SELECT title, description FROM modules WHERE id = ?", (module_id,))
            m_row = cursor.fetchone()
            module_title = m_row[0] if m_row and m_row[0] else ""
            module_desc = m_row[1] if m_row and m_row[1] else ""

    generated_quiz = generate_ai_quiz(
        topic=topic.strip(),
        num_questions=max(1, min(int(num_questions), 20)),
        difficulty=difficulty.strip(),
        course_title=course_title,
        course_subject=course_subject,
        module_title=module_title,
        module_description=module_desc,
        department=course_dept
    )
    
    quiz_title = generated_quiz.get("title") or f"{topic.strip().title()} Assessment"
    questions = generated_quiz.get("questions", [])
    if not questions:
        raise HTTPException(status_code=500, detail="Failed to generate questions with AI. Please try again.")

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(position) FROM lessons WHERE module_id = ?", (module_id,))
        max_pos = cursor.fetchone()[0] or 0
        
        cursor.execute("""
            INSERT INTO lessons (module_id, title, content_type, content_value, position, duration_minutes)
            VALUES (?, ?, 'quiz', 'Interactive Quiz', ?, ?)
        """, (module_id, quiz_title, max_pos + 1, duration_minutes))
        lesson_id = cursor.lastrowid
        
        cursor.execute("""
            INSERT INTO quizzes (lesson_id, passing_score, time_limit_minutes)
            VALUES (?, ?, ?)
        """, (lesson_id, passing_score, duration_minutes))
        quiz_id = cursor.lastrowid
        
        for q in questions:
            cursor.execute("""
                INSERT INTO quiz_questions (quiz_id, question_text, option_a, option_b, option_c, option_d, correct_option, explanation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                quiz_id,
                q["question_text"],
                q["option_a"],
                q["option_b"],
                q["option_c"],
                q["option_d"],
                q["correct_option"],
                q["explanation"]
            ))

        cursor.execute("SELECT user_id FROM enrollments WHERE course_id = ?", (course_id,))
        enrolled_ids = [r[0] for r in cursor.fetchall()]
        notify_users(
            enrolled_ids,
            f"New AI-Generated Quiz: {quiz_title}",
            f"A new interactive quiz on '{topic}' ({len(questions)} questions) is ready for you.",
            f"/course/{course_id}",
            "quiz",
            "quiz_published",
            conn=conn
        )
        log_audit(user["id"], "AI_GENERATE_QUIZ", "quizzes", str(quiz_id), f"Auto-generated quiz '{quiz_title}' ({len(questions)} questions) on topic '{topic}' using Gemini AI", conn=conn)

    return RedirectResponse(url=f"/teacher/course/{course_id}?msg=ai_quiz_generated", status_code=303)


@router.post("/teacher/course/{course_id}/quiz/ai-generate")
async def ai_generate_course_quiz(
    request: Request,
    course_id: int,
    topic: str = Form(...),
    num_questions: int = Form(5),
    difficulty: str = Form("Medium"),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10),
    module_id: Optional[int] = Form(None)
):
    return await ai_generate_quiz(
        request=request, course_id=course_id, module_id=module_id,
        topic=topic, num_questions=num_questions, difficulty=difficulty,
        passing_score=passing_score, duration_minutes=duration_minutes
    )

@router.post("/teacher/module/{module_id}/quiz/ai-generate")
async def ai_generate_module_quiz(
    request: Request,
    module_id: int,
    topic: str = Form(...),
    num_questions: int = Form(5),
    difficulty: str = Form("Medium"),
    passing_score: int = Form(70),
    duration_minutes: int = Form(10),
    course_id: Optional[int] = Form(None)
):
    return await ai_generate_quiz(
        request=request, course_id=course_id, module_id=module_id,
        topic=topic, num_questions=num_questions, difficulty=difficulty,
        passing_score=passing_score, duration_minutes=duration_minutes
    )

# ===================================================================
# LIVE CLASS MANAGEMENT ENDPOINTS
# ===================================================================

@router.post("/api/live-classes/create")
async def api_create_live_class(
    request: Request,
    course_id: int = Form(...),
    title: str = Form(...),
    platform: str = Form("zoom"),
    meeting_url: str = Form(...),
    scheduled_at: str = Form(...),
    meeting_id: Optional[str] = Form(""),
    meeting_passcode: Optional[str] = Form(""),
    duration_minutes: int = Form(60),
    description: Optional[str] = Form("")
):
    user = require_teacher_or_admin(request)
    from app.database import create_live_class
    try:
        new_class = create_live_class(
            course_id=course_id,
            teacher_id=user["id"],
            title=title,
            meeting_url=meeting_url,
            scheduled_at=scheduled_at,
            platform=platform,
            meeting_id=meeting_id or "",
            meeting_passcode=meeting_passcode or "",
            duration_minutes=duration_minutes,
            description=description or ""
        )
        return JSONResponse({"status": "success", "data": new_class, "message": "Live class scheduled successfully!"})
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/api/live-classes/{live_class_id}/status")
async def api_update_live_class_status(
    request: Request,
    live_class_id: int,
    status: str = Form(...)
):
    user = require_teacher_or_admin(request)
    from app.database import update_live_class_status
    update_live_class_status(live_class_id, status)
    return JSONResponse({"status": "success", "message": f"Live class marked as {status}"})

@router.post("/api/live-classes/{live_class_id}/delete")
async def api_delete_live_class(
    request: Request,
    live_class_id: int
):
    user = require_teacher_or_admin(request)
    from app.database import delete_live_class
    delete_live_class(live_class_id)
    return JSONResponse({"status": "success", "message": "Live class deleted successfully."})

@router.post("/api/live-classes/questions/{question_id}/answer")
async def api_answer_live_class_question(
    request: Request,
    question_id: int,
    answer_text: str = Form(...)
):
    user = require_teacher_or_admin(request)
    from app.database import answer_live_class_question
    answer_live_class_question(question_id, answer_text)
    return JSONResponse({"status": "success", "message": "Question answered successfully."})

@router.get("/api/teacher/course/{course_id}/answer-sheets")
async def teacher_get_answer_sheets(request: Request, course_id: int):
    user = require_teacher_or_admin(request)
    submissions = get_course_answer_sheet_submissions(course_id)
    return JSONResponse(content={"submissions": submissions})

@router.post("/api/answer-sheet/{submission_id}/evaluate")
async def teacher_evaluate_answer_sheet(
    request: Request,
    submission_id: int,
    marks_awarded: float = Form(...),
    max_marks: float = Form(20.0),
    feedback: str = Form(...)
):
    """Teacher marks paper, adds critique comments, and completes evaluation."""
    user = require_teacher_or_admin(request)
    sub = complete_answer_sheet_evaluation(
        submission_id=submission_id,
        marks_awarded=marks_awarded,
        max_marks=max_marks,
        feedback=feedback,
        evaluated_by=user["id"]
    )
    
    # Notify student that their answer copy has been evaluated with comments
    if sub and sub.get("user_id"):
        notify_users(
            [sub["user_id"]],
            f"Answer Copy Evaluated: {sub.get('course_title', 'Course')}",
            f"Your UPSC answer copy has been evaluated by {user['full_name']}. Score: {marks_awarded}/{max_marks}. Comments: {feedback[:100]}...",
            link=f"/course/{sub.get('course_id')}#mainsAnswerSheetSection",
            category="feedback",
            event_type="answer_copy_evaluated"
        )

    return JSONResponse(content={"status": "success", "submission": sub})

# =========================================================================
# ONE-ON-ONE MENTORING ROUTES FOR TEACHERS
# =========================================================================

@router.post("/api/mentoring/teacher-request")
async def api_teacher_mentoring_request(
    request: Request,
    student_id: int = Form(...),
    topic: str = Form(...),
    description: Optional[str] = Form(""),
    scheduled_date: str = Form(...),
    scheduled_time: str = Form(...),
    course_id: Optional[int] = Form(None)
):
    """Teacher initiates a 1-on-1 mentoring session with a specific student."""
    user = require_teacher_or_admin(request)

    session = create_teacher_mentoring_request(
        teacher_id=user["id"],
        student_id=student_id,
        course_id=course_id,
        topic=topic,
        description=description,
        scheduled_date=scheduled_date,
        scheduled_time=scheduled_time
    )

    # Notify student that teacher requested a 1-on-1 session
    notify_users(
        [student_id],
        f"1-on-1 Mentoring Invitation: {user['full_name']}",
        f"Teacher {user['full_name']} has invited you for a 1-on-1 mentoring session on '{topic}'. Please review and confirm or suggest your date & time.",
        link="/student#mentoringSessions",
        category="mentoring",
        event_type="mentoring_teacher_requested"
    )

    return JSONResponse({"status": "success", "session": session})

@router.post("/api/mentoring/{session_id}/complete")
async def api_complete_mentoring_session(
    request: Request,
    session_id: int,
    teacher_notes: Optional[str] = Form("")
):
    """Teacher marks the 1-on-1 session as completed with guidance notes."""
    user = require_teacher_or_admin(request)
    complete_mentoring_session(session_id=session_id, teacher_notes=teacher_notes)

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT student_id, topic FROM mentoring_sessions WHERE id = ?", (session_id,))
        sess = cursor.fetchone()
        if sess:
            notify_users(
                [sess["student_id"]],
                f"1-on-1 Mentoring Completed: {sess['topic']}",
                f"Your 1-on-1 session on '{sess['topic']}' has been concluded by {user['full_name']}. Guidance notes: {teacher_notes or 'Session completed successfully.'}",
                link="/student#mentoringSessions",
                category="mentoring",
                event_type="mentoring_completed",
                conn=conn
            )

    return JSONResponse({"status": "success", "message": "Mentoring session marked as completed."})


@router.get("/api/teacher/enrolled-students")
async def api_teacher_enrolled_students(
    request: Request,
    search: Optional[str] = None,
    course_id: Optional[int] = None,
    page: int = 1,
    page_size: int = 50
):
    """High-scale paginated student roster API for Teacher Studio (supports 7,000+ students)."""
    user = require_teacher_or_admin(request)
    is_admin_user = user["role"] in ADMIN_ROLES
    page = max(1, page)
    page_size = min(200, max(10, page_size))
    offset = (page - 1) * page_size

    where_clauses = ["c.status != 'deleted'"]
    params = []
    if not is_admin_user:
        where_clauses.append("c.teacher_id = ?")
        params.append(user["id"])
    if course_id:
        where_clauses.append("c.id = ?")
        params.append(course_id)
    if search and search.strip():
        q = f"%{search.strip()}%"
        where_clauses.append("(u.full_name LIKE ? OR u.user_id LIKE ? OR u.email LIKE ? OR c.code LIKE ?)")
        params.extend([q, q, q, q])

    where_sql = " AND ".join(where_clauses)
    with get_read_db() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT COUNT(DISTINCT u.id || '-' || c.id)
            FROM enrollments e
            JOIN users u ON e.user_id = u.id
            JOIN courses c ON e.course_id = c.id
            WHERE {where_sql}
        """, tuple(params))
        total = cursor.fetchone()[0]

        cursor.execute(f"""
            SELECT DISTINCT u.id, u.user_id, u.full_name, u.email, u.phone, u.avatar_url,
                   u.school_name, u.guardian_name, u.district, u.state,
                   c.id as course_id, c.title as course_title, c.code as course_code
            FROM enrollments e
            JOIN users u ON e.user_id = u.id
            JOIN courses c ON e.course_id = c.id
            WHERE {where_sql}
            ORDER BY u.full_name ASC
            LIMIT ? OFFSET ?
        """, tuple(params + [page_size, offset]))
        rows = [dict(r) for r in cursor.fetchall()]

    return JSONResponse({
        "status": "success",
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "students": rows
    })


