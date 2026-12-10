from fastapi import APIRouter, Request, Form, Response, Depends, HTTPException, status, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from app.templates_config import templates
from app.database import (
    get_db, get_read_db, UPLOAD_DIR, update_system_settings, log_audit,
    get_teacher_departments, get_teacher_all_answer_sheets,
    get_courses_for_state, get_state_config, notify_users
)
from app.auth import (
    verify_password, hash_password, create_access_token, get_current_user,
    ADMIN_ROLES, invalidate_user_cache
)
from app.cache import record_heartbeat, analytics_cache
from app.utils import normalize_name, generate_unique_student_id, INDIAN_STATES
import os
import uuid
import shutil

router = APIRouter()

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    user = get_current_user(request, include_courses=False)
    if user:
        if user["must_change_password"]:
            return RedirectResponse(url="/setup-account", status_code=303)
        if user["role"] == "teacher":
            return RedirectResponse(url="/teacher", status_code=303)
        elif user["role"] in ADMIN_ROLES or user["role"] == "dashboard_viewer":
            return RedirectResponse(url="/department", status_code=303)
        return RedirectResponse(url="/student", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})

@router.post("/login")
async def login_action(
    request: Request,
    response: Response,
    user_id: str = Form(...),
    password: str = Form(...)
):
    user_id = user_id.strip()
    with get_read_db() as conn:
        cursor = conn.cursor()
        # Search by user_id OR email (case-insensitive)
        cursor.execute(
            """
            SELECT * FROM users 
            WHERE user_id = ? COLLATE NOCASE 
               OR email = ? COLLATE NOCASE
            """, 
            (user_id, user_id)
        )
        user = cursor.fetchone()

    # Strict cryptographic password validation (zero dummy/hardcoded bypasses)
    valid_password = bool(user and verify_password(password, user["password_hash"]))

    if not user or not valid_password:
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": "Invalid Email / User ID or Password. Please check your credentials.",
            "user_id": user_id
        }, status_code=400)

    record_heartbeat(user["id"])
    token = create_access_token({"sub": user["user_id"], "role": user["role"]})
    
    # Redirect based on status & role
    target_url = "/student"
    if user["must_change_password"]:
        target_url = "/setup-account"
    elif user["role"] == "teacher":
        target_url = "/teacher"
    elif user["role"] in ADMIN_ROLES or user["role"] == "dashboard_viewer":
        target_url = "/department"

    redirect = RedirectResponse(url=target_url, status_code=303)
    redirect.set_cookie(
        key="lms_token",
        value=token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax"
    )
    return redirect


@router.get("/api/public/states/{state_name}/courses")
async def api_public_state_courses(state_name: str):
    """Returns courses/schemes mapped to the selected state for student signup."""
    courses = get_courses_for_state(state_name)
    state_cfg = get_state_config(state_name)
    return JSONResponse({
        "status": "success",
        "state": state_name,
        "courses": courses,
        "scheme_title": state_cfg.get("scheme_title") if state_cfg else "",
        "primary_color": state_cfg.get("primary_color") if state_cfg else "#4f46e5"
    })


@router.get("/signup", response_class=HTMLResponse)
async def student_signup_page(request: Request):
    """Student-only self-registration portal with state & state-course filtering."""
    user = get_current_user(request, include_courses=False)
    if user:
        if user["role"] == "teacher":
            return RedirectResponse(url="/teacher", status_code=303)
        elif user["role"] in ADMIN_ROLES or user["role"] == "dashboard_viewer":
            return RedirectResponse(url="/department", status_code=303)
        return RedirectResponse(url="/student", status_code=303)
    return templates.TemplateResponse("signup.html", {
        "request": request,
        "states": INDIAN_STATES,
        "error": None,
        "form_data": {}
    })


@router.post("/signup")
async def student_signup_action(
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    state: str = Form(...),
    course_id: str = Form("unlisted"),
    password: str = Form(...),
    confirm_password: str = Form(...),
    phone: str = Form(""),
    guardian_name: str = Form(""),
    school_name: str = Form(""),
    udise_code: str = Form(""),
    district: str = Form("")
):
    """
    Registers a STUDENT account exclusively:
      - Selects Indian State -> only courses mapped to that state are eligible.
      - UDISE No. is optional and may be left blank.
      - All self-signups enter 'pending' approval_status until approved by Admin before seeing courses/content.
    """
    clean_name = full_name.strip()
    clean_email = email.strip().lower()
    clean_state = state.strip()
    clean_course_sel = (course_id or "unlisted").strip()
    clean_phone = phone.strip()
    clean_guardian = guardian_name.strip()
    clean_school = school_name.strip()
    clean_udise = udise_code.strip()
    clean_district = district.strip()

    form_data = {
        "full_name": clean_name,
        "email": clean_email,
        "state": clean_state,
        "course_id": clean_course_sel,
        "phone": clean_phone,
        "guardian_name": clean_guardian,
        "school_name": clean_school,
        "udise_code": clean_udise,
        "district": clean_district
    }

    def _err(msg):
        return templates.TemplateResponse("signup.html", {
            "request": request,
            "states": INDIAN_STATES,
            "error": msg,
            "form_data": form_data
        }, status_code=400)

    if not clean_name:
        return _err("Full Name is required.")
    if not clean_email or "@" not in clean_email:
        return _err("A valid email address is required.")
    if clean_state not in INDIAN_STATES:
        return _err("Please select a valid Indian State or Union Territory.")
    if len(password) < 6:
        return _err("Password must be at least 6 characters long.")
    if password != confirm_password:
        return _err("Passwords do not match.")

    selected_course_int = None
    is_unlisted = (clean_course_sel.lower() == "unlisted" or clean_course_sel == "")
    if not is_unlisted:
        try:
            selected_course_int = int(clean_course_sel)
        except ValueError:
            return _err("Invalid course selection.")

    pwd_hash = hash_password(password)

    with get_db() as conn:
        cursor = conn.cursor()

        # Check email uniqueness
        cursor.execute("SELECT id FROM users WHERE email = ? COLLATE NOCASE", (clean_email,))
        if cursor.fetchone():
            return _err("An account with this email address already exists. Please sign in.")

        dept_name = "Global Pool"
        requested_course_title = None
        if selected_course_int is not None:
            # Verify course is published AND explicitly mapped to selected state
            cursor.execute("""
                SELECT c.id, c.title, c.department
                FROM state_courses sc
                JOIN courses c ON sc.course_id = c.id
                WHERE sc.state_name = ? COLLATE NOCASE
                  AND c.id = ?
                  AND c.is_published = 1 AND c.status = 'published' AND c.deleted_at IS NULL
            """, (clean_state, selected_course_int))
            course_row = cursor.fetchone()
            if not course_row:
                return _err(f"Selected course is not available for {clean_state}. Choose an eligible course or select 'My course is not listed'.")
            dept_name = course_row["department"] or "Global Pool"
            requested_course_title = course_row["title"]

        new_uid = generate_unique_student_id(cursor)
        cursor.execute("""
            INSERT INTO users (
                user_id, full_name, department, email, password_hash, role,
                must_change_password, guardian_name, school_name, udise_code, district, state, phone,
                normalized_name, normalized_guardian, signup_course_unlisted,
                approval_status, requested_course_id,
                last_active_at, created_at
            ) VALUES (?, ?, ?, ?, ?, 'student', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """, (
            new_uid, clean_name, dept_name, clean_email, pwd_hash,
            clean_guardian, clean_school, clean_udise, clean_district, clean_state, clean_phone,
            normalize_name(clean_name), normalize_name(clean_guardian),
            1 if is_unlisted else 0, selected_course_int
        ))
        new_student_int_id = cursor.lastrowid

        # Do NOT enroll until Admin approves; log & notify admins instead
        if selected_course_int is not None:
            log_audit(
                new_student_int_id,
                "STUDENT_SELF_SIGNUP_PENDING",
                "users",
                new_uid,
                f"Student '{clean_name}' signed up in state '{clean_state}' requesting course #{selected_course_int} (waiting for admin approval)",
                conn=conn
            )
            admin_msg = f"Student {clean_name} ({new_uid}) from {clean_state} signed up for '{requested_course_title}' and is waiting for approval."
        else:
            log_audit(
                new_student_int_id,
                "STUDENT_SELF_SIGNUP_GLOBAL_POOL_PENDING",
                "users",
                new_uid,
                f"Student '{clean_name}' signed up in state '{clean_state}' with 'My course is not listed' (waiting for admin approval)",
                conn=conn
            )
            admin_msg = f"Student {clean_name} ({new_uid}) from {clean_state} signed up ('My course is not listed' - Global Pool) and is waiting for approval."

        cursor.execute("SELECT id FROM users WHERE role IN ('super_admin', 'department_admin')")
        admin_ids = [r[0] for r in cursor.fetchall()]
        if admin_ids:
            notify_users(
                admin_ids,
                f"New Student Waiting for Approval: {clean_name}",
                admin_msg,
                link="/department?tab=students&approval_filter=pending",
                category="account",
                event_type="student_signup_pending",
                conn=conn
            )

    analytics_cache.clear()
    token = create_access_token({"sub": new_uid, "role": "student"})
    redirect = RedirectResponse(url="/student", status_code=303)
    redirect.set_cookie(
        key="lms_token",
        value=token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax"
    )
    return redirect

@router.get("/setup-account", response_class=HTMLResponse)
async def setup_account_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("setup_account.html", {"request": request, "user": user, "error": None})

@router.post("/setup-account")
async def setup_account_action(
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    email: str = Form(None)
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    if len(new_password) < 6:
        return templates.TemplateResponse("setup_account.html", {
            "request": request, "user": user, "error": "Password must be at least 6 characters long."
        }, status_code=400)

    if new_password != confirm_password:
        return templates.TemplateResponse("setup_account.html", {
            "request": request, "user": user, "error": "Passwords do not match."
        }, status_code=400)

    email_clean = email.strip() if email else None
    new_hash = hash_password(new_password)

    with get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE users 
                SET password_hash = ?, email = ?, must_change_password = 0 
                WHERE id = ?
            """, (new_hash, email_clean, user["id"]))
        except Exception as e:
            if "UNIQUE constraint failed: users.email" in str(e):
                return templates.TemplateResponse("setup_account.html", {
                    "request": request, "user": user, "error": "This email address is already connected to another account."
                }, status_code=400)
            raise e

    invalidate_user_cache(user["user_id"])

    # Redirect to their appropriate destination
    dest = "/student"
    if user["role"] == "teacher":
        dest = "/teacher"
    elif user["role"] in ADMIN_ROLES or user["role"] == "dashboard_viewer":
        dest = "/department"
        
    return RedirectResponse(url=dest, status_code=303)

@router.get("/logout")
async def logout():
    redirect = RedirectResponse(url="/login", status_code=303)
    redirect.delete_cookie("lms_token")
    return redirect

@router.get("/profile", response_class=HTMLResponse)
async def view_profile(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    with get_db() as conn:
        cursor = conn.cursor()
        
        # Student specific profile data
        enrolled_courses = []
        quiz_history = []
        requested_course = None
        teacher_courses = []
        teacher_stats = {}

        if user["role"] == "student":
            if user.get("is_approved", True):
                cursor.execute("""
                    SELECT c.id, c.title, c.code, c.department, e.enrolled_at, e.completed_at,
                           (SELECT COUNT(*) FROM lessons l JOIN modules m ON l.module_id = m.id WHERE m.course_id = c.id) as total_lessons,
                           (SELECT COUNT(*) FROM lesson_progress lp 
                            JOIN lessons l ON lp.lesson_id = l.id 
                            JOIN modules m ON l.module_id = m.id 
                            WHERE m.course_id = c.id AND lp.user_id = ? AND lp.is_completed = 1) as completed_lessons
                    FROM enrollments e
                    JOIN courses c ON e.course_id = c.id
                    WHERE e.user_id = ?
                      AND c.is_published = 1
                      AND c.status = 'published'
                      AND c.deleted_at IS NULL
                    ORDER BY e.enrolled_at DESC
                """, (user["id"], user["id"]))
                for r in cursor.fetchall():
                    c = dict(r)
                    tot = c["total_lessons"]
                    comp = c["completed_lessons"]
                    c["progress_percent"] = round((comp / tot * 100) if tot > 0 else 0)
                    enrolled_courses.append(c)

                cursor.execute("""
                    SELECT qa.*, q.passing_score, l.title as lesson_title, c.title as course_title, c.code as course_code
                    FROM quiz_attempts qa
                    JOIN quizzes q ON qa.quiz_id = q.id
                    JOIN lessons l ON q.lesson_id = l.id
                    JOIN modules m ON l.module_id = m.id
                    JOIN courses c ON m.course_id = c.id
                    WHERE qa.user_id = ?
                      AND c.is_published = 1
                      AND c.status = 'published'
                      AND c.deleted_at IS NULL
                    ORDER BY qa.attempted_at DESC
                    LIMIT 20
                """, (user["id"],))
                quiz_history = [dict(q) for q in cursor.fetchall()]
            elif user.get("requested_course_id"):
                cursor.execute("SELECT id, title, code FROM courses WHERE id = ? AND status != 'deleted'", (user["requested_course_id"],))
                rc = cursor.fetchone()
                if rc:
                    requested_course = dict(rc)

        elif user["role"] == "teacher":
            cursor.execute("""
                SELECT c.*,
                       (SELECT COUNT(*) FROM enrollments WHERE course_id = c.id) as enrolled_count
                FROM courses c
                WHERE c.teacher_id = ? AND c.status != 'deleted'
                ORDER BY c.created_at DESC
            """, (user["id"],))
            teacher_courses = [dict(c) for c in cursor.fetchall()]
            
            cursor.execute("""
                SELECT COUNT(DISTINCT e.user_id) 
                FROM enrollments e 
                JOIN courses c ON e.course_id = c.id 
                WHERE c.teacher_id = ? AND c.status != 'deleted'
            """, (user["id"],))
            teacher_stats["unique_students"] = cursor.fetchone()[0]
            teacher_stats["total_courses"] = len(teacher_courses)
            
            # Fetch assigned departments for teacher
            teacher_departments_list = get_teacher_departments(user["id"], conn=conn)
            
            # Fetch all student answer sheets submitted for this teacher's courses
            teacher_answer_sheets = get_teacher_all_answer_sheets(user["id"])

    return templates.TemplateResponse("profile.html", {
        "request": request,
        "user": user,
        "enrolled_courses": enrolled_courses,
        "quiz_history": quiz_history,
        "requested_course": requested_course,
        "teacher_courses": teacher_courses,
        "teacher_stats": teacher_stats,
        "teacher_departments_list": teacher_departments_list if user["role"] == "teacher" else [],
        "teacher_answer_sheets": teacher_answer_sheets if user["role"] == "teacher" else [],
        "saved": request.query_params.get("saved"),
        "error": request.query_params.get("error")
    })

@router.post("/profile/update")
async def update_profile(
    request: Request,
    full_name: str = Form(None),
    designation: str = Form(None),
    department: str = Form(None),
    school_name: str = Form(None),
    udise_code: str = Form(None),
    email: str = Form(None),
    phone: str = Form(None),
    guardian_name: str = Form(None),
    block: str = Form(None),
    district: str = Form(None),
    state: str = Form(None),
    pincode: str = Form(None),
    bio: str = Form(None),
    current_password: str = Form(None),
    new_password: str = Form(None),
    avatar_file: UploadFile = File(None)
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    clean_email = email.strip() if isinstance(email, str) and email.strip() else None
    clean_name = full_name.strip() if isinstance(full_name, str) and full_name.strip() else user["full_name"]
    clean_desig = designation.strip() if isinstance(designation, str) and designation.strip() else (user.get("designation") or "")
    clean_dept = department.strip() if isinstance(department, str) and department.strip() else user.get("department", "")
    # Non-admins cannot modify their department affiliation in the profile
    if user["role"] not in ADMIN_ROLES:
        clean_dept = user.get("department", "")
    clean_school = school_name.strip() if isinstance(school_name, str) and school_name.strip() else user.get("school_name", "")
    clean_udise = udise_code.strip() if isinstance(udise_code, str) else (user.get("udise_code") or "")
    clean_phone = phone.strip() if isinstance(phone, str) and phone.strip() else (user.get("phone") or "")
    clean_guardian = guardian_name.strip() if isinstance(guardian_name, str) and guardian_name.strip() else (user.get("guardian_name") or "")
    clean_block = block.strip() if isinstance(block, str) and block.strip() else (user.get("block") or "")
    clean_district = district.strip() if isinstance(district, str) and district.strip() else (user.get("district") or "")
    clean_state = state.strip() if isinstance(state, str) and state.strip() else (user.get("state") or "")
    clean_pincode = pincode.strip() if isinstance(pincode, str) and pincode.strip() else (user.get("pincode") or "")
    clean_bio = bio.strip() if isinstance(bio, str) and bio.strip() else (user.get("bio") or "")

    final_avatar = user.get("avatar_url") or ""
    if hasattr(avatar_file, "filename") and avatar_file.filename:
        ext = os.path.splitext(avatar_file.filename)[1].lower()
        if ext in [".png", ".jpg", ".jpeg", ".svg", ".webp"]:
            avatars_dir = os.path.join(UPLOAD_DIR, "avatars")
            os.makedirs(avatars_dir, exist_ok=True)
            safe_avatar_name = f"avatar_{uuid.uuid4().hex[:8]}{ext}"
            file_path = os.path.join(avatars_dir, safe_avatar_name)
            contents = await avatar_file.read()
            if contents:
                with open(file_path, "wb") as buffer:
                    buffer.write(contents)
                final_avatar = f"/static/uploads/avatars/{safe_avatar_name}"

    with get_db() as conn:
        cursor = conn.cursor()

        # Update all profile fields (UDISE code is optional and can be left blank)
        cursor.execute("""
            UPDATE users 
            SET full_name = ?, designation = ?, department = ?, school_name = ?, udise_code = ?,
                phone = ?, guardian_name = ?, block = ?, district = ?, state = ?,
                pincode = ?, bio = ?, avatar_url = ?,
                normalized_name = ?, normalized_guardian = ?
            WHERE id = ?
        """, (
            clean_name, clean_desig, clean_dept, clean_school, clean_udise,
            clean_phone, clean_guardian, clean_block, clean_district, clean_state,
            clean_pincode, clean_bio, final_avatar,
            normalize_name(clean_name), normalize_name(clean_guardian),
            user["id"]
        ))

        # If admin changed department, update system settings branding as well
        if user["role"] in ADMIN_ROLES and clean_dept:
            update_system_settings({"department_name": clean_dept}, conn=conn)

        # Audit log profile modification
        log_audit(
            user["id"],
            "UPDATE_PROFILE",
            "users",
            str(user["id"]),
            f"User updated profile: Name='{clean_name}', Role='{user['role']}'",
            conn=conn
        )

        # Password update if requested
        if isinstance(new_password, str) and new_password.strip():
            curr_pass = current_password.strip() if isinstance(current_password, str) else ""
            cursor.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],))
            pw_row = cursor.fetchone()
            existing_hash = pw_row["password_hash"] if pw_row else ""
            if not existing_hash or not verify_password(curr_pass, existing_hash):
                return RedirectResponse(url="/profile?error=Incorrect+current+password", status_code=303)
            if len(new_password.strip()) < 6:
                return RedirectResponse(url="/profile?error=New+password+must+be+at+least+6+characters", status_code=303)
            new_hash = hash_password(new_password.strip())
            cursor.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user["id"]))

        # Email update
        if clean_email and clean_email != user.get("email"):
            try:
                cursor.execute("UPDATE users SET email = ? WHERE id = ?", (clean_email, user["id"]))
            except Exception as e:
                if "UNIQUE constraint failed: users.email" in str(e):
                    return RedirectResponse(url="/profile?error=Email+already+in+use+by+another+account", status_code=303)
                raise e

    invalidate_user_cache(user["user_id"])
    return RedirectResponse(url="/profile?saved=1", status_code=303)
