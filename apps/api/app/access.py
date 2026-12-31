"""Site identity and per-request project policy. No user identity comes from a project payload."""

import hashlib
import os
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from apps.api.app import models as m
from apps.api.app.api.dependencies import DbSession

COOKIE = "lf_session"
LOCAL_COOKIE = "lf_local_workspace"


def local_mode():
    return os.getenv("LOOPFORGE_LOCAL_WORKSPACE") == "1"


def session_key(request):
    if local_mode():
        return digest("local:" + request.cookies.get(LOCAL_COOKIE, ""))
    return digest(request.cookies.get(COOKIE, ""))


WRITE = {"manager", "editor"}
REVIEW = {"manager", "reviewer"}
READ = WRITE | REVIEW | {"viewer"}


def requires_token():
    return os.getenv("LOOPFORGE_EVAL_REVIEWERS", "").strip() not in ("", "{}")


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Actor:
    id: int
    name: str
    admin: bool
    can_create: bool
    roles: dict[int, str]
    session: str

    def check(self, project, roles=READ):
        if project is None or not self.admin and project not in self.roles:
            raise HTTPException(404, "找不到该项目或记录")
        if not self.admin and self.roles[project] not in roles:
            raise HTTPException(403, "当前项目角色没有此权限")


def identity(db, key):
    user = (
        db.query(m.SiteUser)
        .join(m.SiteSession)
        .filter(
            m.SiteSession.digest == key, m.SiteSession.expires > now(), m.SiteUser.enabled.is_(True)
        )
        .first()
    )
    if not user:
        raise HTTPException(401, "请先登录或重新登录")
    roles = {
        p: r
        for p, r in db.query(m.ProjectMember.project_id, m.ProjectMember.role).filter_by(
            user_id=user.id
        )
        if r in READ
    }
    return Actor(user.id, user.username, user.admin, user.can_create or user.admin, roles, key)


def principal(request: Request, db: DbSession):
    actor = identity(db, session_key(request))
    scope = request.headers.get("x-loopforge-session")
    if scope is not None and scope != digest(actor.session)[:24]:
        raise HTTPException(401, "当前登录账号已变化，请刷新")
    db.info["actor"] = actor
    request.state.actor = actor
    return actor


def visible(db, query, column):
    actor = db.info.get("actor")
    # Routers are also mounted independently in local CLI/test harnesses.
    return query if actor is None or actor.admin else query.filter(column.in_(list(actor.roles)))


def created(db, project):
    actor = db.info.get("actor")
    if actor and not actor.admin:
        if not actor.can_create:
            raise HTTPException(403, "未授权创建项目")
        db.add(m.ProjectMember(project_id=project.id, user_id=actor.id, role="manager"))
        db.add(
            m.AccessChange(
                actor_id=actor.id,
                target_id=actor.id,
                project_id=project.id,
                change="create:manager",
            )
        )


def check_project(db, pid, roles=WRITE):
    actor = db.info.get("actor")
    if actor:
        actor.check(pid, roles)


def requester_allowed(db, job):
    owner = db.get(m.EvaluationRequester, job.id)
    if not owner:
        # Pending jobs predating the identity migration have no accountable sender.
        return False
    return owner.project_id == job.project_id and can_submit(db, owner.user_id, job.project_id)


def can_submit(db, user_id, project_id):
    user = db.get(m.SiteUser, user_id)
    if not user or not user.enabled:
        return False
    if user.admin:
        return True
    member = db.get(m.ProjectMember, (project_id, user.id))
    return bool(member and member.role in WRITE)


def endpoint_key(endpoint):
    return endpoint.__module__.split(".")[-1] + "." + endpoint.__name__


# All entries require authentication, including shared, repository-supplied examples.
COMMON = {
    "evaluations.workspace",
    "evaluations.template",
    "evaluations.history",
    "evaluations.check",
    "evaluation_archives.archives",
    "evaluation_excel.template",
    "evaluation_excel.upload",
    "evaluation_jobs.capabilities",
    "evaluation_jobs.workbook_catalog",
    "evaluation_auto.providers",
    "evaluation_auto.add_personal",
    "evaluation_auto.remove_personal",
    "evaluation_auto.probe_personal",
    "optimization.optimizer_capabilities",
    "projects.list_projects",
    "tasks.list_tasks",
    "runs.list_runs",
    "evaluation_schedules.schedules",
    "evaluation_schedules.change",
    "evaluation_schedules.history",
}
ADMIN = {
    "optimization.run_optimization_now",
    "optimization.generate_cases",
    "optimization.reflection_demo",
    "optimization.search_value_demo",
    "projects.test_connection",
    "runs.start_run",
    "runs.resume_run",
}
RUN_READ = {
    "evaluation_iteration.diagnose",
    "evaluation_iteration.preview",
    "evaluation_iteration.start",
    "evaluation_schedules.source",
    "evaluation_schedules.create",
    "runs.get_run",
    "runs.list_candidates",
    "runs.get_run_logs",
    "runs.get_run_config",
    "runs.get_report",
    "evaluations.review_candidate",
    "evaluations.review_baseline",
    "sse.stream_progress",
    "evaluation_archives.report",
    "evaluation_archives.download_workbook",
    "evaluation_archives.comparisons",
    "evaluation_archives.trials",
    "evaluation_archives.trial",
    "evaluation_archives.export",
    "evaluation_archives.selection",
    "evaluation_jobs.progress",
    "evaluation_auto.models",
    "evaluation_jobs.events",
    "evaluation_reviews.evaluate_decision",
    "evaluation_reviews.iteration_decision",
    "evaluation_reviews.evaluate_trial",
    "evaluation_reviews.export_reviews",
}
SPECIAL = {
    "projects.create_project",
    "projects.get_project",
    "tasks.create_task",
    "tasks.get_task",
    "datasets.derive_cases",
    "runs.create_run",
    "runs.pause_run",
    "runs.delete_run",
    "evaluation_jobs.preview",
    "evaluation_jobs.preview_workbooks",
    "evaluation_auto.preview",
    "evaluation_auto.start",
    "evaluation_jobs.start",
}


def authorize(request: Request, db: DbSession):
    actor = principal(request, db)
    route = endpoint_key(request.scope["endpoint"])
    if route not in COMMON | ADMIN | RUN_READ | SPECIAL:
        raise HTTPException(403, "未配置访问权限")
    if route in COMMON:
        return
    if route in ADMIN and not actor.admin:
        raise HTTPException(403, "使用站点模型配置或外部连接需要站点管理员")
    if route in ADMIN and route.startswith("optimization."):
        return
    if route == "projects.create_project":
        if not actor.can_create:
            raise HTTPException(403, "未授权创建项目")
        return
    if route in {
        "evaluation_auto.preview",
        "evaluation_auto.start",
        "tasks.create_task",
        "evaluation_jobs.preview",
        "evaluation_jobs.preview_workbooks",
        "evaluation_jobs.start",
    }:
        # Exact validated body and sealed plan are checked in the route transaction.
        return
    params = request.path_params

    def number(field):
        try:
            value = int(params[field])
            if not 0 < value < 2**63:
                raise ValueError()
            return value
        except (TypeError, ValueError):
            raise HTTPException(404, "编号无效") from None

    if route in {"projects.get_project", "projects.test_connection"}:
        actor.check(number("project_id"))
        return
    if route in {"tasks.get_task", "runs.create_run", "datasets.derive_cases"}:
        query = db.query(m.OptimizationTask.project_id)
        if route == "datasets.derive_cases":
            query = query.join(m.Dataset).filter(m.Dataset.id == number("dataset_id"))
        else:
            query = query.filter(m.OptimizationTask.id == number("task_id"))
        actor.check(query.scalar(), READ if route == "tasks.get_task" else WRITE)
        return
    if route not in RUN_READ | {
        "runs.pause_run",
        "runs.delete_run",
        "runs.start_run",
        "runs.resume_run",
    }:
        raise HTTPException(403, "未配置访问权限")
    if route.startswith("evaluation_archives."):
        from packages.evaluation.archives import CATALOG

        if params["run_id"] in CATALOG:
            return
    rid = number("run_id")
    row = (
        db.query(m.Run, m.OptimizationTask.project_id)
        .join(m.OptimizationTask, m.Run.task_id == m.OptimizationTask.id)
        .filter(m.Run.id == rid)
        .first()
    )
    if not row:
        raise HTTPException(404, "找不到该项目或记录")
    run, pid = row
    actor.check(pid, READ if route in RUN_READ else {"manager"})
    if run.start_artifact_version_id is not None:
        check_version(db, run.task_id, run.start_artifact_version_id)
    plan = (run.run_config or {}).get("evaluation_plan")
    if plan or route.startswith("evaluation_"):
        job = db.query(m.EvaluationPlan).filter_by(run_id=rid).first()
        if (plan and not job) or (job and (job.project_id != pid or plan != job.id)):
            raise HTTPException(409, "运行与项目不匹配")
    request.state.project_id = pid


def check_version(db, task_id, version):
    valid = (
        db.query(m.ArtifactVersion.id)
        .join(m.Artifact, m.ArtifactVersion.artifact_id == m.Artifact.id)
        .filter(m.ArtifactVersion.id == version, m.Artifact.task_id == task_id)
        .first()
    )
    if not valid:
        raise HTTPException(404, "任务没有该版本")


def stream_allowed(engine, request):
    actor = getattr(request.state, "actor", None)
    if actor is None:
        return False
    try:
        with Session(engine) as db:
            current = identity(db, actor.session)
            current.check(request.state.project_id)
            return (
                db.query(m.Run.id)
                .join(m.OptimizationTask)
                .filter(
                    m.Run.id == int(request.path_params["run_id"]),
                    m.OptimizationTask.project_id == request.state.project_id,
                )
                .first()
                is not None
            )
    except HTTPException:
        return False
