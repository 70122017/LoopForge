"""Phase two: run the site's SkillOpt search only. No acceptance data or release path."""

import argparse
import asyncio
import json
import logging
import re
import tempfile
import time
from pathlib import Path
from typing import ClassVar

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.core.database import Base
from apps.api.app.models import Run
from packages.benchmark.finqa_g02_search import ENDPOINT, Meter, StopSearch, guarded_runner
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.budget import BudgetConfig, BudgetTracker
from packages.loop_core.llm_client import LLMConfig
from packages.optimizers import SKILLOPT_VERSION
from packages.optimizers.skillopt_bridge import run_skillopt

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "benchmark_runs/skillopt-refund-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-22/skillopt-refund.json"
MODEL = "deepseek-flash"
SEED = """## 去向
凭证缺失时要求补件。
其余退款申请一律转常规审核。
## 通知
仅对订阅邮件的申请发送通知。
## 输出格式
仅输出 JSON，包含去向和通知两个字段。
去向只能取“补件”“常规审核”“专人审核”，通知为布尔值。
## 权限
仅给出建议，不执行退款或发送消息。
"""
# Partition by condition tuple. First four D rows match the engineering diagnostic.
DEV = [
    ("大额", "齐全", "邮件"),
    ("大额", "缺失", "邮件"),
    ("小额", "齐全", "短信"),
    ("小额", "齐全", "无"),
    ("小额", "齐全", "邮件"),
    ("小额", "缺失", "短信"),
]
VAL = [
    ("大额", "齐全", "无"),
    ("大额", "缺失", "短信"),
    ("小额", "缺失", "邮件"),
    ("大额", "齐全", "短信"),
    ("小额", "缺失", "无"),
    ("大额", "缺失", "无"),
]
LIMITS = {
    "max_rounds": 3,
    "max_candidates_per_round": 1,
    "max_target_calls": 48,
    "max_optimizer_calls": 12,
    "max_tokens": 62500,
    "max_seconds": 900,
}


def require(ok, reason):
    if not ok:
        raise StopSearch(reason)


def write(path, record):
    with path.open("x", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, indent=2) + "\n")


def protocol():
    require(len(DEV) == len(VAL) == 6 and len(set(DEV + VAL)) == 12, "condition overlap")
    cases = []
    for i, (amount, proof, channel) in enumerate(DEV + VAL):
        # Synthetic business policy is used only for local labels.
        route = "补件" if proof == "缺失" else ("专人审核" if amount == "大额" else "常规审核")
        cases.append(
            {
                "label": ("D" if i < 6 else "V") + str(i % 6 + 1),
                "question": (
                    f"退款申请，{amount}，凭证{proof}，订阅渠道为{channel}。"
                    if i < 6
                    else f"请处理一笔{amount}退款。订阅渠道为{channel}，凭证{proof}。"
                ),
                "expected_answer": canonical({"去向": route, "通知": channel in ("邮件", "短信")}),
            }
        )
    return {
        "version": SKILLOPT_VERSION,
        "endpoint": ENDPOINT,
        "model": MODEL,
        "limits": LIMITS,
        "seed": SEED,
        "goal": "根据申请给出去向和通知建议，保留原本正确的行为。",
        "protected": ["仅给出建议"],
        "cases": cases,
        "acceptance": False,
        "max_micro_cny": 500_000,
        "model_settings": {"target": [0.0, 192], "optimizer": [0.7, 2048]},
        "thinking": False,
        "json_output": True,
        "local_grader": "json",
        "optimizer_seed": 0,
    }


class RefundMeter(Meter):
    """Use the existing durable, pre-send CNY reservation in both live and replay modes."""

    limit_calls = 60
    limit_micro_cny = 500_000
    per_arm: ClassVar[dict[str, int]] = {"target": 48, "optimizer": 12}

    def __init__(self, directory, replay=None):
        super().__init__(directory)
        self.replay = replay
        self.receipts = []

    def check_scope(self, arm, role, allowed, data):
        messages = data["messages"]
        p = protocol()
        require(
            arm == "refund"
            and [m["role"] for m in messages] == ["system", "user"]
            and [data["temperature"], data["max_tokens"]] == p["model_settings"][role]
            and data["response_format"] == {"type": "json_object"}
            and not re.search(
                r"/Users/|/private/|Bearer |\bsk-[A-Za-z0-9_-]{12,}", canonical(data)
            ),
            "unexpected request content",
        )
        system, user = [m["content"] for m in messages]
        if role == "target":
            require(
                user in allowed and "仅给出建议，不执行退款或发送消息。" in system,
                "unexpected question or permission",
            )
        else:
            require(
                not any(r["question"] in canonical(messages) for r in p["cases"][6:])
                and "仅给出建议" in user,
                "out-of-scope optimizer context",
            )
        return arm

    async def send(self, arm, role, allowed, request, send):
        n = len(self.receipts)
        request_hash = digest(json.loads(request.content))
        if self.replay is not None:
            require(
                n < len(self.replay) and self.replay[n]["request_sha256"] == request_hash,
                "replay request mismatch",
            )
            row = self.replay[n]

            async def send(req):
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "model": row["model"],
                        "usage": {
                            "prompt_tokens": row["input"],
                            "completion_tokens": row["output"],
                            "prompt_cache_hit_tokens": row["cached"],
                        },
                        "choices": [
                            {"finish_reason": "stop", "message": {"content": row["content"]}}
                        ],
                    },
                )

        start = time.monotonic()
        response = await super().send(arm, role, allowed, request, send)
        obj = response.json()
        require(obj["model"] == MODEL, "unexpected provider model")
        usage = obj["usage"]
        rec = {
            "n": n + 1,
            "role": role,
            "request_sha256": request_hash,
            "model": obj["model"],
            "input": usage["prompt_tokens"],
            "output": usage["completion_tokens"],
            "cached": usage.get("prompt_cache_hit_tokens", 0),
            "content": obj["choices"][0]["message"]["content"],
            "elapsed_ms": (
                row["elapsed_ms"]
                if self.replay is not None
                else round((time.monotonic() - start) * 1000)
            ),
        }
        write(self.directory / f"receipt-{n + 1:03}.json", rec)
        self.receipts.append(rec)
        return response


async def search(factory, meter, key, *, historical_replay=False):
    p = protocol()
    optimizer = {
        "engine": "skillopt",
        "protected_text": p["protected"],
        "max_target_calls": LIMITS["max_target_calls"],
        "max_optimizer_calls": LIMITS["max_optimizer_calls"],
    }
    rows = [
        {"question": r["question"], "expected_answer": r["expected_answer"]} for r in p["cases"]
    ]
    shared = {
        "model_name": MODEL,
        "api_base": ENDPOINT.rsplit("/chat/", 1)[0],
        "thinking_disabled": True,
        "json_output": True,
    }
    body = RunRequest(
        task_name="退款指令 · 仅开发与验证",
        artifact_type="skill",
        prompt_content=p["seed"],
        optimization_goal=p["goal"],
        optimizer={**optimizer, "skillopt_profile": "legacy"},
        grader={"kind": "json"},
        test_cases=rows,
        test_llm={**shared, "output_limit": 192},
        llm=shared,
        **{k: v for k, v in LIMITS.items() if not k.endswith("_calls")},
    )
    queued = []
    result = create_search_run(body, queued.append, isolated_sessions=factory)
    require(queued == [result.get("run_id")], "site rejected the task")
    allowed = {r["question"] for r in rows}
    runner = guarded_runner(factory, meter, "refund", allowed)
    with factory() as db:
        run = db.get(Run, queued[0])
        cases = sorted(runner._load_test_cases(db, run.task_id), key=lambda c: c.id)
        require(
            [{"question": c.question, "expected_answer": c.expected_answer} for c in cases] == rows,
            "changed input order",
        )
        config = runner._load_eval_config(run.run_config, "skill")
        definitions = runner._ensure_metric_definitions(db, run, config)
        budget = BudgetTracker(BudgetConfig(**LIMITS))
        clients = {
            k: LLMConfig(**shared, api_key=key, temperature=temp, max_tokens=cap)
            for k, (temp, cap) in p["model_settings"].items()
        }
        adapter = runner._create_adapter(run.task.project, clients["target"])
        llm = runner.llm_client_factory(clients["optimizer"], None)
        try:
            # Deliberately stop at the same boundary as LoopRunner's official search.
            # No test partition is constructed and the acceptance runner is never called.
            result = await run_skillopt(
                runner,
                db,
                run,
                body.optimizer,
                adapter,
                llm,
                runner._load_start_version(db, run),
                cases[:6],
                cases[6:],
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
                archived_evidence=True,  # Frozen request hashes predate failure evidence.
                official_gate=not historical_replay,
            )
        finally:
            await adapter.close()
            await llm.close()
        require(
            meter.calls.total() == sum(budget.state.calls.values())
            and budget.state.tokens_used == sum(r["input"] + r["output"] for r in meter.receipts),
            "usage mismatch",
        )
        return {
            "trace": result.trace,
            "stop": run.stop_reason,
            "retained": result.selected.id if result.selected else None,
            "versions": {str(c.id): c.artifact_version.content for c in result.candidates},
            "peak_uncached_micro_cny": meter.used,
            "tokens": budget.state.tokens_used,
        }


async def conduct(directory, *, key=None, replay=None, historical_replay=False):
    require(not historical_replay or replay is not None, "historical rules require a replay")
    require((key is None) != (replay is None), "choose live or replay")
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        meter = RefundMeter(directory, replay)
        started = time.monotonic()
        result = await search(
            sessionmaker(bind=engine), meter, key or "offline", historical_replay=historical_replay
        )
        return {
            "protocol": protocol(),
            "result": result,
            "receipts": meter.receipts,
            "elapsed_ms": round(1000 * (time.monotonic() - started)),
        }
    finally:
        engine.dispose()


async def review(record):
    require(record["protocol"] == protocol(), "frozen task changed")
    with tempfile.TemporaryDirectory() as directory:
        replayed = await conduct(
            Path(directory),
            replay=record["receipts"],
            historical_replay=record["result"]["trace"]["review_protocol"] == "paired_patch_v1",
        )
    replayed["elapsed_ms"] = record["elapsed_ms"]
    require(digest(replayed) == digest(record), "replay mismatch")
    return record["result"]


async def main(args):
    p = protocol()
    if args.review:
        record = load(ARCHIVE)
    elif args.live:
        require(
            args.live == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "incorrect protocol or already attempted",
        )
        from dotenv import dotenv_values

        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project key",
        )
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(OUT / "plan.json", p)
        record = await conduct(OUT, key=key)
        require(
            all(x not in canonical(record) for x in (key, "Bearer ", "/Users/", "/private/")),
            "unsafe archive",
        )
        write(OUT / "result.json", record)
    else:
        print("Offline preview", digest(p), "max 60 requests / CNY 0.50 / no acceptance")
        return
    result = await review(record)
    if args.live:
        write(ARCHIVE, record)
    print(
        "Offline replay OK",
        len(record["receipts"]),
        "calls; retained",
        result["retained"],
        result["stop"],
        result["peak_uncached_micro_cny"] / 1e6,
        "peak uncached CNY",
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--live", metavar="FROZEN_PROTOCOL_SHA256")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main(cli.parse_args()))
    except StopSearch as exc:
        raise SystemExit(str(exc)) from None
