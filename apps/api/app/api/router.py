"""Aggregate all API routers."""

from fastapi import APIRouter

from apps.api.app.api.routes import datasets, projects, runs, sse, tasks, optimization

api_router = APIRouter()
api_router.include_router(projects.router)
api_router.include_router(tasks.router)
api_router.include_router(runs.router)
api_router.include_router(sse.router)
api_router.include_router(datasets.router)
api_router.include_router(optimization.router)
