"""Turn a completed text evaluation into one explicitly confirmed optimization run."""

import secrets
from copy import copy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, SecretStr
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from apps.api.app import access, iteration_amount, iteration_inputs
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_store as store
from apps.api.app import evaluation_text as text
from apps.api.app.api.dependencies import DbSession
from apps.api.app.api.routes import optimization as opt
from apps.api.app.api.routes.evaluation_jobs import body, diagnostic, json_body
from apps.api.app.evaluation_versions import SKILLS
from apps.api.app.iteration_model import EDITOR_MAX_TOKENS, provider
from apps.api.app.models import EvaluationCharge
from packages.evaluation import archives as ar
from packages.evaluation.comparison import Candidate, Plan, fingerprint, usage_totals
from packages.evaluation.iteration import development_goal
from packages.evaluation.iteration_baseline import _families, baseline
from packages.evaluation.iteration_budget import reference_calls
from packages.evaluation.iteration_grading import load_grader
from packages.evaluation.skill_bundle import Bundle, Strict, encode, parse
from packages.loop_core.budget import paired_acceptance_calls
from packages.optimizers import GEPA_VERSION, OptimizerPlan, skillopt_business

router = APIRouter(tags=["evaluation iteration"])
URL = "/api/runs/{run_id}/iteration"
DISCLOSURE = (
    "用所选版本重新作答。原评测题全部用于开发，旧答卷不交给优化器。"
    "作答端每次只接收当前正文和单题。改稿端接收目标、正文、开发题与开发答案和纠错记录。"
    "验证和验收答案只在本地评分。请求上限包含验收与重试，按实际用量计费。"
)


class ReservedCases(Strict):
    validation: str
    locked_test: str


class Preview(Strict):
    variant: Literal["V1", "V2"]
    authorization_id: str | None = Field(default=None, pattern=r"^me\.[a-f0-9]{32}$")
    goal: str = Field(min_length=1)
    critical_fields: list[str] = Field(default_factory=list)
    validation: str = ""
    locked_test: str = ""
    max_target_calls: int | None = Field(default=None, gt=0)
    max_optimizer_calls: int | None = Field(default=None, gt=0)
    max_optimizer_tokens: int | None = Field(default=None, gt=0, le=65536)
    max_micro_cny: text.MaxMicroCny | None = None
    rounds: int | None = Field(default=None, gt=0)


class Confirmation(Preview):
    seal: str = Field(pattern=r"^[0-9a-f]{64}$")
    approved: Literal[True]
    access_token: SecretStr = SecretStr("")


def fresh(raw, label):
    rows = []
    for index, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = parse(line)
            rows.append({"should_trigger": True, "input": {}, **value})
        except (ValueError, TypeError):
            raise HTTPException(422, f"{label}第 {index} 行需要一个 JSON 对象") from None
    if not rows:
        raise HTTPException(422, f"请提供独立的{label}")
    return rows


def source(db, run_id, variant, *, read_only=False):
    job = store.by_run(db, run_id)
    if not job:
        raise HTTPException(404, "未找到工作台评测")
    access.check_project(db, job.project_id, access.READ if read_only else access.WRITE)
    ctx = job.snapshot["context"]
    if job.state != "completed" or ctx["mode"] != "automatic":
        raise HTTPException(409, "仅支持已完成的 Prompt 或固定加载 Skill 正文自动评测")
    if variant not in ctx["variants"]:
        raise HTTPException(422, "请选择本次评测中提交的指令版本")
    if "owner" in ctx and ctx["owner"] != db.info["actor"].id:
        raise HTTPException(403, "请由原模型的所有者确认")
    # Check the archived evidence and every input byte. Runtime hashes may have
    # changed since evaluation, so do not re-enqueue the old plan or replay it.
    return job, ctx, job.snapshot["spec"]["files"], store.read(db, job)


def original_baseline(db, job, archive, bundle, bindings, variant, seed):
    """Only the selected arm was measured. New validation cases have no prior trials."""
    ctx = job.snapshot["context"]
    # Reconstruct only the original request settings. The provider, prices and
    # credentials currently available are not evidence of past usage.
    api = text.AnswerModel(**{k: ctx["api"][k] for k in text.AnswerModel.model_fields})
    original = copy(bundle)
    original.items = {k: bundle.items[k] for k, part in bindings.items() if part != "locked_test"}
    eligible = original.plan("text").cases
    cases = {
        c.case: replace(c, partition="development") for c in eligible if bindings[c.case] == "train"
    }
    plan = Plan(
        tuple(cases.values()),
        (Candidate(variant, {ctx["business"]: fingerprint(seed)}),),
        original.config.repeats,
        {"model": api.model, "tools": [], "permissions": ctx["permissions"], **ctx["limits"]},
    )
    contracts = dict(plan.expected())
    charges = {
        charge.number: charge
        for charge in db.query(EvaluationCharge).filter_by(plan_id=job.id, branch=variant)
    }
    grades = []
    for trial in archive.trials.values():
        if trial.variant != variant:
            continue
        key = replace(trial.key, partition="development")
        case = cases[key.case]
        payload = text.payload(
            api,
            original.tasks[key.case],
            seed,
            original.config.grader,
            ctx.get("target", "skill"),
            document=False,
        )
        charge = charges.get(trial.call_numbers[0]) if len(trial.call_numbers) == 1 else None
        # Match the exact outbound request from evaluation_text.execute. A legacy
        # file wrapper or changed model setting can invalidate just this evidence.
        compatible = (
            trial.key.partition == "execution"
            and trial.input_sha == case.input_sha
            and trial.family == case.family
            and charge is not None
            and charge.settled.get("n") == charge.number
            and trial.trace == fingerprint([payload, trial.answer, charge.settled])
        )
        grade = original.score(
            key, contracts.get(key, ""), trial.answer, trace=trial.trace, usage=trial.usage or {}
        )
        if not compatible or trial.grader_sha != grade.grader_sha or trial.passed != grade.passed:
            grade.status = "mismatch"
        grades.append(grade)
    result = baseline(
        plan,
        grades,
        budget_preview={
            "requests": len(charges),
            "micro_cny": sum(c.reserved for c in charges.values())
            if ctx["api"].get("input_cny") is not None
            else None,
        },
        actual_usage=usage_totals(grades),
    )
    # Prior evaluation repeats apply to development only. Validation has yet
    # to see even the first seed answer. Count each requested case once.
    pending = tuple(
        replace(c, partition="validation") for c in eligible if bindings[c.case] == "validation"
    )
    if pending:
        result["validation"] = baseline(replace(plan, cases=pending, repeats=1), [])["validation"]
    else:
        # Older completed evaluations have no split index. Recheck the original
        # development input without requiring an active credential or new cases.
        index = development_index(bundle, api, ctx.get("target", "skill"))
        result.update(iteration_inputs.iteration_notice(index))
    return result


def dataset(files, variant, supplements=None):
    parts = {"train": [parse(line) for line in files["dataset.jsonl"].splitlines() if line.strip()]}
    if supplements is not None:
        parts["validation"] = fresh(supplements.validation, "验证题")
        parts["locked_test"] = fresh(supplements.locked_test, "验收题")
    rows = [item for items in parts.values() for item in items]
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "SKILL.md").write_bytes(files[SKILLS[variant]].encode())
        (root / "config.yaml").write_bytes(files["config.yaml"].encode())
        (root / "dataset.jsonl").write_text("\n".join(map(encode, rows)), encoding="utf-8")
        bundle = Bundle(root)
    bindings = {r["id"]: name for name, items in parts.items() for r in items}
    return bundle, bindings, {k: len(v) for k, v in parts.items()}


def search_request(
    bundle,
    bindings,
    variant,
    api,
    target,
    name,
    *,
    goal="",
    rounds=None,
    max_target_calls=None,
    max_optimizer_calls=None,
):
    """Same rendered model inputs and official plan checks at both confirmations."""
    cfg = bundle.config
    header, seed = text.instruction(bundle.skill, target)
    skill = target == "skill"
    if skill and rounds is not None:
        raise HTTPException(422, "SkillOpt 按官方周期计算步数，请移除自定义轮数")
    rounds = (
        skillopt_business.steps_for(list(bindings.values()).count("train"))
        if skill
        else (rounds or 4)
    )
    plan = OptimizerPlan(
        engine="skillopt" if skill else "gepa",
        selection=None if skill else "current_best",
        max_target_calls=max_target_calls,
        max_optimizer_calls=max_optimizer_calls,
    )
    cases = []
    for uid, row in bundle.items.items():
        question = text.payload(api, bundle.tasks[uid], seed, cfg.grader, target, document=False)[
            "messages"
        ][-1]["content"]
        cases.append(
            opt.TestCaseInput(
                partition=bindings[uid],
                family_id=row.family,
                question=question,
                expected_answer=bundle.reference(row),
            )
        )
    request = opt.RunRequest(
        task_name=f"{name} · {variant} 自动迭代",
        artifact_type=target,
        prompt_content=header + seed,
        optimization_goal=goal,
        grader=load_grader({"kind": cfg.grader, "abs_tol": cfg.abs_tol, "rel_tol": cfg.rel_tol}),
        max_rounds=rounds,
        test_cases=cases,
        optimizer=plan,
    )
    error = opt._validate_plan(request)
    if error:
        raise HTTPException(422, error)
    return request


def development_index(bundle, api, target):
    rows = (
        (
            text.payload(api, task, None, bundle.config.grader, target)["messages"][-1]["content"],
            "train",
        )
        for task in bundle.tasks.values()
    )
    return iteration_inputs.partition_index(bundle.items, rows, allow_repeats=True)


def initial_partition(db, pid, files, data, api, bundle):
    coverage = None
    if data.reserved_cases:
        bundle, bindings, counts = dataset(files, "V1", data.reserved_cases)
        req = search_request(bundle, bindings, "V1", api, data.target, data.name)
        cases = bundle.plan("text").cases
        coverage = {
            part: {
                "cases": count,
                "families": _families([c for c in cases if bindings[c.case] == part]),
            }
            for part, count in counts.items()
        }
        rows = ((c.question, c.partition) for c in req.test_cases)
        index = iteration_inputs.partition_index(bundle.items, rows)
    else:
        index = development_index(bundle, api, data.target)
    iteration_inputs.check_project(db, pid, index)
    return coverage, index


def authorization(settings):
    return {
        "scope": settings.get("scope", "site"),
        **{
            k: settings[k]
            for k in (
                "id",
                "label",
                "endpoint",
                "model",
                "token_param",
                "max_tokens",
                "input_cny",
                "output_cny",
            )
        },
    }


@router.get(URL + "/baseline")
def diagnose(run_id: int, variant: Literal["V1", "V2"], db: DbSession):
    try:
        job, ctx, files, archive = source(db, run_id, variant, read_only=True)
        bundle, bindings, _ = dataset(files, variant)
        _, seed = text.instruction(bundle.skill, ctx.get("target", "skill"))
        return {
            **original_baseline(db, job, archive, bundle, bindings, variant, seed),
            "authorization": authorization(ctx["api"]),
            # The diagnostic view only inspects the already assessed development set.
            "common_fields": sorted(
                set.intersection(*(set(r.expected) for r in bundle.items.values()))
            )
            if bundle.config.grader in ("json", "strict_json")
            and all(isinstance(r.expected, dict) for r in bundle.items.values())
            else [],
            "risk_rules": ctx.get("risk_rules", []),
            "reserved": ctx.get("reserved"),
        }
    except (ar.InvalidArchive, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise HTTPException(409, "原评测回执不完整或已变化，无法核验原稿") from None


def prepare(db, run_id, data):
    job, ctx, files, archive = source(db, run_id, data.variant)
    actor = db.info["actor"].id
    if ctx["api"].get("scope") == "temporary" and data.authorization_id is None:
        raise HTTPException(409, "原临时凭据已释放，请重新授权相同配置的个人模型")
    api = provider(db, actor, ctx, data.authorization_id, source_run_id=run_id)
    settings = api.model_dump(exclude={"key_env"})
    supplements = data
    if "reserved" in ctx:
        if data.validation or data.locked_test:
            raise HTTPException(422, "初评已冻结分区，不能用其他题覆盖")
        supplements = ReservedCases.model_validate(job.snapshot["reserved_cases"])
    bundle, bindings, counts = dataset(files, data.variant, supplements)
    cfg = bundle.config
    target = ctx.get("target", "skill")
    _, seed = text.instruction(bundle.skill, target)
    if not data.goal.strip() or not seed:
        raise HTTPException(422, "目标和待改正文不能为空")
    fields = data.critical_fields
    if fields and (
        cfg.grader not in ("json", "strict_json")
        or len(set(fields)) != len(fields)
        or any(not key.strip() for key in fields)
        or any(
            not isinstance(r.expected, dict) or not set(fields) <= r.expected.keys()
            for r in bundle.items.values()
        )
    ):
        raise HTTPException(422, "关键字段应为每道题都包含的 JSON 顶层字段名，且不能重复")
    rules = ctx.get("risk_rules", [])
    goal = development_goal(data.goal, fields, grader=bundle.grader, rules=rules)
    skill = target == "skill"
    if not skill and data.max_optimizer_tokens is not None:
        raise HTTPException(422, "此项改稿输出上限仅用于 SkillOpt。")
    editor_limit = data.max_optimizer_tokens or EDITOR_MAX_TOKENS
    recipe = skillopt_business.preview(counts["train"]) if skill else None
    estimate = reference_calls(counts, "skillopt" if skill else "gepa", data.rounds or 4, recipe)
    reserve = paired_acceptance_calls(counts["locked_test"])
    target_calls = data.max_target_calls or estimate["reference"]["target"] + reserve
    edit_calls = data.max_optimizer_calls or max(1, estimate["reference"]["optimizer"])
    request = search_request(
        bundle,
        bindings,
        data.variant,
        api,
        target,
        ctx["name"],
        goal=goal,
        rounds=data.rounds,
        max_target_calls=target_calls,
        max_optimizer_calls=edit_calls,
    )
    plan, rounds, cases = request.optimizer, request.max_rounds, request.test_cases
    required = estimate["required_target_capacity"]
    training_limit = target_calls - reserve
    if training_limit < required:
        raise HTTPException(
            422,
            f"训练至少需预留 {required} 次、两稿验收需 {reserve} 次作答，"
            f"合计至少 {required + reserve} 次。尚未占用题目。",
        )
    try:
        amounts = iteration_amount.preview(settings, seed, cases, data.max_micro_cny)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    contract = {
        **({"max_micro_cny": data.max_micro_cny, **amounts} if data.max_micro_cny else {}),
        "acceptance_target_calls": reserve,
        "source_run_id": run_id,
        "project_id": job.project_id,
        "requester": actor,
        "variant": data.variant,
        "target": target,
        "grader": cfg.grader,
        "critical_fields": fields,
        "risk_rules": rules,
        "case_ids": list(bindings),
        "source_seal": job.seal,
        "source_result": job.result_sha,
        "api": settings,
        "max_optimizer_tokens": editor_limit,
        "engine_version": recipe or GEPA_VERSION,
        **({"owner": actor} if "owner" in ctx else {}),
    }
    disclosure = (
        DISCLOSURE + f"训练作答最多 {training_limit} 次，独立验收预留 {reserve} 次。"
        f"训练作答至少需预留 {required} 次，按实际请求计费。后续候选验证、复验和重试可能使训练提前结束。"
    )
    if rules:
        disclosure += "改稿端还会收到初评时确认的业务风险规则及开发题的命中情况。"
    if (
        not ctx.get("instruction_protocol")
        and files[SKILLS[data.variant]] != text.HEADERS[target] + seed
    ):
        disclosure += "旧版评测可能包含文件头或首尾空白，本次按正文重新测量原稿。"
    inputs = iteration_inputs.check(db, contract, bundle.items, cases)
    seal = fingerprint([contract, request.model_dump(exclude={"llm", "test_llm"}), disclosure])
    if data.max_micro_cny is not None:
        contract["amount_plan"] = seal
        contract["previous_approval"] = iteration_amount.last_approval(db, job.project_id, seal)
        seal = fingerprint([seal, contract["previous_approval"]])
    contract["seal"] = seal
    public = {
        "seal": seal,
        "engine": plan.engine,
        "variant": data.variant,
        "counts": counts,
        "model": api.model,
        "endpoint": api.endpoint,
        "authorization": authorization(settings),
        "requires_token": "owner" not in ctx,
        "rounds": rounds,
        "max_target_calls": target_calls,
        "max_micro_cny": data.max_micro_cny,
        **amounts,
        "minimum_training_calls": required,
        "training_target_limit": training_limit,
        "acceptance_target_calls": reserve,
        "max_optimizer_calls": edit_calls,
        "disclosure": disclosure,
        "max_tokens": api.max_tokens,
        "max_optimizer_tokens": editor_limit,
        "input_cny": api.input_cny,
        "output_cny": api.output_cny,
    }
    if not isinstance(data, Confirmation):
        public["baseline"] = original_baseline(
            db, job, archive, bundle, bindings, data.variant, seed
        )
    return public, request, contract, inputs


def process(db, run_id, data):
    try:
        public, request, contract, inputs = prepare(db, run_id, data)
        if not isinstance(data, Confirmation):
            return public
        if not secrets.compare_digest(data.seal, public["seal"]):
            raise HTTPException(409, "任务内容或预算已变化，请重新预览")
        if public["requires_token"]:
            token = online.credentials()[1]
            if not token or not secrets.compare_digest(
                token.encode(), data.access_token.get_secret_value().encode()
            ):
                raise HTTPException(403, "请核对团队执行口令")
        try:
            iteration_inputs.reserve(db, contract, *inputs)
            if (
                "amount_plan" in contract
                and iteration_amount.last_approval(
                    db, contract["project_id"], contract["amount_plan"], lock=True
                )
                != contract["previous_approval"]
            ):
                db.rollback()
                raise HTTPException(409, "本次预算已确认，请重新预览")
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "题目或题族已被其他任务提交，请检查已有运行") from None
        result = opt.create_search_run(
            request, opt._run_in_background, isolated_sessions=lambda: db, business=contract
        )
        if "error" in result:
            raise HTTPException(422, result["error"])
        return result
    except ar.InvalidArchive:
        raise HTTPException(409, "评测回执、模型或权限已变化，请核对原评测与模型配置") from None
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        raise HTTPException(422, diagnostic(exc)) from None


@router.post(URL + "/preview", openapi_extra=json_body(Preview))
async def preview(run_id: int, request: Request, db: DbSession):
    return await run_in_threadpool(process, db, run_id, await body(request, Preview))


@router.post(URL + "/start", status_code=202, openapi_extra=json_body(Confirmation))
async def start(run_id: int, request: Request, db: DbSession):
    return await run_in_threadpool(process, db, run_id, await body(request, Confirmation))
