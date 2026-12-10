import os
import asyncio
import anyio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from app.database import init_db, flush_pending_heartbeats, UPLOAD_DIR
from app.seed import seed_data
from app.auth import get_current_user, ADMIN_ROLES

from app.routes.auth_routes import router as auth_router
from app.routes.student_routes import router as student_router
from app.routes.teacher_routes import router as teacher_router
from app.routes.dept_routes import router as dept_router
from app.routes.api_routes import router as api_router
from app.routes.cert_routes import router as cert_router


async def _heartbeat_flusher_loop():
    """Periodically flushes buffered student/faculty activity heartbeats to DB in batches."""
    while True:
        try:
            await asyncio.sleep(5)
            await anyio.to_thread.run_sync(flush_pending_heartbeats)
        except asyncio.CancelledError:
            await anyio.to_thread.run_sync(flush_pending_heartbeats)
            break
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Scale threadpool limiter for 2,000-3,000 concurrent request bursts
    try:
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = max(limiter.total_tokens, 200)
    except Exception:
        pass

    init_db()
    seed_data()
    flusher_task = asyncio.create_task(_heartbeat_flusher_loop())
    try:
        yield
    finally:
        flusher_task.cancel()
        try:
            await flusher_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Nexus LMS",
    description="High-Concurrency Departmental Learning Management System",
    lifespan=lifespan
)

# GZip compression reduces payload transfer by 70-85% for concurrent learners
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def add_static_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/images/") or request.url.path.startswith("/static/docs/"):
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
    return response


# Ensure static directories exist
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

# Mount static files
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Include Routers
app.include_router(auth_router)
app.include_router(student_router)
app.include_router(teacher_router)
app.include_router(dept_router)
app.include_router(api_router)
app.include_router(cert_router)


@app.get("/")
async def root(request: Request):
    user = get_current_user(request, include_courses=False)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    if user["must_change_password"]:
        return RedirectResponse(url="/setup-account", status_code=303)

    if user["role"] == "teacher":
        return RedirectResponse(url="/teacher", status_code=303)
    elif user["role"] in ADMIN_ROLES or user["role"] == "dashboard_viewer":
        return RedirectResponse(url="/department", status_code=303)
    else:
        return RedirectResponse(url="/student", status_code=303)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    workers = int(os.environ.get("WEB_CONCURRENCY", 1))
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        workers=workers,
        backlog=4096,
        limit_concurrency=4000,
        timeout_keep_alive=30
    )
