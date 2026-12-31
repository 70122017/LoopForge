"""Create sealed, offline evaluations and replay durable progress from the run log."""

import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import yaml
from fastapi import APIRouter, Header, HTTPException, Query, Request
from jsonschema.exceptions import SchemaError
from pydantic import Field, ValidationError
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from apps.api.app import access, evaluation_text
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_store as store
from apps.api.app import evaluation_versions as versions
from apps.api.app import evaluation_workbooks as workbooks
from apps.api.app import models as m
from apps.api.app.api.dependencies import DbSession
from apps.api.app.business_review import Risk
from packages.evaluation import jobs
from packages.evaluation.archives import InvalidArchive
from packages.evaluation.skill_bundle import parse

router = APIRouter(tags=["evaluation jobs"])
BASE = "/api/runs/{run_id}/evaluation"


async def body(request, model):
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "只接收 JSON")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2 * 1024 * 1024:
            raise HTTPException(413, "请求超过 2 MiB")
        raw.extend(chunk)
    try:
        return model.model_validate(parse(raw.decode()))
    except (ValueError, RecursionError):
        raise HTTPException(422, "请求结构无效，请检查评测模式和预算") from None


class Confirmation(jobs.Confirmation):
    approve_budget: online.Budget | None = None
    access_token: str = ""


class Preview(jobs.Submission):
    risks: list[Risk] = Field(default_factory=list, max_length=30)
    mode: Literal["imported", "simulation", "deepseek", "agent_execution"]
    budget: online.Budget | None = None
    project_id: int | None = Field(None, gt=0)
    new_project: str | None = Field(None, max_length=200, min_length=1)


def diagnostic(exc):
    """Do not echo a Pydantic input, answer, or YAML source line to the browser."""
    message = str(exc)
    match = re.match(r"dataset[.]jsonl:(\d+):", message)
    if match:
        prefix = f"dataset.jsonl 第 {match[1]} 行"
        cause = exc.__cause__
        if isinstance(cause, ValidationError):
            problem = cause.errors(include_input=False)[0]
            field = problem["loc"][0] if problem["loc"] else ""
            key = (
                field
                if field in ("id", "family", "prompt", "expected", "input", "should_trigger")
                else "字段"
            )
            return prefix + ("缺少 " if problem["type"] == "missing" else "请检查 ") + key
        if "duplicate ID" in message:
            return prefix + "题号重复或题族、题目为空"
        if "strict_json requires" in message:
            return prefix + " expected 需要非空的单层 JSON 对象"
        return prefix + "请检查 JSON 格式与参考答案"
    if message.startswith("answers:"):
        return "答卷第 " + message.split(":")[1] + " 行版本、内容或契约不符"
    if isinstance(exc, ValidationError) and exc.title == "Config":
        field = exc.errors(include_input=False)[0]["loc"]
        return "config.yaml 请检查 " + str(
            field[0]
            if field
            and field[0]
            in ("version", "business", "model", "repeats", "grader", "abs_tol", "rel_tol")
            else "配置字段"
        )
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        return "请检查 YAML 格式" + (f"（第 {mark.line + 1} 行）" if mark else "")
    return {
        "invalid_workbooks": "请选择不重复的公开训练工作簿并填写任务名",
        "script coverage": "请核对 fixture.jsonl 和 probes.jsonl，必须逐题对应，不能漏题",
        "unmatched or duplicate scenario": "probes.jsonl 有重复或未知题号",
        "protected field inconsistent with task": "保护字段必须出现在初始值和参考结果中，且值保持不变",
        "missing delivery cannot include a write or readback": "未交付场景不能同时设置草稿或回读末稿",
        "invalid fixture": "请检查 fixture.jsonl 的题号是否重复，文件内容不能为空或超过 4096 字节",
        "fixture coverage differs from plan": "fixture.jsonl 的题号需要与 dataset.jsonl 逐一对应",
        "invalid scripted text": "probes.jsonl 的草稿或回复不能为空或超过 4096 字节",
        "missing Skill front matter or body": "Skill 文件缺少 --- 元信息或正文",
        "invalid Skill name or description": "请检查 Skill 的 name 与 description",
        "unsupported_risk": "风险分类适用于严格字段评分的自动评测或两版导入答卷",
        "invalid_risk": "风险名称不能为空或重复，请核对筛选条件",
        "risk_scope": "风险字段或参考条件没有匹配的题目",
        "risk_number": "偏高或偏低仅适用于数值型参考字段",
        "identical_versions": "两份 Skill 完全相同，请提供第二版正文",
        "insufficient_requests": "请求上限低于题次数，Agent 每题还需要多次工具调用",
        "empty dataset": "dataset.jsonl 缺少题目",
        "offline plan exceeds 4096 trials": "计划超过 4096 题次，请减少重复次数或题量",
        "unsupported sandbox contract": "沙箱执行要求 config.yaml 使用 deepseek-flash 和 strict_json",
    }.get(message, "任务包或答卷校验失败，请检查文件、题号、分组、重复号及契约")


def process(db, spec):
    try:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            if isinstance(spec, (Preview, workbooks.Preview)):
                if (spec.project_id is None) == (not (spec.new_project or "").strip()):
                    raise HTTPException(422, "请选择已有项目或输入新项目名")
                if spec.project_id is None:
                    project = m.Project(name=spec.new_project.strip(), adapter_type="offline")
                    db.add(project)
                    db.flush()
                    access.created(db, project)
                    pid = project.id
                else:
                    pid = spec.project_id
                    access.check_project(db, pid)
                if isinstance(spec, workbooks.Preview):
                    if not db.get(m.Project, pid):
                        raise HTTPException(404, "项目不存在")
                    source = workbooks.submission(pid, spec.name, spec.ids)
                    bundle, plan = workbooks.prepare(source, root)
                    return store.freeze(db, source, bundle, plan)
                if (spec.mode == "deepseek") != bool(spec.budget):
                    raise HTTPException(422, "在线评测必须提供本次预算，离线评测不接收预算")
                if spec.agent == "pi" and spec.mode == "imported":
                    raise HTTPException(422, "导入答卷不执行 Pi")
                if spec.mode == "agent_execution" and spec.agent != "opencode":
                    raise HTTPException(422, "Agent 操作核查使用本机 OpenCode")
                risks = spec.risks
                args = {
                    "agent": spec.agent,
                    "project_id": pid,
                    "name": spec.name,
                    "mode": spec.mode,
                    "files": spec.files,
                }
                spec = (
                    online.Online(**args, budget=spec.budget)
                    if spec.budget
                    else jobs.Submission(**args)
                )
                if not db.get(m.Project, spec.project_id):
                    raise HTTPException(404, "项目不存在")
                bundle, plan = versions.prepare(spec, root)
                return store.freeze(db, spec, bundle, plan, risks)
            job = db.get(m.EvaluationPlan, spec.plan_id)
            if not job:
                raise HTTPException(404, "计划不存在")
            access.check_project(db, job.project_id)
            ctx = job.snapshot["context"]
            if ctx["mode"] == "automatic":
                raise HTTPException(409, "自动评测必须按整批预算确认")
            if ctx["mode"] == "deepseek":
                if not online.available(job.snapshot["spec"].get("agent", "opencode")):
                    raise HTTPException(503, "未启用真实调度，请检查服务端模型配置、执行口令和沙箱")
                if not secrets.compare_digest(
                    spec.access_token.encode(), online.credentials()[1].encode()
                ):
                    raise HTTPException(403, "执行口令不正确")
                if (
                    not spec.approve_budget
                    or spec.approve_budget.model_dump() != ctx["limits"]
                    or spec.evidence_jsonl
                ):
                    raise HTTPException(422, "请针对本次计划单独确认发送范围和预算，不上传答卷")
            elif spec.approve_budget or spec.access_token:
                raise HTTPException(422, "离线任务不接收授权")
            bundle, plan = store.unpack(job, root)
            run_id = store.confirm(db, job, bundle, plan, spec)
            return {
                "run_id": run_id,
                "plan_id": job.id,
                "progress": f"/api/runs/{run_id}/evaluation/progress",
            }
    except InvalidArchive as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except workbooks.Unavailable:
        db.rollback()
        raise HTTPException(503, workbooks.MISSING_SOURCE) from None
    except (
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        OverflowError,
        yaml.YAMLError,
        SchemaError,
    ) as exc:
        db.rollback()
        raise HTTPException(422, diagnostic(exc)) from None


def json_body(model):
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


@router.post("/api/evaluations/preview", openapi_extra=json_body(Preview))
async def preview(request: Request, db: DbSession):
    return await run_in_threadpool(process, db, await body(request, Preview))


@router.get("/api/evaluations/workbooks")
def workbook_catalog():
    try:
        return workbooks.catalog()
    except workbooks.Unavailable:
        raise HTTPException(503, workbooks.MISSING_SOURCE) from None


@router.post("/api/evaluations/workbooks/preview", openapi_extra=json_body(workbooks.Preview))
async def preview_workbooks(request: Request, db: DbSession):
    return await run_in_threadpool(process, db, await body(request, workbooks.Preview))


@router.post("/api/evaluations/runs", status_code=202, openapi_extra=json_body(Confirmation))
async def start(request: Request, db: DbSession):
    return await run_in_threadpool(process, db, await body(request, Confirmation))


def find(db, run_id):
    job = store.by_run(db, run_id)
    if not job:
        raise HTTPException(404, "评测运行不存在")
    return job


@router.get(BASE + "/progress")
def progress(run_id: int, db: DbSession, request: Request = None):
    job = find(db, run_id)
    actor = db.info.get("actor")
    log = db.query(m.RunLog).filter_by(run_id=run_id).order_by(m.RunLog.id.desc()).first()
    now = datetime.now()
    first = db.query(m.RunLog).filter_by(run_id=run_id).order_by(m.RunLog.id).first()
    return {
        "run_id": run_id,
        "project_id": job.project_id,
        "can_review": bool(
            actor and (actor.admin or actor.roles.get(job.project_id) in access.REVIEW)
        ),
        "regression_id": db.query(m.RegressionOccurrence.schedule_id)
        .filter_by(plan_id=job.id)
        .scalar(),
        "owner": "评测 worker" if job.state == "running" else None,
        "queued_seconds": max(0, int((now - first.created_at).total_seconds()))
        if job.state == "queued"
        else None,
        "last_event_at": log.created_at.isoformat(timespec="seconds"),
        "elapsed_in_stage": max(0, int((now - log.created_at).total_seconds())),
        "automatic": bool(request and getattr(request.app.state, "automatic", False)),
        "billing": evaluation_text.usage(db, job)
        if job.snapshot["context"]["mode"] in ("deepseek", "automatic")
        else None,
        "max_micro_cny": job.snapshot["context"].get("max_micro_cny"),
        "framework": job.snapshot["context"]["framework"],
        "text_api": job.snapshot["context"].get("api", {}).get("id"),
        "simulation": job.snapshot["context"]["mode"] == "simulation",
        "workbook": job.snapshot["context"]["mode"] == "workbook",
        "agent_execution": job.snapshot["context"]["mode"] == "agent_execution",
        "variant_count": len(job.snapshot["context"]["variants"]),
        "paired": versions.SECOND in job.snapshot["context"]["manifest"],
        "state": job.state,
        "event_id": log.id,
        "reason": db.get(m.Run, run_id).stop_reason,
        **json.loads(log.message),
    }


@router.get(BASE + "/events")
def events(
    run_id: int,
    db: DbSession,
    request: Request,
    after: int = Query(0, ge=0),
    last_event_id: int = Header(0, ge=0),
):
    import asyncio

    find(db, run_id)
    engine = db.get_bind()
    db.rollback()

    def batch(cursor):
        with Session(engine) as session:
            job = store.by_run(session, run_id)
            logs = (
                session.query(m.RunLog)
                .filter(m.RunLog.run_id == run_id, m.RunLog.id > cursor)
                .order_by(m.RunLog.id)
                .all()
            )
            return logs, not job or job.state in ("completed", "failed")

    async def stream():
        cursor = max(after, last_event_id)
        while True:
            if not await run_in_threadpool(access.stream_allowed, engine, request):
                break
            logs, done = await run_in_threadpool(batch, cursor)
            for log in logs:
                if not await run_in_threadpool(access.stream_allowed, engine, request):
                    return
                cursor = log.id
                yield {"event": "progress", "id": str(cursor), "data": log.message}
            if done:
                break
            await asyncio.sleep(0.5)

    return EventSourceResponse(stream())


@router.get("/api/evaluations/runtime")
def capabilities(request: Request):
    return {
        "enabled": online.ready(),
        "pi_enabled": online.available("pi"),
        "automatic": getattr(request.app.state, "automatic", False),
    }
