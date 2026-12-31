"""Offline regression clock. The existing worker owns execution and publishing."""

import logging
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError

from apps.api.app import access
from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import fingerprint, pair_metrics

Schedule = m.RegressionSchedule
Occurrence = m.RegressionOccurrence
Plan = m.EvaluationPlan
logger = logging.getLogger(__name__)


def now():
    return access.now().replace(microsecond=0)


def suspend(db, user_id, project_id=None):
    """Persist revocation even if a role is restored before the next worker poll."""
    query = db.query(Schedule).filter_by(owner_id=user_id, state="active")
    if project_id is not None:
        query = query.filter_by(project_id=project_id)
    query.update(
        {"state": "paused", "reason": "permission_revoked", "revision": Schedule.revision + 1},
        synchronize_session=False,
    )


def binding(job):
    return fingerprint(
        [job.project_id, job.id, job.run_id, job.seal, job.evidence_sha, job.result_sha]
    )


def offline(job):
    # No online spec, inherited budget, model credential or alternate submission path.
    spec = jobs.Submission.model_validate(job.snapshot["spec"])
    ctx = job.snapshot["context"]
    ar.require(
        spec.project_id == job.project_id
        and spec.mode == ctx["mode"]
        and ctx["limits"] == jobs.ZERO
        and ctx["model"] is None,
        "not_offline",
    )
    return spec


def baseline(db, schedule):
    job = db.get(Plan, schedule.source_id)
    ar.require(
        job and job.project_id == schedule.project_id and binding(job) == schedule.baseline_sha,
        "baseline_changed",
    )
    spec = offline(job)
    source = store.read(db, job)
    ar.require(source.report.source == spec.mode, "source_mismatch")
    return job, source


def check_occurrence(db, job):
    item = db.query(Occurrence).filter_by(plan_id=job.id).one_or_none()
    if not item:
        return
    schedule = db.get(Schedule, item.schedule_id)
    original = db.get(Plan, schedule.source_id)
    owner = db.get(m.EvaluationRequester, job.id)
    offline(job)
    ar.require(
        owner
        and owner.user_id == schedule.owner_id
        and job.project_id == schedule.project_id
        and original
        and binding(original) == schedule.baseline_sha
        and job.seal == original.seal
        and job.evidence_sha == original.evidence_sha,
        "regression_mismatch",
    )


def _enqueue(db, schedule, due, time):
    source, _ = baseline(db, schedule)
    spec = offline(source)
    with TemporaryDirectory() as tmp:
        bundle, plan = store.unpack(source, Path(tmp))
        job = store.build_plan(db, spec, bundle, plan, source.snapshot["context"].get("risk_rules", ()))
        ar.require(job.seal == source.seal, "plan_changed")
        confirmation = jobs.Confirmation(
            plan_id=job.id, seal=job.seal, evidence_jsonl=source.evidence
        )
        rid = store.enqueue(db, job, bundle, plan, confirmation, schedule.owner_id)
    db.add(Occurrence(schedule_id=schedule.id, scheduled_at=due, queued_at=time, plan_id=job.id))
    return rid


def dispatch_due(factory, time=None):
    """One slot per worker poll. CAS, occurrence, run, evidence and clock share a commit."""
    time = time or now()
    with factory() as db:
        row = (
            db.query(Schedule.id, Schedule.next_at, Schedule.revision)
            .filter(Schedule.state == "active", Schedule.next_at <= time)
            .order_by(Schedule.next_at, Schedule.id)
            .first()
        )
        if not row:
            return None
        db.rollback()  # release the read snapshot before competing for the clock
        changed = (
            db.query(Schedule)
            .filter_by(id=row.id, revision=row.revision, next_at=row.next_at, state="active")
            .update({"revision": Schedule.revision + 1}, synchronize_session=False)
        )
        if not changed:
            return None
        schedule = db.get(Schedule, row.id)
        if not access.can_submit(db, schedule.owner_id, schedule.project_id):
            schedule.state, schedule.reason = "paused", "permission_revoked"
            db.commit()
            return None
        period = timedelta(minutes=schedule.interval_minutes)
        missed = (time - row.next_at) // period
        due = row.next_at + period * missed
        schedule.next_at = due + period
        schedule.skipped += missed
        # A single worker may spend several periods in a sandbox and never
        # observe a concurrent tick. Suppress those slots even after it returns.
        last = (
            db.query(Occurrence)
            .filter_by(schedule_id=row.id)
            .order_by(Occurrence.scheduled_at.desc())
            .first()
        )
        if last and (
            last.finished_at is None or last.finished_at >= due or last.scheduled_at >= due
        ):
            schedule.skipped += 1
            db.commit()
            return None
        try:
            with db.begin_nested():
                rid = _enqueue(db, schedule, due, time)
                db.flush()
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            OSError,
            OverflowError,
        ) as exc:
            # Roll back all partial child rows, retain a sanitized explanation on the schedule.
            logger.warning(
                "Regression schedule %s failed verification (%s)", row.id, type(exc).__name__
            )
            schedule.state, schedule.reason = "paused", "baseline_invalid"
            db.commit()
            return None
        db.commit()
        return rid


def mark_finished(db, job):
    db.query(Occurrence).filter_by(plan_id=job.id).update(
        {"finished_at": now()}, synchronize_session=False
    )


def tick(factory):
    try:
        dispatch_due(factory)
    except SQLAlchemyError as exc:
        # A lock conflict must not strand ordinary jobs or consume a time slot.
        logger.warning("Regression clock unavailable (%s)", type(exc).__name__)


# Compare evidence visible to a reviewer. Request IDs, elapsed time and raw trace
# hashes are run-specific, even for an identical replay.
COMPARABLE_FIELDS = (
    "passed",
    "fields",
    "extra",
    "answer",
    "route",
    "execution",
    "events",
    "delivery",
    "file_sha256",
    "final_reply",
    "offline_file_check",
)


def compare(before, after):
    """Compare the same arm and exact slot across two independently published runs."""
    ar.require(
        before.report.seal == after.report.seal
        and before.report.source == after.report.source
        and before.report.variants == after.report.variants,
        "contract_changed",
    )
    left = {t.key: t for t in before.trials.values()}
    right = {t.key: t for t in after.trials.values()}
    ar.require(
        left
        and left.keys() == right.keys()
        and len(left) == len(before.trials) == len(after.trials),
        "slot_mismatch",
    )
    pairs = []
    changes = []
    for key, a in left.items():
        b = right[key]
        ar.require(
            (a.input_sha, a.grader_sha, a.family, a.positive)
            == (b.input_sha, b.grader_sha, b.family, b.positive)
            and a.fields.keys() == b.fields.keys(),
            "contract_changed",
        )
        first, last = a.grade(), b.grade()
        pairs.append((first, last))
        gained, lost = first.changes_to(last)
        differences = [k for k in COMPARABLE_FIELDS if getattr(a, k) != getattr(b, k)]
        if differences:
            changes.append(
                {
                    "key": asdict(key),
                    "differences": differences,
                    "gained": gained,
                    "lost": lost,
                    "before": a.passed,
                    "after": b.passed,
                    "before_id": a.trial_id,
                    "after_id": b.trial_id,
                }
            )
    return {"metrics": pair_metrics(pairs), "changes": changes}
