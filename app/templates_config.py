import os
from fastapi.templating import Jinja2Templates
from app.database import get_system_settings, get_state_config
from app.auth import is_admin, is_super_admin, ADMIN_ROLES
from app.utils import INDIAN_STATES

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


def get_user_state_config(user):
    """Returns uploaded state branding/colors/banner/logo if user has a state assigned."""
    if not user or not isinstance(user, dict):
        return None
    st = user.get("state")
    if not st:
        return None
    return get_state_config(st)


# Expose branding, state configs & role helpers dynamically to every Jinja2 template
templates.env.globals["get_branding"] = get_system_settings
templates.env.globals["get_user_state_config"] = get_user_state_config
templates.env.globals["get_state_config"] = get_state_config
templates.env.globals["INDIAN_STATES"] = INDIAN_STATES
templates.env.globals["is_admin"] = is_admin
templates.env.globals["is_super_admin"] = is_super_admin
templates.env.globals["ADMIN_ROLES"] = ADMIN_ROLES
