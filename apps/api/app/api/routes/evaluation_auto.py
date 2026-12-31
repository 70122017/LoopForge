"""Select one or more approved text APIs. Confirm every sibling in one transaction."""

import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from apps.api.app import access, iteration_inputs
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_store as store
from apps.api.app import evaluation_text as text
from apps.api.app import evaluation_versions as versions
from apps.api.app import models as m
from apps.api.app import personal_models as personal
from apps.api.app.api.dependencies import DbSession
from apps.api.app.api.routes.evaluation_iteration import ReservedCases, initial_partition
from apps.api.app.api.routes.evaluation_jobs import body, diagnostic, json_body
from apps.api.app.business_review import Risk
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.skill_bundle import Strict

router = APIRouter(tags=["automatic evaluation"])
BASE = "/api/evaluations/automatic"


class Preview(Strict):
    project_id: int | None = Field(None, gt=0)
    new_project: str | None = Field(None, max_length=200)
    name: str = Field(min_length=1, max_length=100)
    dataset: str
    reserved_cases: ReservedCases | None = None
    original: str
    candidate: str | None = None
    target: Literal["prompt", "skill"] = "skill"
    baseline: bool = False
    grader: Literal["strict_json", "exact", "numeric", "rules", "json"] = "strict_json"
    abs_tol: float = Field(0, ge=0, allow_inf_nan=False)
    repeats: int = Field(gt=0, le=2048)
    apis: list[str] = Field(min_length=1)
    max_micro_cny: text.MaxMicroCny | None = None
    risks: list[Risk] = Field(default_factory=list, max_length=30)


class Budget(online.Budget):
    # Unknown-price providers are bounded by request and output counts only.
    micro_cny: int = Field(ge=0, le=2_147_483_647)
    max_micro_cny: text.MaxMicroCny | None = None


class Confirm(Strict):
    plan_ids: list[str] = Field(min_length=1)
    seals: list[str]
    approve_budget: Budget
    access_token: str = ""


def catalog(db):
    try:
        return {**text.providers(), **personal.available(db, db.info["actor"].id)}
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(503, "请检查服务端 LOOPFORGE_EVAL_APIS 配置") from None


def iteration_source(db, run_id):
    from apps.api.app.api.routes.evaluation_iteration import source

    try:
        job, ctx, _, _ = source(db, run_id, "V1")
    except ar.InvalidArchive:
        raise HTTPException(409, "请核对来源评测回执") from None
    if "owner" not in ctx:
        raise HTTPException(409, "共享模型不能改用个人授权")
    return job


@router.get(BASE + "/providers")
def providers(db: DbSession, source_run_id: int | None = None):
    if source_run_id is not None:
        job = iteration_source(db, source_run_id)
        models = personal.available(db, db.info["actor"].id, source_run_id=job.run_id)
        return [v.public() for v in models.values()]
    return [v.public() for v in catalog(db).values()]


def owner(db):
    actor = db.info["actor"]
    if not actor.can_create and not access.WRITE.intersection(actor.roles.values()):
        raise HTTPException(403, "需要创建或编辑项目权限")
    return actor.id


@router.post(BASE + "/personal", status_code=201, openapi_extra=json_body(personal.Add))
async def add_personal(request: Request, db: DbSession, source_run_id: int | None = None):
    uid = owner(db)
    if request.url.scheme != "https" and request.url.hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise HTTPException(400, "请在 HTTPS 或本机打开站点后添加密钥")
    try:
        data = await body(request, personal.Add)
    except HTTPException:
        raise HTTPException(422, "请检查 HTTPS 地址、密钥、模型名和成对的正数单价") from None
    source = iteration_source(db, source_run_id) if source_run_id is not None else None
    try:
        return await run_in_threadpool(personal.create, db, uid, data, source=source)
    except ar.InvalidArchive:
        raise HTTPException(409, "本次临时授权须与来源评测的模型配置相同") from None
    except (OSError, ValueError):
        raise HTTPException(503, "无法使用本机密钥库，请检查站点配置") from None


@router.post(BASE + "/personal/{model_id}/remove")
def remove_personal(model_id: str, db: DbSession):
    removed = db.query(m.PersonalModel).filter_by(id=model_id, user_id=db.info["actor"].id).delete()
    if not removed:
        raise HTTPException(404, "未找到个人模型")
    db.commit()
    return {"ok": True}


@router.post(BASE + "/personal/{model_id}/probe")
def probe_personal(model_id: str, db: DbSession):
    uid = owner(db)
    api = personal.available(db, uid).get(model_id)
    if not api:
        raise HTTPException(404, "未找到个人模型")
    try:
        key = personal.unlock(db, uid, api)
        db.rollback()
        response = personal.exchange(
            api.endpoint.removesuffix("/chat/completions") + "/models", key
        )
        models = response["data"]
        if not isinstance(models, list):
            raise TypeError()
        return {"listed": any(isinstance(x, dict) and x.get("id") == api.model for x in models)}
    except Exception:  # noqa: BLE001 - never relay an upstream response or credential
        raise HTTPException(
            422, "无法读取公开 HTTPS 服务的模型列表。请核对地址、权限和密钥，部分服务不支持此接口。"
        ) from None


def total(plans):
    contexts = [p.snapshot["context"] for p in plans]
    cap = contexts[0].get("max_micro_cny")
    if any(ctx.get("max_micro_cny") != cap for ctx in contexts):
        raise HTTPException(409, "整批金额上限不一致，请重新预览")
    reserved = sum(ctx["limits"]["micro_cny"] for ctx in contexts)
    if cap is not None:
        if any(ctx["api"]["input_cny"] is None for ctx in contexts):
            raise HTTPException(422, "设置金额上限时，请先为所有模型填写输入和输出单价")
        if reserved > cap:
            raise HTTPException(
                422,
                f"本批初评共需预留 ¥{reserved / 1e6:.6f}，超出金额上限。请减少案例、模型或重复次数，或调整上限",
            )
    return Budget(
        requests=sum(ctx["limits"]["requests"] for ctx in contexts),
        micro_cny=reserved,
        max_micro_cny=cap,
    )


def prepare(db, data):
    apis = catalog(db)
    if len(set(data.apis)) != len(data.apis) or not set(data.apis) <= apis.keys():
        raise HTTPException(422, "请选择有效且不重复的 API")
    if bool(data.project_id) == bool((data.new_project or "").strip()) or not data.name.strip():
        raise HTTPException(422, "请填写任务名并选择或新建项目")
    if data.project_id:
        pid = data.project_id
        access.check_project(db, pid)
        if not db.get(m.Project, pid):
            raise HTTPException(404, "项目不存在")
    else:
        project = m.Project(name=data.new_project.strip(), adapter_type="offline")
        db.add(project)
        db.flush()
        access.created(db, project)
        pid = project.id

    def document(value):
        if not value.strip():
            raise HTTPException(422, "请填写待测内容")
        return text.HEADERS[data.target] + value

    group = [str(uuid4()) for _ in data.apis]
    plans = []
    reserved = None
    for api_id, uid in zip(data.apis, group, strict=True):
        api = apis[api_id]
        files = {
            "SKILL.md": document(data.original),
            "dataset.jsonl": data.dataset,
            "config.yaml": yaml.safe_dump(
                {
                    "version": 1,
                    "business": "workbook",
                    "model": api.model,
                    "repeats": data.repeats,
                    "grader": data.grader,
                    "abs_tol": data.abs_tol,
                }
            ),
        }
        if data.candidate is not None:
            files[versions.SECOND] = document(data.candidate)
        # Use the same sealed file schema as imported jobs, with text-only execution.
        spec = jobs.Submission(
            project_id=pid,
            name=(data.name.strip()[:64] + " · " + api.model[:33]),
            files=files,
            mode="imported",
        )
        with TemporaryDirectory() as tmp:
            bundle, plan = text.prepare(spec, Path(tmp), data.baseline)
            if not plans:
                reserved, index = initial_partition(db, pid, files, data, api, bundle)
            plans.append(
                store.build_plan(
                    db,
                    spec,
                    bundle,
                    plan,
                    data.risks,
                    uid=uid,
                    split_index=index,
                    reserved=reserved,
                    supplements=data.reserved_cases,
                    choice={
                        "api": api,
                        "group": group,
                        "owner": db.info["actor"].id,
                        "max_micro_cny": data.max_micro_cny,
                        "target": data.target,
                    },
                )
            )
    budget = total(plans).model_dump(exclude_none=True)
    result = {
        "plan_ids": group,
        "seals": [p.seal for p in plans],
        "budget": budget,
        "project_id": pid,
        "cases": len(bundle.items),
        **({"reserved": reserved} if reserved else {}),
        **iteration_inputs.iteration_notice(index),
        "repeats": data.repeats,
        "disclosure": text.SEND,
        "variants": list(plan.ids),
        "grader": data.grader,
        "target": data.target,
        "routes": [
            {**apis[k].public(), "limits": p.snapshot["context"]["limits"]}
            for k, p in zip(data.apis, plans, strict=True)
        ],
    }
    db.commit()
    return result


def enqueue(db, data):
    apis = catalog(db)
    uid_actor = db.info["actor"].id
    plans = []
    for uid in data.plan_ids:
        job = db.get(m.EvaluationPlan, uid)
        if not job:
            raise HTTPException(404, "计划不存在")
        access.check_project(db, job.project_id)
        ctx = job.snapshot["context"]
        if ctx["mode"] != "automatic" or ctx["group"] != data.plan_ids:
            raise HTTPException(409, "请确认同一批次的所有模型")
        api = apis.get(ctx["api"]["id"])
        if "owner" in ctx:
            if ctx["owner"] != uid_actor:
                raise HTTPException(403, "请用自己的账号重新预览")
            if job.run_id is None and (
                not isinstance(api, personal.Personal) or api.model_dump() != ctx["api"]
            ):
                raise HTTPException(409, "个人模型已删除、过期或已被使用，请重新预览")
        else:
            token = online.credentials()[1]
            if not token or not secrets.compare_digest(token.encode(), data.access_token.encode()):
                raise HTTPException(403, "请核对团队执行口令")
            if not isinstance(api, text.Provider) or not api.ready():
                raise HTTPException(503, "模型未就绪，请检查密钥及执行口令")
        plans.append(job)
    if data.seals != [p.seal for p in plans] or total(plans) != data.approve_budget:
        raise HTTPException(409, "模型计划或预算已变化，请重新预览")
    ids = []
    pending = any(job.run_id is None for job in plans)
    for job in plans:
        ctx = job.snapshot["context"]
        if "owner" in ctx and job.run_id is None:
            personal.bind(db, uid_actor, apis[ctx["api"]["id"]], job)
        with TemporaryDirectory() as tmp:
            bundle, plan = store.unpack(job, Path(tmp))
            confirmation = jobs.Confirmation(plan_id=job.id, seal=job.seal, evidence_jsonl="")
            ids.append(store.enqueue(db, job, bundle, plan, confirmation, db.info["actor"].id))
    if pending:
        first = plans[0]
        index = first.snapshot["context"].get("split_index")
        if index:
            # Check inside the same write transaction, including plans approved
            # since preview. A conflicting group and its credentials roll back together.
            iteration_inputs.check_project(db, first.project_id, index)
    db.commit()
    return {"run_ids": ids}


def transaction(db, action, data):
    try:
        return action(db, data)
    except ar.InvalidArchive as exc:
        db.rollback()
        if str(exc) == "credential_unavailable":
            raise HTTPException(409, "个人凭据已失效，请重新添加或检查站点密钥库") from None
        raise HTTPException(409, "计划已变化，请重新预览") from None
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError, yaml.YAMLError) as exc:
        db.rollback()
        raise HTTPException(422, diagnostic(exc)) from None


@router.post(BASE + "/preview", openapi_extra=json_body(Preview))
async def preview(request: Request, db: DbSession):
    return await run_in_threadpool(transaction, db, prepare, await body(request, Preview))


@router.post(BASE + "/runs", status_code=202, openapi_extra=json_body(Confirm))
async def start(request: Request, db: DbSession):
    return await run_in_threadpool(transaction, db, enqueue, await body(request, Confirm))


@router.get("/api/runs/{run_id}/evaluation/models")
def models(run_id: int, db: DbSession):
    source = store.by_run(db, run_id)
    if not source or source.snapshot["context"]["mode"] != "automatic":
        raise HTTPException(404, "没有自动评测批次")
    group = source.snapshot["context"]["group"]
    rows = []
    for uid in group:
        p = db.get(m.EvaluationPlan, uid)
        if not p or p.project_id != source.project_id or p.snapshot["context"]["group"] != group:
            raise HTTPException(409, "批次不完整")
        ctx = p.snapshot["context"]
        api = ctx["api"]
        row = {
            "id": p.run_id,
            "api": api["id"],
            "label": api["label"],
            "model": api["model"],
            "state": p.state,
            "usage": text.usage(db, p),
            "max_micro_cny": ctx.get("max_micro_cny"),
            "planned": ctx["planned"],
            "variants": list(ctx["variants"]),
        }
        if p.state == "completed":
            try:
                a = store.read(db, p)
                ids = a.report.variants
                row["variants"] = list(ids)
                row["passed"] = [a.report.overall[v].business["passed"] for v in ids]
                if len(ids) > 1:
                    metrics = a.compare(*ids[-2:]).metrics
                    row.update(fixed=metrics["fixed"], harmed=metrics["harmed"])
            except (ValueError, KeyError, TypeError):
                row["state"] = "invalid"
        rows.append(row)
    return rows
