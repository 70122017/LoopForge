"""Durable evaluation queue. Start separately via python -m apps.worker.evaluations."""

import argparse
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import and_, or_

from apps.api.app import access, personal_models, regressions
from apps.api.app import evaluation_store as store
from apps.api.app import evaluation_text as text
from apps.api.app import evaluation_versions as versions
from apps.api.app import evaluation_workbooks as workbooks
from apps.api.app import models as m
from apps.api.app.core.database import SessionLocal
from packages.evaluation import archives as ar

Plan = m.EvaluationPlan


def claim(db):
    now = datetime.now()
    available = or_(Plan.state == "queued", and_(Plan.state == "running", Plan.lease_until < now))
    found = db.query(Plan.id).filter(available).order_by(Plan.created_at).first()
    if not found:
        return None
    token = str(uuid4())
    won = (
        db.query(Plan)
        .filter(available, Plan.id == found.id)
        .update(
            {"state": "running", "lease_token": token, "lease_until": now + timedelta(minutes=35)},
            synchronize_session=False,
        )
    )
    if not won:
        db.rollback()
        return None
    job = db.get(Plan, found.id)
    run = db.get(m.Run, job.run_id)
    run.phase = m.RunPhase.EVALUATING
    run.task.status = m.TaskStatus.RUNNING
    run.started_at = now
    store.log(db, job, "validating")
    db.commit()
    return token


def owned(db, token):
    # Conditional write fences a stale worker before any progress or publication.
    count = (
        db.query(Plan)
        .filter_by(lease_token=token, state="running")
        .update({"lease_until": datetime.now() + timedelta(minutes=35)}, synchronize_session=False)
    )
    if count != 1:
        db.rollback()
        return None
    return db.query(Plan).filter_by(lease_token=token).one()


_sweep = 0.0


def work_once(factory=SessionLocal):
    global _sweep
    if time.monotonic() >= _sweep:
        with factory() as db:
            personal_models.purge(db)
            db.commit()
        _sweep = time.monotonic() + 60
    regressions.tick(factory)
    with factory() as db:
        token = claim(db)
        if not token:
            return None
        job = db.query(Plan).filter_by(lease_token=token).one()
        run_id = job.run_id
        db.expunge(job)

    def notify(stage):
        with factory() as db:
            current = owned(db, token)
            ar.require(current, "lease_lost")
            store.log(db, current, stage)
            db.commit()

    try:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = root / "pack"
            pack.mkdir()
            bundle, plan = store.unpack(job, pack)
            context = job.snapshot["context"]
            ar.require(ar.digest(job.evidence.encode()) == job.evidence_sha, "evidence_changed")
            store.validate_payload(job, bundle, plan, job.evidence)
            expected = dict(plan.expected())
            with factory() as db:
                ar.require(access.requester_allowed(db, job), "permission_revoked")
                regressions.check_occurrence(db, job)
                grid = store.slots(db, job)
                ar.require({k: t.contract for k, t in grid.items()} == expected, "slot_mismatch")
            products = {}
            if context["mode"] == "workbook":
                report, trials, products = workbooks.execute(job, root, bundle, plan, notify)
            elif context["mode"] == "automatic":
                report, trials = text.execute(job, bundle, plan, notify, factory)
            elif context["mode"] == "deepseek":
                report, trials = versions.online.execute(job, root, bundle, plan, notify, factory)
            else:
                report, trials = versions.execute(job, root, bundle, plan, notify)
        with factory() as db:
            current = owned(db, token)
            ar.require(
                current
                and current.snapshot == job.snapshot
                and current.seal == job.seal
                and current.evidence == job.evidence
                and current.evidence_sha == job.evidence_sha,
                "plan_changed",
            )
            ar.require(access.requester_allowed(db, current), "permission_revoked")
            regressions.check_occurrence(db, current)
            regressions.mark_finished(db, current)
            db.add_all(
                m.WorkbookDelivery(plan_id=current.id, trial_id=tid, content=content)
                for tid, content in products.items()
            )
            store.publish(db, current, db.get(m.Run, run_id), report, trials, expected)
        return "completed"
    except Exception as exc:  # noqa: BLE001 - isolate job failures, never publish raw exception data
        reason = type(exc).__name__
        if isinstance(exc, ar.InvalidArchive):
            reason = str(exc)
        elif isinstance(exc, subprocess.CalledProcessError):
            reason = "sandbox_failed"
        elif isinstance(exc, subprocess.TimeoutExpired):
            reason = "sandbox_timeout"
        elif isinstance(exc, RuntimeError) and str(exc) == "sandbox_unavailable":
            reason = "sandbox_unavailable"
        with factory() as db:
            current = owned(db, token)
            if current:
                regressions.mark_finished(db, current)
                store.finish(db, current, db.get(m.Run, run_id), "failed", reason=reason)
        return "failed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    while True:
        status = work_once()
        if args.once:
            print(status or "idle")
            raise SystemExit(int(status == "failed"))
        if not status:
            time.sleep(1)
