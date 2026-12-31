"""Project-scoped offline regression management for the existing evaluation workspace."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field
from sqlalchemy.exc import IntegrityError

from apps.api.app import access
from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from apps.api.app import regressions as clock
from apps.api.app.api.dependencies import DbSession
from packages.evaluation import archives as ar
from packages.evaluation.skill_bundle import Strict

router = APIRouter(prefix="/api/evaluations/regressions", tags=["offline regression"])
Schedule = m.RegressionSchedule
Occurrence = m.RegressionOccurrence
Plan = m.EvaluationPlan
INVALID = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError)


class Timing(Strict):
    interval_minutes: int = Field(ge=1, le=525600)
    first_at: str | None = Field(default=None, max_length=40)
    immediate: bool = False


class Create(Timing):
    baseline_sha: str = Field(pattern=r"^[a-f0-9]{64}$")


class Change(Strict):
    action: Literal["pause", "resume", "stop", "reschedule"]
    revision: int = Field(gt=0)
    timing: Timing | None = None


def start(data):
    now = clock.now()
    if data.first_at is None:
        return now if data.immediate else now + timedelta(minutes=data.interval_minutes)
    try:
        first = datetime.fromisoformat(data.first_at)
        if not first.tzinfo or data.immediate:
            raise ValueError
        value = first.astimezone(UTC).replace(tzinfo=None, microsecond=0)
        if value <= now or value.year > 9998:
            raise ValueError
        return value
    except (ValueError, OverflowError):
        raise HTTPException(422, "请选择未来的首次时间并注明时区，或选择立即首跑") from None


def stamp(t):
    return t.isoformat(timespec="seconds") + "Z"


def get_schedule(db, sid):
    row = db.get(Schedule, sid) if 0 < sid < 2**63 else None
    db.info["actor"].check(row.project_id if row else None)
    return row


def manages(actor, row):
    return (
        actor.admin
        or actor.roles.get(row.project_id) == "manager"
        or (actor.id == row.owner_id and actor.roles.get(row.project_id) in access.WRITE)
    )


def representation(db, row):
    original = db.get(Plan, row.source_id)
    if not original or original.project_id != row.project_id:
        raise HTTPException(409, "基线项目不匹配")
    latest = (
        db.query(Plan.run_id, Plan.state, Occurrence.scheduled_at)
        .join(Occurrence)
        .filter(Occurrence.schedule_id == row.id, Plan.project_id == row.project_id)
        .order_by(Occurrence.scheduled_at.desc())
        .first()
    )
    return {
        "id": row.id,
        "source_run": original.run_id,
        "project_id": row.project_id,
        "name": original.snapshot["context"]["name"],
        "mode": original.snapshot["context"]["mode"],
        "framework": original.snapshot["context"]["framework"],
        "owner": db.get(m.SiteUser, row.owner_id).username,
        "state": row.state,
        "reason": row.reason,
        "interval_minutes": row.interval_minutes,
        "revision": row.revision,
        "skipped": row.skipped,
        "next_at": stamp(row.next_at) if row.state == "active" else None,
        "can_manage": manages(db.info["actor"], row),
        "latest": {
            "run_id": latest.run_id,
            "state": latest.state,
            "scheduled_at": stamp(latest.scheduled_at),
        }
        if latest
        else None,
    }


def audit(db, row, action):
    db.add(
        m.AccessChange(
            actor_id=db.info["actor"].id,
            target_id=row.owner_id,
            project_id=row.project_id,
            change=f"定时回归 #{row.id} · {action}",
        )
    )


def eligible(db, run_id):
    job = store.by_run(db, run_id)
    if not job or job.state != "completed":
        raise HTTPException(409, "只能选择完整发布的离线任务包报告")
    if db.query(Occurrence).filter_by(plan_id=job.id).first():
        raise HTTPException(409, "请从原始基线管理回归，不能从回归结果递归建计划")
    try:
        spec = clock.offline(job)
        ar.require(store.read(db, job).report.source == spec.mode, "source_mismatch")
    except INVALID:
        raise HTTPException(
            409, "只支持完整且校验通过的导入答卷或脚本模拟，不支持在线任务"
        ) from None
    return job


@router.get("/source/{run_id}")
def source(run_id: int, db: DbSession):
    job = eligible(db, run_id)
    ctx = job.snapshot["context"]
    existing = db.query(Schedule.id).filter_by(reserved_source=job.id).scalar()
    return {
        "project_id": job.project_id,
        "run_id": run_id,
        "baseline_sha": clock.binding(job),
        "name": ctx["name"],
        "mode": ctx["mode"],
        "framework": ctx["framework"],
        "planned": ctx["planned"],
        "schedule_id": existing,
    }


@router.post("/source/{run_id}", status_code=201)
def create(run_id: int, data: Create, db: DbSession):
    job = eligible(db, run_id)
    actor = db.info["actor"]
    actor.check(job.project_id, access.WRITE)
    if clock.binding(job) != data.baseline_sha:
        raise HTTPException(409, "基线已变化，请重新核对")
    row = Schedule(
        source_id=job.id,
        reserved_source=job.id,
        project_id=job.project_id,
        owner_id=actor.id,
        baseline_sha=data.baseline_sha,
        interval_minutes=data.interval_minutes,
        next_at=start(data),
    )
    db.add(row)
    try:
        db.flush()
        audit(db, row, "创建")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "该基线已有计划或已变化，请刷新") from None
    return representation(db, row)


@router.get("")
def schedules(db: DbSession, project_id: int | None = None):
    q = access.visible(db, db.query(Schedule), Schedule.project_id)
    if project_id is not None:
        db.info["actor"].check(project_id)
        q = q.filter_by(project_id=project_id)
    return [representation(db, row) for row in q.order_by(Schedule.id.desc())]


@router.post("/{sid}")
def change(sid: int, data: Change, db: DbSession):
    row = get_schedule(db, sid)
    if not manages(db.info["actor"], row):
        raise HTTPException(403, "仅创建者或项目管理员可管理此计划")
    if data.revision != row.revision or row.state == "stopped":
        raise HTTPException(409, "计划已变更或结束，请刷新")
    if (data.action == "reschedule") != (data.timing is not None):
        raise HTTPException(422, "仅调整周期时需要提交新时间")
    values = {"revision": row.revision + 1, "reason": None}
    if data.action == "stop":
        values.update(state="stopped", reserved_source=None)
    elif data.action == "pause" and row.state == "active":
        values.update(state="paused", reason="manual")
    elif data.action == "resume" and row.state == "paused":
        if not access.can_submit(db, row.owner_id, row.project_id):
            raise HTTPException(403, "计划创建者已无提交权限")
        try:
            clock.baseline(db, row)
        except INVALID:
            raise HTTPException(409, "基线校验失败，不能恢复") from None
        next_at = row.next_at
        now = clock.now()
        if next_at <= now:
            period = timedelta(minutes=row.interval_minutes)
            next_at += ((now - next_at) // period + 1) * period
        values.update(state="active", next_at=next_at)
    elif data.action == "reschedule" and row.state == "active":
        values.update(interval_minutes=data.timing.interval_minutes, next_at=start(data.timing))
    else:
        raise HTTPException(409, "当前状态不支持此操作")
    changed = (
        db.query(Schedule)
        .filter_by(id=sid, revision=data.revision)
        .update(values, synchronize_session=False)
    )
    if not changed:
        raise HTTPException(409, "计划已变化，请刷新")
    audit(
        db,
        row,
        {"pause": "暂停", "resume": "恢复", "reschedule": "调整周期", "stop": "结束"}[data.action],
    )
    db.commit()
    db.refresh(row)
    return representation(db, row)


@router.get("/{sid}/history")
def history(sid: int, db: DbSession, offset: int = Query(0, ge=0, le=2147483647)):
    row = get_schedule(db, sid)
    # One fully verified comparison per response; old occurrences remain addressable.
    q = (
        db.query(Occurrence, Plan)
        .join(Plan)
        .filter(Occurrence.schedule_id == sid, Plan.project_id == row.project_id)
    )
    count = q.count()
    current = q.order_by(Occurrence.scheduled_at.desc()).offset(offset).first()
    result = {"count": count, "schedule": representation(db, row), "entry": None}
    if not current:
        return result
    item, job = current
    run = db.get(m.Run, job.run_id)
    if not run or run.task.project_id != row.project_id:
        raise HTTPException(409, "回归项目不匹配")
    entry = {
        "state": job.state,
        "scheduled_at": stamp(item.scheduled_at),
        "queued_at": stamp(item.queued_at),
        "finished_at": stamp(item.finished_at) if item.finished_at else None,
        "run_id": job.run_id,
        "reason": run.stop_reason,
        "comparison": None,
    }
    result["entry"] = entry
    if job.state == "completed":
        try:
            _, before = clock.baseline(db, row)
            clock.check_occurrence(db, job)
            entry["comparison"] = clock.compare(before, store.read(db, job))
        except INVALID:
            entry.update(reason="evidence_invalid", state="invalid")
    return result
