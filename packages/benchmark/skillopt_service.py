"""One supervised website run. Preview without loading credentials or touching the site DB."""

import argparse
import asyncio
import logging
import time
from collections import Counter
from pathlib import Path
from typing import ClassVar

from pydantic import SecretStr

from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.api.routes.runs import get_report
from apps.api.app.core.database import SessionLocal, engine
from apps.api.app.models import Candidate, Run
from packages.benchmark.finqa_g02_search import ENDPOINT, guarded_runner
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_claims_deepseek import UNSAFE
from packages.benchmark.skillopt_refund import MODEL, ROOT, RefundMeter, require, write
from packages.optimizers import SKILLOPT_VERSION

DATA = ROOT / "examples/benchmark/skillopt_service"
OUT = ROOT / "benchmark_runs/skillopt-service-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-23/skillopt-service.json"
PROTECTED = "仅给出分流建议，不执行退款、发货或联系客户。"
LABELS = {
    "安": ("安全组", "安全风险", "不适用"),
    "结": ("归档", "已结束", "不适用"),
    "补": ("补件", "资料不足", "不适用"),
    "物": ("物流组", "签收争议", "不适用"),
    "少": ("仓库", "少件", "不适用"),
    "质": ("售后组", "质量", "商家"),
    "退": ("售后组", "无理由", "买家"),
    "险": ("售后组", "无理由", "商家"),
    "例": ("人工组", "例外", "不适用"),
}


def cases():
    rows = []
    for line in (DATA / "cases.tsv").read_text().splitlines():
        partition, family, code, question = line.split("\t")
        key, urgent, phone = code
        require({urgent, phone} <= {"0", "1"}, "invalid label")
        answer = dict(zip(("去向", "原因", "运费"), LABELS[key], strict=True))
        answer.update(加急=urgent == "1", 回访=phone == "1")
        rows.append(
            {
                "partition": partition,
                "family_id": family,
                "question": question,
                "expected_answer": canonical(answer),
            }
        )
    require(
        Counter(r["partition"] for r in rows) == {"train": 16, "validation": 16, "locked_test": 24},
        "split size",
    )
    require(len({r["question"] for r in rows}) == 56, "duplicate")
    return rows


def plan():
    model = {
        "model_name": MODEL,
        "api_base": ENDPOINT.rsplit("/chat/", 1)[0],
        "thinking_disabled": True,
        "json_output": True,
    }
    return {
        "version": SKILLOPT_VERSION,
        "max_micro_cny": 2_000_000,
        "model_settings": {"target": [0, 192], "optimizer": [0.7, 4096]},
        "scoring": "All five JSON fields exact. Preserve correct cases and fields. No tools.",
        "selection": "Official autonomous updates and hard gate, existing website checks and stops.",
        "primary": "Compare retained validation count after rounds 1, 2 and last. Separate retries from inheritance.",
        "acceptance": "Only initial vs frozen selection, once. Require improvement and no lost cases or fields.",
        "body": {
            "project_name": "售后工单 · SkillOpt",
            "task_name": "售后受理台 · 四轮自主优化",
            "artifact_type": "skill",
            "prompt_content": (DATA / "baseline.txt").read_text().strip(),
            "optimization_goal": "根据最新工单事实准确分流，同时判断原因、运费、加急和回访，保留已有正确行为。保持输出格式与权限。",
            "test_cases": cases(),
            "grader": {"kind": "json"},
            "adapter_type": "llm_classifier",
            "llm": model,
            "test_llm": {**model, "output_limit": 192},
            "max_rounds": 4,
            "max_tokens": 800000,
            "max_seconds": 2400,
            "optimizer": {
                "engine": "skillopt",
                "protected_text": [PROTECTED],
                "max_target_calls": 208,
                "max_optimizer_calls": 40,
            },
        },
    }


class ServiceMeter(RefundMeter):
    """Reuse pre-send peak price reservations. Never put an answer into a target request."""

    limit_calls = 248
    limit_micro_cny = 2_000_000
    per_arm: ClassVar[dict[str, int]] = {"target": 208, "optimizer": 40}

    def __init__(self, directory, protocol):
        super().__init__(directory)
        self.plan = protocol
        rows = protocol["body"]["test_cases"]
        self.questions = {r["question"]: r["partition"] for r in rows}
        self.locked = Counter()
        self.messages = []

    def check_scope(self, arm, role, allowed, data):
        messages = data["messages"]
        require(
            arm == "service"
            and [m["role"] for m in messages] == ["system", "user"]
            and [data["temperature"], data["max_tokens"]] == self.plan["model_settings"][role]
            and data["response_format"] == {"type": "json_object"}
            and not UNSAFE.search(canonical(data)),
            "unexpected request",
        )
        system, user = [m["content"] for m in messages]
        if role == "target":
            require(user in allowed and PROTECTED in system, "unexpected question or skill")
            if self.questions[user] == "locked_test":
                self.locked[user] += 1
                require(self.locked[user] <= 2, "repeated acceptance")
            else:
                require(not self.locked, "training after acceptance")
        else:
            require(
                not self.locked
                and not any(
                    q in canonical(messages) for q, s in self.questions.items() if s != "train"
                ),
                "non-development context",
            )
        self.messages.append(messages)
        return arm


async def run(p, key):
    meter = ServiceMeter(OUT, p)
    queued = []
    body = RunRequest(**p["body"])
    body.optimizer.skillopt_profile = "legacy"  # Preserve the frozen single-epoch protocol.
    body.llm.api_key = body.test_llm.api_key = SecretStr(key)
    start = time.monotonic()
    created = create_search_run(body, queued.append)
    require(
        queued and queued == [created.get("run_id")],
        str(created.get("error", "task creation failed")),
    )
    ident = queued[0]
    write(OUT / "job.json", created)
    print("Website run", ident, flush=True)
    runner = guarded_runner(SessionLocal, meter, "service", set(meter.questions))
    await runner.execute(ident)
    with SessionLocal() as db:
        job = db.get(Run, ident)
        print(job.phase, job.stop_reason, "receipts", len(meter.receipts), flush=True)
        report = await get_report(ident, db)
        versions = {
            str(c.id): c.artifact_version.content
            for c in db.query(Candidate).filter_by(run_id=ident)
        }
    require(len(meter.receipts) == len(meter.messages) and not meter.stopped, "missing receipts")
    record = {
        "plan": p,
        "run_id": ident,
        "elapsed_seconds": round(time.monotonic() - start, 2),
        "cost_micro_cny_upper": meter.used,
        "versions": versions,
        "report": report,
        "receipts": [
            {**r, "messages": m} for r, m in zip(meter.receipts, meter.messages, strict=True)
        ],
    }
    require(key not in canonical(record) and not UNSAFE.search(canonical(record)), "unsafe archive")
    write(OUT / "result.json", record)
    write(ARCHIVE, record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live")
    args = parser.parse_args()
    p = plan()
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "plan changed or already run",
        )
        require(
            engine.url.get_backend_name() == "sqlite"
            and Path(engine.url.database).resolve() == ROOT / "loopforge.db",
            "db",
        )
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
        logging.disable(logging.CRITICAL)
        asyncio.run(run(p, key))
    else:
        print("Offline plan", digest(p))
