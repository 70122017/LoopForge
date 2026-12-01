"""Run controller for pause and checkpoint lifecycle management.

Handles:
- Durable pause signal detection through ``Run.stop_reason``
- Checkpoint save at each phase boundary
- Graceful shutdown on pause
- Checkpoint loading for stateful resume
"""

import logging
from typing import Optional

from sqlalchemy.orm import Session

from apps.api.app.models import Checkpoint, Run, RunPhase

logger = logging.getLogger(__name__)


class RunController:
    """Controls the lifecycle of a single optimization run.

    Provides pause detection and checkpoint management.
    """

    def __init__(self, db_session_factory, run_id: int):
        self.db_session_factory = db_session_factory
        self.run_id = run_id
        self._paused = False

    def is_paused(self) -> bool:
        """Check for a durable pause request or an already paused run.

        ``Run.phase`` is written frequently by the worker, so it cannot safely
        double as the request signal. ``stop_reason=pause_requested`` remains
        intact until the worker acknowledges it at a safe boundary.
        """
        db: Session = self.db_session_factory()
        try:
            run = db.query(Run).filter(Run.id == self.run_id).first()
            if run and (
                run.phase == RunPhase.PAUSED
                or run.stop_reason == "pause_requested"
            ):
                return True
            return False
        finally:
            db.close()

    def should_pause(self) -> bool:
        """Check if pause was requested. Caches the result."""
        if self._paused:
            return True
        if self.is_paused():
            self._paused = True
            return True
        return False

    def save_checkpoint(self, round_num: int, phase: str, state: dict) -> int:
        """Save a checkpoint for later resume.

        Returns the checkpoint ID.
        """
        import uuid
        db: Session = self.db_session_factory()
        try:
            checkpoint = Checkpoint(
                run_id=self.run_id,
                round_number=round_num,
                phase=RunPhase(phase),
                idempotency_key="ck-{}-{}".format(self.run_id, uuid.uuid4().hex[:8]),
                state=state,
            )
            db.add(checkpoint)
            db.commit()
            logger.info("Checkpoint saved: run=%d round=%d phase=%s id=%d",
                        self.run_id, round_num, phase, checkpoint.id)
            return checkpoint.id
        finally:
            db.close()

    def load_latest_checkpoint(self) -> Optional[dict]:
        """Load the most recent checkpoint for this run."""
        db: Session = self.db_session_factory()
        try:
            checkpoint = (
                db.query(Checkpoint)
                .filter(Checkpoint.run_id == self.run_id)
                .order_by(Checkpoint.id.desc())
                .first()
            )
            if checkpoint:
                logger.info("Loaded checkpoint: run=%d round=%d phase=%s",
                            self.run_id, checkpoint.round_number, checkpoint.phase.value)
                return {
                    "checkpoint_id": checkpoint.id,
                    "round_number": checkpoint.round_number,
                    "phase": checkpoint.phase.value,
                    "state": checkpoint.state,
                }
            return None
        finally:
            db.close()

    def mark_paused(self):
        """Mark the run as paused in the database."""
        db: Session = self.db_session_factory()
        try:
            run = db.query(Run).filter(Run.id == self.run_id).first()
            if run:
                run.phase = RunPhase.PAUSED
                run.stop_reason = "user_paused"
                db.commit()
                logger.info("Run %d marked as paused", self.run_id)
        finally:
            db.close()

    def mark_resumed(self):
        """Mark the run as resumed before dispatching checkpoint restoration."""
        db: Session = self.db_session_factory()
        try:
            run = db.query(Run).filter(Run.id == self.run_id).first()
            if run and run.phase == RunPhase.PAUSED:
                run.phase = RunPhase.VALIDATING
                run.stop_reason = None
                db.commit()
                self._paused = False
                logger.info("Run %d marked as resumed", self.run_id)
        finally:
            db.close()
