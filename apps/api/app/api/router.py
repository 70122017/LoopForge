"""Aggregate all API routers."""

from fastapi import APIRouter

from apps.api.app.api.routes import (
    datasets,
    evaluation_archives,
    evaluation_auto,
    evaluation_excel,
    evaluation_iteration,
    evaluation_jobs,
    evaluation_reviews,
    evaluation_schedules,
    evaluations,
    optimization,
    projects,
    runs,
    sse,
    tasks,
)

api_router = APIRouter()
api_router.include_router(evaluations.router)
api_router.include_router(evaluation_archives.router)
api_router.include_router(evaluation_jobs.router)
api_router.include_router(evaluation_auto.router)
api_router.include_router(evaluation_iteration.router)
api_router.include_router(projects.router)
api_router.include_router(tasks.router)
api_router.include_router(runs.router)
api_router.include_router(sse.router)
api_router.include_router(datasets.router)
api_router.include_router(optimization.router)
api_router.include_router(evaluation_excel.router)
api_router.include_router(evaluation_reviews.router)
api_router.include_router(evaluation_schedules.router)
