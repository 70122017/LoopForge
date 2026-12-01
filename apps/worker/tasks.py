"""Celery tasks for running reflective optimization asynchronously."""

import asyncio
import logging

from apps.api.app.core.database import SessionLocal
from apps.api.app.models import Checkpoint, Run, RunPhase
from apps.worker.celery_app import celery_app
from packages.loop_core.runner import LoopRunner
from packages.loop_core.controller import RunController

logger = logging.getLogger(__name__)


@celery_app.task(bind=True, max_retries=2)
def run_optimization(self, run_id: int, resume_from_checkpoint: bool = False):
    """Execute a full optimization run asynchronously.

    If the run is paused, the task saves state and exits. A resumed task
    restores the latest compatible checkpoint.
    """
    logger.info("Starting optimization run %d (resume=%s)", run_id, resume_from_checkpoint)

    controller = RunController(SessionLocal, run_id)

    async def _run():
        runner = LoopRunner(SessionLocal)
        try:
            return await runner.execute(
                run_id,
                controller=controller,
                resume_from_checkpoint=resume_from_checkpoint,
            )
        except Exception as e:
            logger.error("Run %d failed: %s", run_id, e)
            raise

    try:
        result = asyncio.run(_run())

        # Check if paused (task completed due to pause)
        if controller.should_pause():
            logger.info("Run %d paused by user", run_id)
            return {"run_id": run_id, "status": "paused"}

        logger.info("Run %d completed: %s", run_id, result)
        return result
    except Exception as exc:
        logger.error("Run %d failed: %s", run_id, exc)
        raise self.retry(exc=exc, countdown=60)


@celery_app.task(bind=True)
def pause_run(self, run_id: int):
    """Persist a cooperative pause request for the running worker."""
    db = SessionLocal()
    try:
        run = db.query(Run).filter(Run.id == run_id).first()
        if not run:
            return {"run_id": run_id, "status": "error", "message": "Run not found"}
        if run.phase in {RunPhase.CREATED, RunPhase.COMPLETED, RunPhase.FAILED}:
            return {
                "run_id": run_id,
                "status": "error",
                "message": f"Run cannot pause from phase {run.phase.value}",
            }
        run.stop_reason = "pause_requested"
        db.commit()
        return {"run_id": run_id, "status": "pause_requested"}
    finally:
        db.close()


@celery_app.task(bind=True)
def resume_run(self, run_id: int):
    """Dispatch restoration from the latest compatible checkpoint."""
    db = SessionLocal()
    try:
        run = db.query(Run).filter(Run.id == run_id).first()
        if not run or run.phase != RunPhase.PAUSED:
            return {"run_id": run_id, "status": "error", "message": "Run is not paused"}
        checkpoint = (
            db.query(Checkpoint)
            .filter(Checkpoint.run_id == run_id)
            .order_by(Checkpoint.id.desc())
            .first()
        )
        if not checkpoint or (checkpoint.state or {}).get("resume_schema_version") != 1:
            return {
                "run_id": run_id,
                "status": "error",
                "message": "Run has no compatible resumable checkpoint",
            }
        run.phase = RunPhase.VALIDATING
        run.stop_reason = None
        run.completed_at = None
        db.commit()
    finally:
        db.close()

    task = run_optimization.delay(run_id, resume_from_checkpoint=True)
    return {"run_id": run_id, "status": "resumed", "task_id": task.id}
