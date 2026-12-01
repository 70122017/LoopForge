"""Celery application and task definitions for LoopForge."""

from celery import Celery

from apps.api.app.core.config import settings

celery_app = Celery(
    "loopforge",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
)

# Import task modules so Celery discovers them
import apps.worker.tasks  # noqa: F401, E402
