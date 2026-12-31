"""LoopForge API — FastAPI application entry point."""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from apps.api.app import access, accounts
from apps.api.app.api.router import api_router
from apps.api.app.core.config import settings
from apps.api.app.core.database import Base, engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown hooks."""
    # Create tables on startup (MVP convenience; replace with Alembic migrations later)
    try:
        if not app.dependency_overrides:
            Base.metadata.create_all(bind=engine)
        print("[STARTUP] Database tables created successfully")
    except SQLAlchemyError as e:
        print(f"[STARTUP] Warning: Could not create tables: {type(e).__name__}")
    stop = Event()

    def consume():
        from apps.worker.evaluations import work_once

        while not stop.is_set():
            try:
                if work_once():
                    continue
            except SQLAlchemyError:
                logging.getLogger(__name__).warning("Evaluation queue unavailable")
            stop.wait(1)

    worker = None
    if (
        os.getenv("LOOPFORGE_EVAL_AUTOSTART", "1" if _serve_web else "0") == "1"
        and not app.dependency_overrides
    ):
        worker = Thread(target=consume, daemon=True, name="evaluation-worker")
        worker.start()
    app.state.automatic = worker is not None
    try:
        yield
    finally:
        stop.set()
        if worker:
            worker.join(timeout=3)


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)


@app.middleware("http")
async def same_origin(request: Request, call_next):
    if access.local_mode():
        if (
            not request.client
            or request.client.host not in {"127.0.0.1", "::1"}
            or request.url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-forwarded-host"))
        ):
            return JSONResponse({"detail": "仅允许本机直连工作区"}, status_code=403)
        if request.url.path.startswith("/api/auth/") and request.url.path != "/api/auth/me":
            return JSONResponse({"detail": "本机工作区不提供账号管理"}, status_code=403)
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and (
        (origin and origin != str(request.base_url).rstrip("/"))
        or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
    ):
        return JSONResponse({"detail": "请从本站提交请求"}, status_code=403)
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Validation diagnostics must not echo passwords, model credentials or submitted evidence.
    if request.url.path.startswith("/api/auth/"):
        return JSONResponse({"detail": "请检查账号格式、密码和必填字段"}, status_code=422)
    return JSONResponse(
        {"detail": [{"loc": e["loc"], "type": e["type"]} for e in exc.errors()]}, status_code=422
    )


app.include_router(accounts.router)

# Include API routes
app.include_router(api_router, dependencies=[Depends(access.authorize)])

# Optional same-origin deployment of the existing apps/web build.
_web = Path(__file__).resolve().parents[2] / "web" / "dist"
_serve_web = os.getenv("LOOPFORGE_SERVE_WEB") == "1" and (_web / "index.html").is_file()
if (_web / "index.html").is_file():
    app.mount("/assets", StaticFiles(directory=_web / "assets"), name="web-assets")


@app.get("/health")
async def health_check():
    return {"status": "ok", "app": settings.app_name, "version": settings.app_version}


@app.get("/", response_class=HTMLResponse)
def root():
    """Always use the login-aware site when built, including API-only development."""
    if (_web / "index.html").is_file():
        return FileResponse(_web / "index.html", headers={"Cache-Control": "no-cache"})
    return "<h1>LoopForge API</h1><p>请在仓库根目录执行 npm --prefix apps/web run build 后重启，或访问本地前端开发服务器登录。</p>"
