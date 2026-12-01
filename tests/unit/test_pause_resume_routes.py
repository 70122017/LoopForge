"""API coverage for durable pause requests and checkpoint resume dispatch."""

from __future__ import annotations

import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes.runs import pause_run, resume_run
from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Checkpoint,
    OptimizationTask,
    Project,
    Run,
    RunPhase,
    TaskStatus,
)


def _session_with_run():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    db = session_factory()
    project = Project(name="pause-api", adapter_type="mock", adapter_config={})
    db.add(project)
    db.flush()
    task = OptimizationTask(
        project_id=project.id,
        name="pause-api",
        artifact_type=ArtifactType.PROMPT,
        status=TaskStatus.READY,
    )
    db.add(task)
    db.flush()
    artifact = Artifact(
        task_id=task.id,
        artifact_type=ArtifactType.PROMPT,
        content_hash="pause-v1",
    )
    db.add(artifact)
    db.flush()
    version = ArtifactVersion(
        artifact_id=artifact.id,
        version_label="v1",
        content="prompt content",
    )
    db.add(version)
    db.flush()
    run = Run(
        task_id=task.id,
        run_label="pause-api",
        start_artifact_version_id=version.id,
        phase=RunPhase.REFLECTING,
        max_rounds=2,
        run_config={},
    )
    db.add(run)
    db.commit()
    return engine, db, run.id


def test_pause_request_uses_stop_reason_instead_of_overwriting_phase():
    engine, db, run_id = _session_with_run()
    try:
        response = asyncio.run(pause_run(run_id, db))
        db.expire_all()
        run = db.query(Run).filter(Run.id == run_id).one()
        assert response == {"status": "pause_requested", "run_id": run_id}
        assert run.phase == RunPhase.REFLECTING
        assert run.stop_reason == "pause_requested"
    finally:
        db.close()
        engine.dispose()


def test_resume_dispatches_latest_compatible_checkpoint(monkeypatch):
    engine, db, run_id = _session_with_run()
    dispatched = []
    try:
        run = db.query(Run).filter(Run.id == run_id).one()
        run.phase = RunPhase.PAUSED
        run.stop_reason = "user_paused"
        checkpoint = Checkpoint(
            run_id=run_id,
            round_number=2,
            phase=RunPhase.FAILURE_ANALYSIS,
            idempotency_key="resume-api-checkpoint",
            state={"resume_schema_version": 1, "completed_round": 1},
        )
        db.add(checkpoint)
        db.commit()

        from apps.api.app.api.routes import optimization

        monkeypatch.setattr(
            optimization,
            "_run_in_background",
            lambda target_run_id, **kwargs: dispatched.append((target_run_id, kwargs)),
        )
        response = asyncio.run(resume_run(run_id, db))
        db.expire_all()
        run = db.query(Run).filter(Run.id == run_id).one()
        assert response["status"] == "resumed"
        assert response["completed_round"] == 1
        assert run.phase == RunPhase.VALIDATING
        assert run.stop_reason is None
        assert dispatched == [(run_id, {"resume_from_checkpoint": True})]
    finally:
        db.close()
        engine.dispose()
