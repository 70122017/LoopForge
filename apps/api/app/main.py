"""LoopForge API — FastAPI application entry point."""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from apps.api.app.api.router import api_router
from apps.api.app.core.config import settings
from apps.api.app.core.database import Base, engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown hooks."""
    # Create tables on startup (MVP convenience; replace with Alembic migrations later)
    try:
        Base.metadata.create_all(bind=engine)
        print("[STARTUP] Database tables created successfully")
    except SQLAlchemyError as e:
        print(f"[STARTUP] Warning: Could not create tables: {type(e).__name__}")
    yield


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API routes
app.include_router(api_router)

# Serve static files (CSS)
_static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "static")
if os.path.exists(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


@app.get("/health")
async def health_check():
    return {"status": "ok", "app": settings.app_name, "version": settings.app_version}


@app.get("/", response_class=HTMLResponse)
def root():
    """Serve the LoopForge UI prototype."""
    html_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "loop-gepa-platform.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>LoopForge API</h1><p>Frontend not found. API is running at <a href='/docs'>/docs</a></p>"
