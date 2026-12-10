import os
import time
import jwt
import bcrypt
from typing import Optional, Dict, Any
from fastapi import Request, HTTPException, status
from app.database import get_read_db
from app.cache import auth_user_cache, invalidate_user_cache

SECRET_KEY = os.environ.get("LMS_SECRET_KEY", "custom-lms-super-secret-key-2026")
ALGORITHM = "HS256"
TOKEN_EXPIRE_SECONDS = 60 * 60 * 24 * 7  # 7 days

ADMIN_ROLES = ("super_admin", "department_admin")


def is_admin(user: Optional[Dict[str, Any]]) -> bool:
    return bool(user and user.get("role") in ADMIN_ROLES)


def is_super_admin(user: Optional[Dict[str, Any]]) -> bool:
    return bool(user and (user.get("role") == "super_admin" or user.get("is_super_admin")))


def hash_password(password: str) -> str:
    pwd_bytes = password.encode('utf-8')
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))
    except Exception:
        return False


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = int(time.time()) + TOKEN_EXPIRE_SECONDS
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except Exception:
        return None


def get_current_user(request: Request, include_courses: bool = True) -> Optional[Dict[str, Any]]:
    token = request.cookies.get("lms_token")
    if not token:
        # Check Authorization header as fallback
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]

    if not token:
        return None

    payload = decode_access_token(token)
    if not payload or "sub" not in payload:
        return None

    user_id = payload["sub"]
    cache_key = f"user:{user_id}:{1 if include_courses else 0}"
    cached = auth_user_cache.get(cache_key)
    if cached is not None:
        return dict(cached)

    with get_read_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        user = cursor.fetchone()
        if user:
            user_dict = dict(user)
            # Remove sensitive password hash from session user object
            user_dict.pop("password_hash", None)
            user_dict["is_admin"] = user_dict.get("role") in ADMIN_ROLES
            user_dict["is_super"] = (user_dict.get("role") == "super_admin" or bool(user_dict.get("is_super_admin")))
            approval_status = user_dict.get("approval_status") or "approved"
            user_dict["approval_status"] = approval_status
            user_dict["is_approved"] = (user_dict.get("role") != "student" or approval_status == "approved")

            if include_courses and user_dict.get("role") == "student":
                if user_dict["is_approved"]:
                    cursor.execute("""
                        SELECT c.id, c.code, c.title
                        FROM enrollments e
                        JOIN courses c ON e.course_id = c.id
                        WHERE e.user_id = ? 
                          AND c.is_published = 1 
                          AND c.status = 'published' 
                          AND c.deleted_at IS NULL
                        ORDER BY e.enrolled_at DESC
                    """, (user_dict["id"],))
                    courses = [dict(c) for c in cursor.fetchall()]
                else:
                    courses = []
                user_dict["enrolled_courses"] = courses
                user_dict["enrolled_courses_summary"] = ", ".join(c["title"] for c in courses) if courses else ""

            auth_user_cache.set(cache_key, user_dict, ttl=10.0)
            return dict(user_dict)
    return None


def require_role(allowed_roles: list):
    def role_checker(request: Request):
        user = get_current_user(request)
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not logged in")
        if user["role"] == "super_admin" or user.get("is_super_admin"):
            return user
        if user["role"] not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
        return user
    return role_checker
