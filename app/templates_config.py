import os
from fastapi.templating import Jinja2Templates
from app.database import get_system_settings
from app.auth import is_admin, is_super_admin, ADMIN_ROLES

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Expose branding & role helpers dynamically to every Jinja2 template
templates.env.globals["get_branding"] = get_system_settings
templates.env.globals["is_admin"] = is_admin
templates.env.globals["is_super_admin"] = is_super_admin
templates.env.globals["ADMIN_ROLES"] = ADMIN_ROLES
