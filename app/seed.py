import os
from app.database import init_db, get_db
from app.auth import hash_password


def ensure_super_admin() -> None:
    """
    Ensures the configured Super Admin account exists when LMS_SUPER_ADMIN_EMAIL
    and LMS_SUPER_ADMIN_PASSWORD environment variables are provided, without
    embedding plaintext credentials in source control.
    """
    super_email = os.environ.get("LMS_SUPER_ADMIN_EMAIL", "").strip().lower()
    super_pass = os.environ.get("LMS_SUPER_ADMIN_PASSWORD", "")
    if not super_email or not super_pass:
        return

    hashed_pw = hash_password(super_pass)
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id FROM users WHERE email = ? COLLATE NOCASE OR role = 'super_admin' OR is_super_admin = 1 LIMIT 1",
            (super_email,)
        )
        existing = cursor.fetchone()
        if existing:
            cursor.execute("""
                UPDATE users
                SET email = ?,
                    password_hash = ?,
                    role = 'super_admin',
                    is_super_admin = 1,
                    designation = 'Super Admin',
                    must_change_password = 0
                WHERE id = ?
            """, (super_email, hashed_pw, existing["id"]))
        else:
            cursor.execute("""
                INSERT INTO users (
                    user_id, full_name, department, email, password_hash, role,
                    is_super_admin, designation, must_change_password
                ) VALUES (?, ?, ?, ?, ?, 'super_admin', 1, 'Super Admin', 0)
            """, ("SUPER-ADMIN", "Rishu", "Foreign Language", super_email, hashed_pw))


def seed_data():
    """Initializes schema & indexes without seeding public dummy accounts."""
    init_db()
    ensure_super_admin()


if __name__ == "__main__":
    seed_data()
