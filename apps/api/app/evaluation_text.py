"""Single and paired Prompt or fixed-Skill text evaluation. Team and account-owned endpoints use separate transports."""

import os
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, HttpUrl, TypeAdapter
from sqlalchemy import func

from apps.api.app import access
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_versions as versions
from apps.api.app import models as m
from apps.api.app import personal_models as personal
from apps.api.app.evaluation_versions import SKILLS
from packages.evaluation import archives as ar
from packages.evaluation.comparison import Candidate, fingerprint, usage_totals
from packages.evaluation.dimensions import Evidence
from packages.evaluation.skill_bundle import Strict, encode, parse
from packages.loop_core.llm_client import LLMUsage, completion_error

MaxMicroCny = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
SEND = "每次只发送当前版本的指令、案例输入和输出格式要求。无指令组只发案例与格式要求。参考答案、评分规则和其他版本留在本地。"
# Store the original text inside a validated document without adding instructions to the model.
HEADERS = {kind: f"---\nname: {kind}\ndescription: {kind}\n---\n" for kind in ("prompt", "skill")}


def prepare(spec, root, baseline):
    """Narrow the existing bundle to exactly the requested text arms before sealing."""
    bundle, base = versions.prepare(spec, root)
    name = bundle.config.business
    files = {k: f for k, f in SKILLS.items() if f in spec.files}
    hashes = {k: ar.digest(spec.files[f].encode()) for k, f in files.items()}
    if baseline:
        hashes = {"V0": None, **hashes}
    context = {
        **base.context,
        "execution_modes": {k: {"body": h, "tools": []} for k, h in hashes.items()},
        "tools": {k: [] for k in hashes},
    }
    return bundle, replace(
        base,
        candidates=tuple(Candidate(k, {name: h}) for k, h in hashes.items()),
        context=context,
        comparisons=None,
    )


class AnswerModel(Strict):
    """Request settings that can be shared without a provider or credentials."""

    model: str = Field(min_length=1, max_length=120)
    max_tokens: int = Field(default=1024, gt=0, le=65536)
    token_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"


class Provider(AnswerModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    label: str = Field(min_length=1, max_length=50)
    endpoint: str
    key_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*_KEY$")
    input_cny: float = Field(gt=0, allow_inf_nan=False)
    output_cny: float = Field(gt=0, allow_inf_nan=False)

    def key(self):
        value = os.getenv(self.key_env, "")
        if not value and self.key_env == "DEEPSEEK_API_KEY" and self.endpoint == online.gw.ENDPOINT:
            value = online.credentials()[0]
        return value

    def ready(self):
        token = online.credentials()[1]
        return bool(token and self.key() and self.key() != token)

    def public(self):
        return {**self.model_dump(exclude={"key_env"}), "ready": self.ready()}

    def price(self, prompt, completion):
        return personal.estimate(prompt, completion, self.input_cny, self.output_cny)


def providers():
    raw = os.getenv("LOOPFORGE_EVAL_APIS")
    if raw is None:
        entries = [
            Provider(
                id="deepseek",
                label="DeepSeek",
                endpoint=online.gw.ENDPOINT,
                model=online.gw.MODEL,
                key_env="DEEPSEEK_API_KEY",
                input_cny=2,
                output_cny=8,
            )
        ]
    else:
        entries = TypeAdapter(list[Provider]).validate_python(parse(raw))
    catalog = {}
    for p in entries:
        u = urlsplit(p.endpoint)
        if (
            p.id in catalog
            or u.scheme != "https"
            or not u.hostname
            or not HttpUrl(p.endpoint).host
            or u.port == 0
            or "\\" in p.endpoint
            or any(c.isspace() for c in p.endpoint)
            or u.username is not None
            or u.query
            or u.fragment
            or not u.path.endswith("/chat/completions")
        ):
            raise ValueError("invalid_api_config")
        catalog[p.id] = p
    return catalog


class TextEntry(ar.Entry):
    source: Literal["automatic"] = "automatic"


class TextUsage(ar.Usage):
    micro_cny: int | None


class TextReport(ar.Report):
    totals: TextUsage
    source: Literal["automatic"]
    api_id: str
    api_label: str
    target: Literal["prompt", "skill"] = "skill"
    grader: str = "strict_json"
    abs_tol: float = 0
    task_name: str = ""


def instruction(document, target):
    """Remove the storage wrapper once. Keep user SKILL.md metadata for export only."""
    from packages.evaluation.skill_document import split_skill_document

    raw = document.removeprefix(HEADERS[target])
    header, body = split_skill_document(raw) if target == "skill" else ("", raw)
    return header, body.strip()


def payload(api, task, skill, grader="strict_json", target="skill", *, document=True):
    if skill is not None and document:
        _, skill = instruction(skill, target)
    data = replace(task, skill=skill or "").payload(
        "A" if skill is None else "B", api.model, api.max_tokens
    )
    if grader != "strict_json" or target == "prompt":
        hint = {
            "numeric": "只返回数值，不带单位。",
            "strict_json": "只返回一个 JSON 对象。",
            "json": "只返回 JSON。",
            "exact": "只返回答案，不要解释。",
            "rules": "",
        }[grader]
        parts = [task.prompt, task.input_json if task.input_json != "{}" else "", hint]
        data["messages"][-1]["content"] = "\n".join(filter(None, parts))
    return provider_payload(api, data)


def provider_payload(api, payload):
    """Apply the same provider options to workbench and iteration requests."""
    data = dict(payload, stream=False)
    data.pop("thinking", None)
    if api.token_param != "max_tokens":
        data[api.token_param] = data.pop("max_tokens")
        data.pop("temperature", None)
    elif data.get("temperature") == 0:
        # The classifier supplies 0.0, the benchmark supplies 0. Keep the
        # archived benchmark encoding so identical requests hash identically.
        data["temperature"] = 0
    return data


def reserve_amount(messages, limit, input_cny, output_cny):
    # Budget estimate in micro-CNY. Includes a margin for message framing.
    return personal.estimate(len(encode(messages).encode()) + 256, limit, input_cny, output_cny) or 0


def reserve(api, data):
    return reserve_amount(data["messages"], data[api.token_param], api.input_cny, api.output_cny)


def freeze(ctx, spec, bundle, plan, choice):
    api = choice["api"]
    if not api or tuple(ctx["variants"]) != tuple(plan.ids) or ctx["grader"] == "custom":
        raise ValueError("invalid_text_plan")
    api_data = api.model_dump(exclude={"key_env"})
    cost = (
        sum(
            reserve(
                api,
                payload(
                    api,
                    t,
                    spec.files[SKILLS[v]] if v != "V0" else None,
                    ctx["grader"],
                    choice["target"],
                ),
            )
            for t in bundle.tasks.values()
            for v in plan.ids
        )
        * plan.repeats
    )
    if isinstance(api, personal.Personal):
        ctx["owner"] = choice["owner"]
    if choice.get("max_micro_cny") is not None:
        ctx["max_micro_cny"] = choice["max_micro_cny"]
    ctx.update(
        mode="automatic",
        instruction_protocol="body_v1",
        target=choice["target"],
        model=api.model,
        limits={"requests": ctx["planned"], "micro_cny": cost},
        disclosure=SEND,
        api=api_data,
        group=choice["group"],
        permissions={"network": api.endpoint, "tools": []},
        runtime_sha=fingerprint(
            [
                ctx["runtime_sha"],
                ar.digest(Path(__file__).read_bytes()),
                ar.digest((ar.ROOT / "packages/evaluation/harness.py").read_bytes()),
                ar.digest((ar.ROOT / "packages/loop_core/llm_client.py").read_bytes()),
                api.key_env
                if isinstance(api, Provider)
                else ar.digest(Path(personal.__file__).read_bytes()),
            ]
        ),
    )


def from_context(ctx):
    data = ctx["api"]
    if "owner" in ctx:
        return personal.Personal.model_validate(data)
    return providers().get(data["id"])


def usage(db, job):
    used = online.usage(db, job.id)
    if job.snapshot["context"].get("api", {}).get("input_cny", 0) is None:
        ar.require(used["micro_cny"] == 0, "usage_mismatch")
        used["micro_cny"] = None
    return used


def verify_usage(db, job, total):
    billed = usage(db, job)
    ar.require(
        not billed["pending"]
        and total["calls"] == billed["requests"]
        and all(total[k] == billed[k] for k in ("input", "output", "micro_cny")),
        "usage_mismatch",
    )


def send(api, data):
    with httpx.Client(timeout=90, trust_env=False, follow_redirects=False) as client:
        response = client.post(
            api.endpoint, headers={"Authorization": "Bearer " + api.key()}, json=data
        )
        response.raise_for_status()
        return response.json()


def valid_text(answer, *, target=True):
    # Never strip answer bytes. Surrounding whitespace can be part of the task.
    return isinstance(answer, str) and (not target or answer != "")


def read_text(raw, credential, *, target=True):
    """Return usable text or a safe failure code, independently of billing."""
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, "provider_failed"
    choice = choices[0]
    if target and (error := completion_error(choice.get("finish_reason", "stop"))):
        return None, error
    message = choice.get("message")
    if not isinstance(message, dict):
        return None, "provider_failed"
    answer = message.get("content")
    if (
        not valid_text(answer, target=target)
        or message.get("tool_calls")
        or message.get("function_call")
        or (credential and credential in answer)
    ):
        return None, "provider_failed"
    return answer, None


def ask(job, factory, api, key, data, n, remaining):
    from apps.worker.evaluations import owned

    amount = reserve(api, data)
    ar.require(
        amount <= remaining and n <= job.snapshot["context"]["limits"]["requests"],
        "budget_exhausted",
    )
    ar.require(not online.gw.PATHS.search(encode(data)), "provider_stopped")
    identity = (job.id, key.candidate, n)
    with factory() as db:
        current = owned(db, job.lease_token)
        ar.require(
            current and current.snapshot == job.snapshot and access.requester_allowed(db, current),
            "permission_revoked",
        )
        ctx = job.snapshot["context"]
        if (cap := ctx.get("max_micro_cny")) is not None:
            # Each route has its own preallocated share. Recheck across siblings too:
            # a provider can report usage above its reservation after a call.
            # Serialize group reservations on one row. On SQLite, owned() already
            # holds the write lock. No lock is held during network I/O.
            db.query(m.EvaluationPlan.id).filter_by(id=ctx["group"][0]).with_for_update().one()
            charge = m.EvaluationCharge
            spent = func.coalesce(charge.settled["cost"].as_integer(), charge.reserved)
            charges = (
                db.query(spent.label("cost"))
                .filter(charge.plan_id.in_(ctx["group"]))
                .with_for_update()
                .subquery()
            )
            used = db.query(func.sum(charges.c.cost)).scalar()
            ar.require(api.input_cny is not None and (used or 0) + amount <= cap, "budget_exhausted")
        private_key = None
        if isinstance(api, personal.Personal):
            sender = db.get(m.EvaluationRequester, job.id)
            ar.require(sender.user_id == job.snapshot["context"]["owner"], "permission_revoked")
            private_key = personal.unlock(db, sender.user_id, api, job.id)
        db.add(m.EvaluationCharge(plan_id=job.id, branch=key.candidate, number=n, reserved=amount))
        db.commit()
    start = time.monotonic()
    try:
        raw = personal.exchange(api.endpoint, private_key, data) if private_key else send(api, data)
        usage = LLMUsage.from_response(raw)
        if not usage.reported:
            raise ValueError()
        prompt, output = usage.input_tokens, usage.output_tokens
        cost = api.price(prompt, output)
        event = {
            "input": prompt,
            "output": output,
            "cost": cost,
            "n": n,
            "elapsed_ms": round((time.monotonic() - start) * 1000),
        }
        with factory() as db:
            db.get(m.EvaluationCharge, identity).settled = event
            db.commit()
        answer, error = read_text(raw, private_key or api.key())
    except Exception:  # noqa: BLE001 - do not persist provider bodies, prompts or credentials
        raise ar.InvalidArchive("provider_failed") from None
    if error:
        raise ar.InvalidArchive(error)
    ar.require(cost <= amount and output <= api.max_tokens, "budget_exhausted")
    return answer, event


def execute(job, bundle, plan, notify, factory):
    ctx = job.snapshot["context"]
    api = from_context(ctx)
    ar.require(
        api
        and (isinstance(api, personal.Personal) or api.ready())
        and api.model_dump(exclude={"key_env"}) == ctx["api"],
        "provider_disabled",
    )
    with factory() as db:
        ar.require(not online.usage(db, job.id)["requests"], "dispatch_already_started")
    entry = TextEntry(
        run_id=str(job.run_id),
        stages=("P1",),
        businesses=(ctx["business"],),
        variants=plan.ids,
        repeats=plan.repeats,
        planned=ctx["planned"],
        seal=fingerprint([ctx, job.evidence_sha]),
    )
    cases = {c.case: asdict(c) for c in plan.cases}
    trials = {}
    left = ctx["limits"]["micro_cny"]
    notify("direct")
    for n, (key, contract) in enumerate(plan.expected(), 1):
        item = bundle.items[key.case]
        skill = (
            None if key.candidate == "V0" else job.snapshot["spec"]["files"][SKILLS[key.candidate]]
        )
        data = payload(api, bundle.tasks[key.case], skill, ctx["grader"], ctx["target"])
        answer, event = ask(job, factory, api, key, data, n, left)
        left -= event["cost"]
        grade = bundle.score(
            key, contract, answer, source="text", trace=fingerprint([data, answer, event])
        )
        ev = Evidence(
            answer,
            usage={
                "calls": 1,
                "input": event["input"],
                "output": event["output"],
                "micro_cny": event["cost"] if api.input_cny is not None else None,
                "seconds": event["elapsed_ms"] / 1000,
            },
            call_numbers=[n],
        )
        trial = ar.detail(
            entry,
            {**cases[key.case], "prompt": item.prompt, "input": item.input},
            key,
            {"grade": asdict(grade), **asdict(ev)},
            key.candidate,
            {},
        )
        trial.ledger = key.candidate
        trials[key] = trial
    notify("scoring")
    groups = {
        a: ar.dimensions([t for k, t in trials.items() if k.candidate == a], plan.repeats)
        for a in plan.ids
    }
    total = usage_totals([t.grade() for t in trials.values()])
    with factory() as db:
        verify_usage(db, job, total)
    return TextReport(
        **entry.model_dump(),
        api_id=api.id,
        task_name=ctx["name"],
        target=ctx["target"],
        grader=ctx["grader"],
        abs_tol=bundle.config.abs_tol,
        api_label=api.label,
        complete=True,
        valid=len(trials),
        cases=len(bundle.items),
        model=api.model,
        limits=ctx["limits"],
        plan_sha={"preview": ctx["plan_sha"]},
        skill_sha={a: ctx["manifest"][f] for a, f in SKILLS.items() if a in plan.ids},
        totals=total,
        offline={},
        overall=groups,
        by_business={ctx["business"]: groups},
        by_skill={},
        by_scope={},
        assessments={k: {"status": "not_assessed"} for k in ("model", "human")},
        arm_labels={
            v: {"V0": "no_instruction", "V1": "original", "V2": "candidate"}[v] for v in plan.ids
        },
        framework=None,
        permissions=ctx["permissions"],
        price_micro={"input": api.input_cny, "output": api.output_cny}
        if api.input_cny is not None
        else None,
    ), trials
