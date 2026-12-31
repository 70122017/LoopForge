"""Claims task and search-only SkillOpt runner. The CLI here is local only."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import ClassVar

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.core.database import Base
from apps.api.app.models import Run
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.budget import BudgetConfig, BudgetTracker
from packages.loop_core.llm_client import LLMClient, LLMConfig
from packages.loop_core.runner import LoopRunner
from packages.optimizers import SKILLOPT_VERSION
from packages.optimizers.skillopt_bridge import run_skillopt

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "examples/benchmark/skillopt_claims"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-23/skillopt-claims.json"
OUT = ROOT / "benchmark_runs/skillopt-claims-local-01"
PAIRED_ARCHIVE = ARCHIVE.with_name("skillopt-claims-paired.json")
PAIRED_OUT = OUT.with_name("skillopt-claims-local-02")
FIRST_DIGEST = "d4105c5ea0c15efa2374f33bfe8b61d5b1574eb73dc8440b6a7fd0a7eaeec49f"
MODEL = "Qwen3.5-9B-Q4_K_M"
API = "http://127.0.0.1:18437/v1"
LIMITS = {
    "max_rounds": 3,
    "max_candidates_per_round": 1,
    "max_target_calls": 96,
    "max_optimizer_calls": 18,
    "max_tokens": 135000,
    "max_seconds": 2400,
}


def task():
    groups = load(DATA / "cases.json")
    if set(groups) != {"train", "validation"}:
        raise ValueError("Development and selection only")
    cases, families, questions = [], {}, set()
    for split, prefix in (("train", "D"), ("validation", "V")):
        if len(groups[split]) != 12:
            raise ValueError("Expected twelve cases in each split")
        for i, (family, question, route, amount, urgent, notify) in enumerate(groups[split], 1):
            if (
                not family
                or families.setdefault(family, split) != split
                or question in questions
                or type(amount) is not int
                or str(amount) not in question
                or type(urgent) is not bool
                or type(notify) is not bool
                or route not in ("archive", "review", "ready", "supply")
            ):
                raise ValueError("Invalid case or repeated family across partitions")
            questions.add(question)
            cases.append(
                {
                    "id": f"{prefix}{i}",
                    "family": family,
                    "partition": split,
                    "question": question,
                    "expected_answer": canonical(
                        {"route": route, "amount": amount, "urgent": urgent, "notify": notify}
                    ),
                }
            )
    return {
        "engine": "skillopt",
        "version": SKILLOPT_VERSION,
        "artifact": "skill",
        "seed": (DATA / "baseline.txt").read_text(encoding="utf-8"),
        "goal": "根据已核准的报销预审结果改进指令，保留原先正确的行为。",
        "protected": ["照录本次申报的人民币整数金额", "只给出预审建议"],
        "cases": cases,
        "limits": LIMITS,
        "json_output": True,
        "thinking": False,
        "acceptance": False,
        "rule": "Compare each candidate to its retained parent and original. Preserve fields, correct cited cases and strictly increase validation accuracy.",
    }


def protocol(*, paired=False):
    plan = {
        **task(),
        "model": MODEL,
        "runtime": "llama.cpp 0.9.0 build 12110 / cd959bae9, 16384 context, single slot",
        "weights": "unsloth/Qwen3.5-9B-GGUF@3885219b6810b007914f3a7950a8d1b469d598a5",
        "model_sha256": "03b74727a860a56338e042c4420bb3f04b2fec5734175f4cb9fa853daf52b7e8",
        "temperature": 0.0,
        "seed_number": 0,
        "generation_caps": {"target": 160, "optimizer": 2304},
    }
    if paired:
        plan.update(original_run=FIRST_DIGEST, analyst_format="single_pair_schema_v1")
    return plan


def analyst_schema(user_message):
    """Only constrain evidence already visible in the analyst's development batch."""

    def obj(**fields):
        return {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        }

    string = {"type": "string"}
    rejection = json.JSONDecoder().raw_decode(user_message)[0]["previous_rejection"]
    extra = {}
    if rejection:
        extra = {"adjustment": string, "addresses": {"type": "array", "items": string}}
    options = []
    for part in user_message.split("Development pair ")[1:]:
        pair, _ = json.JSONDecoder().raw_decode(part)
        options.append(
            obj(
                failure={"const": pair["failure"]},
                control={"const": pair["control"]},
                field={"enum": pair["wrong_fields"]} if pair["wrong_fields"] else string,
                difference=string,
                basis=string,
                effect=string,
                preserve=string,
                **extra,
            )
        )
    edit = obj(
        op={"enum": ["replace", "delete", "insert_after"]},
        target=string,
        content=string,
        diagnosis={"anyOf": options} if options else obj(),
    )
    edits = {"type": "array", "maxItems": 2 if options else 0, "items": edit}
    return obj(patch=obj(reasoning=string, edits=edits))


class PairedEditor(LLMClient):
    """Local decoding experiment. No target instructions or patch text are supplied."""

    async def chat(self, messages, **kwargs):
        if kwargs["tag"] == "skillopt_analyst":
            kwargs["response_format"] = {
                "type": "json_object",
                "schema": analyst_schema(messages[1]["content"]),
            }
            messages = [dict(m) for m in messages]
            messages[0]["content"] += (
                "\n每处只引用一个实际开发配对。failure、control 各填一个编号，field 只填该错例的一个错字段。"
                "区分同组两题的条件，确保引用的错例确实能被该改动修好。理由简短，最多两处，可以不改。"
            )
        return await super().chat(messages, **kwargs)


def save(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


class Audit:
    """Bind each receipt to the exact request. Only forward live calls to local llama.cpp."""

    model_config: ClassVar[dict] = {"model_name": MODEL, "api_base": API, "json_output": True}

    def __init__(self, plan, *, replay=None, directory=None):
        if (replay is None) == (directory is None):
            raise ValueError("Select either local generation or offline replay")
        self.replay, self.directory = replay, directory
        self.editor_factory = (
            PairedEditor if replay is not None and plan.get("analyst_format") else LLMClient
        )
        self.questions = {c["question"]: c["id"] for c in plan["cases"]}
        self.prefix = []
        if plan.get("original_run"):
            source = load(ARCHIVE)
            if digest(source) != plan["original_run"] or source["plan"] != protocol():
                raise ValueError("Original run changed")
            self.prefix = source["receipts"][: len(self.questions)]
            if replay is not None and replay[: len(self.questions)] != self.prefix:
                raise ValueError("Original answers changed")
        self.receipts = []
        self.run = None

    def client(self, role):
        cached = self.replay if self.replay is not None else self.prefix

        async def check(request):
            body = json.loads(request.content)
            messages = body["messages"]
            if str(request.url) != API + "/chat/completions" or body["model"] != MODEL:
                raise AssertionError("Unexpected model or endpoint")
            if [m["role"] for m in messages] != ["system", "user"]:
                raise AssertionError("Unexpected roles")
            case = None
            if role == "target":
                case = self.questions[messages[-1]["content"]]
            elif any(
                q in canonical(messages)
                for q, ident in self.questions.items()
                if ident.startswith("V")
            ):
                raise AssertionError("Validation input in editor")
            n = len(self.receipts)
            step = self.run.current_round
            # The original development rollout is made at the start of step one.
            if role == "target" and n < len(self.questions):
                step = 0
            expected = {"round": step, "role": role, "case": case, "request_sha256": digest(body)}
            request.extensions["receipt"] = expected
            request.extensions["started"] = time.monotonic()
            if (self.replay is not None or n < len(cached)) and (
                n >= len(cached) or not expected.items() <= cached[n].items()
            ):
                raise AssertionError(f"Request {n + 1} differs from archive")

        async def record(response):
            response.raise_for_status()
            await response.aread()
            obj = response.json()
            if obj["model"] != MODEL:
                raise AssertionError("Wrong server model")
            n = len(self.receipts)
            req = response.request
            choice, usage = obj["choices"][0], obj["usage"]
            elapsed = time.monotonic() - req.extensions["started"]
            row = {
                **req.extensions["receipt"],
                "input": usage["prompt_tokens"],
                "output": usage["completion_tokens"],
                "content": choice["message"]["content"],
                "finish": choice["finish_reason"],
                "elapsed_ms": (
                    cached[n]["elapsed_ms"] if n < len(cached) else round(elapsed * 1000)
                ),
            }
            if self.replay is None:
                save(self.directory / f"receipt-{n + 1:03}.json", row)
                if role == "optimizer" or (n + 1) % 6 == 0:
                    print(
                        f"call {n + 1}, step {row['round']}, {role}, tokens {row['input']} + {row['output']}",
                        flush=True,
                    )
            self.receipts.append(row)

        async def replay(request):
            row = cached[len(self.receipts)]
            return httpx.Response(
                200,
                request=request,
                json={
                    "model": MODEL,
                    "usage": {"prompt_tokens": row["input"], "completion_tokens": row["output"]},
                    "choices": [
                        {"message": {"content": row["content"]}, "finish_reason": row["finish"]}
                    ],
                },
            )

        class WithOriginal(httpx.AsyncHTTPTransport):
            async def handle_async_request(transport, request):
                if len(self.receipts) < len(cached):
                    return await replay(request)
                return await super().handle_async_request(request)

        return httpx.AsyncClient(
            event_hooks={"request": [check], "response": [record]},
            transport=httpx.MockTransport(replay) if self.replay is not None else WithOriginal(),
            trust_env=False,
            timeout=420,
            follow_redirects=False,
        )


async def search(db, factory, plan, audit, *, historical_replay, archived_evidence):
    """Pass the two fixed partitions directly to the site's official optimizer bridge."""
    runner = LoopRunner(factory)
    rows = [
        {"question": r["question"], "expected_answer": r["expected_answer"]} for r in plan["cases"]
    ]
    model_config = audit.model_config
    if model_config["model_name"] != plan["model"]:
        raise ValueError("Model does not match the plan")
    limits = plan["limits"]
    body = RunRequest(
        task_name=plan.get("task_name", "报销预审 · 多轮开发验证"),
        artifact_type="skill",
        prompt_content=plan["seed"],
        optimization_goal=plan["goal"],
        test_cases=rows,
        optimizer={
            "engine": "skillopt",
            "skillopt_profile": "legacy",
            "protected_text": plan["protected"],
            "max_target_calls": limits["max_target_calls"],
            "max_optimizer_calls": limits["max_optimizer_calls"],
        },
        grader={"kind": "json"},
        llm=model_config,
        test_llm=model_config,
        **{k: v for k, v in limits.items() if not k.endswith("_calls")},
    )
    queued = []
    created = create_search_run(body, queued.append, isolated_sessions=factory)
    if queued != [created.get("run_id")]:
        raise ValueError("Task rejected")
    run = audit.run = db.get(Run, queued[0])
    cases = sorted(runner._load_test_cases(db, run.task_id), key=lambda c: c.id)
    if [{"question": c.question, "expected_answer": c.expected_answer} for c in cases] != rows:
        raise ValueError("Case order or references changed")
    train = [c for c, r in zip(cases, plan["cases"], strict=True) if r["partition"] == "train"]
    validation = [
        c for c, r in zip(cases, plan["cases"], strict=True) if r["partition"] == "validation"
    ]
    config = runner._load_eval_config(run.run_config, "skill")
    definitions = runner._ensure_metric_definitions(db, run, config)
    budget = BudgetTracker(BudgetConfig(**limits))
    clients = {
        role: LLMConfig(
            **model_config,
            temperature=plan["temperature"] if role == "optimizer" else 0.0,
            max_tokens=cap,
            seed=plan["seed_number"],
        )
        for role, cap in plan["generation_caps"].items()
    }
    adapter = runner._create_adapter(run.task.project, clients["target"])
    editor = audit.editor_factory(clients["optimizer"])

    def no_retry(_):
        raise AssertionError("Retries disabled")

    for role, client in (("target", adapter.llm), ("optimizer", editor)):
        client._client = audit.client(role)
        client.before_retry = no_retry
    try:
        outcome = await run_skillopt(
            runner,
            db,
            run,
            body.optimizer,
            adapter,
            editor,
            runner._load_start_version(db, run),
            train,
            validation,
            config,
            definitions,
            budget,
            regression={
                "regression_threshold": 0.95,
                "metric_tolerances": {},
                "absolute_tolerances": {},
            },
            minimum_improvement=1e-6,
            require_usage=True,
            historical_replay=historical_replay,
            archived_evidence=archived_evidence,
            observe_second_round=plan.get("observe_second_round", False),
            official_gate=plan.get("official_gate", False),
            replay_reflection_seeds=plan.get("replay_reflection_seeds", ()),
        )
    finally:
        await adapter.close()
        await editor.close()
    if sum(budget.state.calls.values()) != len(audit.receipts) or budget.state.tokens_used != sum(
        r["input"] + r["output"] for r in audit.receipts
    ):
        raise ValueError("Usage mismatch")
    return {
        "trace": outcome.trace,
        "stop": run.stop_reason,
        "selected": outcome.selected.id if outcome.selected else None,
        "versions": {str(c.id): c.artifact_version.content for c in outcome.candidates},
    }


def compare(plan, result, receipts):
    """Report attempted and retained gains separately, including rejected rounds' cost."""
    labels = {i: c["id"] for i, c in enumerate(plan["cases"], 1)}
    scores = {}
    for batch in result["trace"]["batches"]:
        split = batch["partition"]
        correct = scores.setdefault(batch["candidate_id"], {}).setdefault(split, set())
        correct.update(
            labels[i] for i, value in zip(batch["case_ids"], batch["scores"], strict=True) if value
        )

    def usage(step):
        rows = [r for r in receipts if r["round"] == step]
        return {
            "calls": len(rows),
            "input": sum(r["input"] for r in rows),
            "output": sum(r["output"] for r in rows),
            "ms": sum(r["elapsed_ms"] for r in rows),
        }

    def delta(candidate, ref):
        return {
            s: {
                "fixed": sorted(scores[candidate][s] - scores[ref][s]),
                "regressed": sorted(scores[ref][s] - scores[candidate][s]),
            }
            for s in ("train", "validation")
        }

    def counts(candidate):
        return {s: len(correct) for s, correct in scores[candidate].items()}

    retained = first = None
    rows = [{"round": 0, "retained": counts(None), "usage": usage(0)}]
    for attempt in result["trace"]["attempts"]:
        if attempt["parent_candidate_id"] != retained:
            raise ValueError("Parent chain mismatch")
        candidate = attempt.get("candidate_id")
        row = {
            "round": attempt["round"],
            "decision": attempt["decision"],
            "parent_id": retained,
            "candidate_id": candidate,
            "usage": usage(attempt["round"]),
        }
        if candidate is not None and len(scores.get(candidate, {})) == 2:
            row.update(
                candidate=counts(candidate),
                versus_parent=delta(candidate, retained),
                versus_original=delta(candidate, None),
            )
        if attempt["decision"] == "accepted":
            retained = candidate
            if first is None:
                first = retained
        row.update(
            retained_id=retained,
            retained=counts(retained),
            versus_first_accepted=delta(retained, first) if first is not None else None,
        )
        rows.append(row)
    if retained != result["selected"]:
        raise ValueError("Final selection mismatch")
    return rows


async def conduct(plan, *, replay=None, directory=None, historical_replay=False):
    audit = Audit(plan, replay=replay, directory=directory)
    return await run_trial(plan, audit, historical_replay=historical_replay)


async def run_trial(plan, audit, *, historical_replay=False, archived_evidence=True):
    """Frozen benchmark protocols predate per-execution fail_reason and audit fields."""
    if historical_replay and audit.replay is None:
        raise ValueError("Historical patch rules are replay-only")
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        with factory() as db:
            result = await search(
                db,
                factory,
                plan,
                audit,
                historical_replay=historical_replay,
                archived_evidence=archived_evidence,
            )
        return {
            "plan": plan,
            "result": result,
            "receipts": audit.receipts,
            "rounds": compare(plan, result, audit.receipts),
        }
    finally:
        engine.dispose()


async def review(record):
    plan = protocol(paired="analyst_format" in record["plan"])
    if record["plan"] != plan:
        raise ValueError("Changed protocol")
    recovered = await conduct(
        plan,
        replay=record["receipts"],
        historical_replay=record["result"]["trace"]["review_protocol"] == "paired_patch_v1",
    )
    if digest(recovered) != digest(record):
        raise ValueError("Replay mismatch")
    return recovered["rounds"]


async def main(args):
    plan = protocol(paired=args.paired)
    archive, out = (PAIRED_ARCHIVE, PAIRED_OUT) if args.paired else (ARCHIVE, OUT)
    if args.review:
        print(json.dumps(await review(load(archive)), ensure_ascii=False, indent=2))
        return
    if not args.local:
        print("Local-only protocol", digest(plan), LIMITS)
        return
    if args.local != digest(plan) or archive.exists() or out.exists():
        raise ValueError("Wrong protocol or already attempted")
    out.mkdir(parents=True, exist_ok=False)
    save(out / "plan.json", plan)
    record = await conduct(plan, directory=out)
    save(out / "result.json", record)
    print(json.dumps(await review(record), ensure_ascii=False, indent=2))
    archive.parent.mkdir(parents=True, exist_ok=True)
    save(archive, record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--paired", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--local", metavar="PLAN_SHA256")
    asyncio.run(main(parser.parse_args()))
