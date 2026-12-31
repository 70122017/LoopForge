"""Replay the exact first four reflections, then test each proposal before Merge."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.benchmark import evidence_study as history
from packages.benchmark import rewrite_study, sar_study
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers import skillopt_bridge as bridge
from packages.optimizers.skillopt_probes import CHECK, GUIDANCE, MIX, TrialExecution, fingerprint

site = history.site
OUT = history.OUT.with_name("print-probe-01")
ARCHIVE = history.EVIDENCE.with_name(OUT.name)
ARM = "evidence_v1"
PREFIX = 44


def source():
    raw = json.loads(gzip.decompress((history.EVIDENCE / "receipts.json.gz").read_bytes()))
    full = raw["plan"]["tasks"]["print"]
    task = sar_study.training_task(full)
    old = raw["results"]["print"]["search"][ARM]
    forbidden = {
        fingerprint(c["question"])
        for c in full["cases"].values()
        if c["partition"] == "locked_test"
    }
    require(len(forbidden) == 40 and len(task["cases"]) == 40, "split drift")
    return task, old, forbidden


def protocol():
    task, old, forbidden = source()
    return {
        "arm": ARM,
        "archived_seed": 17,
        "seed": 19,
        "batch_seed": 20,
        "steps": 1,
        "minibatch_size": 8,
        "skill_aware": True,
        "skill_update_mode": history.MODE,
        "verify_suggestions": True,
        "mixed_case_count": 6,
        "model": site.MODEL,
        "endpoint": site.ENDPOINT,
        "skillopt": site.SKILLOPT_VERSION,
        "task_sha": digest(task),
        "excluded_sha": digest(sorted(forbidden)),
        "replay": digest(old["receipts"][:PREFIX]),
        "control": digest(old["receipts"][44:89]),
        "max_requests_with_retries": 600,
        "peak_micro": 3000000,
        "acceptance": False,
    }


def response(req, item):
    return httpx.Response(
        200,
        request=req,
        json={
            "model": item["model"],
            "usage": {
                "prompt_tokens": item["input"],
                "completion_tokens": item["output"],
                "prompt_cache_hit_tokens": item["cached"],
            },
            "choices": [{"finish_reason": "stop", "message": {"content": item["content"]}}],
        },
    )


class Trial(rewrite_study.Trial):
    arms: ClassVar = {ARM: True}
    rewrite_arms = (ARM,)

    def __init__(self, path, live, replay=None):
        task, old, self.forbidden = source()
        super().__init__(path, task, ARM, "live" if live else "mock", asyncio.Semaphore(10))
        self.seed = 19  # Same first batch seed (20) as shuffled six-step seed 17.
        self.prefix = old["receipts"][:PREFIX]
        self.replay_rows = replay
        self.mixed = {}
        self.probing = False
        self.limits.update(max_rounds=1, max_target_calls=40 + 560, max_optimizer_calls=4 + 38)
        self.cap = 3000000  # Conservative: the old prefix also occupies headroom.
        self.count = 0

    def scope(self, data, role, allowed):
        user = data["messages"][1]["content"]
        if role == "target" and user in self.mixed:
            require(self.probing, "mixed target outside trials")
            allowed = allowed | set(self.mixed)
        return super().scope(data, role, allowed)

    def simulate(self, request, idx):
        n = len(self.rows)
        if self.replay_rows is not None or n <= PREFIX:
            rows = self.prefix if n <= PREFIX else self.replay_rows
            return response(request, rows[n - 1])
        system = json.loads(request.content)["messages"][0]["content"]
        ref = self.p["cases"]["D01"]["expected_answer"]
        if system == MIX:
            data = {"cases": [{"sources": [1, 2], "question": "混编样例", "expected_answer": ref}]}
        elif system == CHECK:
            data = {"answers": [{"id": 1, "answer": ref}]}
        elif idx and idx.startswith("M"):
            data = {}
        else:
            return super().simulate(request, idx)
        return response(
            request,
            {
                "model": site.MODEL,
                "input": 10,
                "output": 5,
                "cached": 0,
                "content": json.dumps(data, ensure_ascii=False),
            },
        )

    async def send(self, arm, role, allowed, request, send):
        n = len(self.rows)
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        if n < PREFIX or self.replay_rows is not None:
            row = (self.prefix if n < PREFIX else self.replay_rows)[n]
            require(digest(data) == row["request_sha256"], f"request drift at {n + 1}")

            async def send(req):
                return response(req, row)

        if n < PREFIX:
            stage = "replayed"
        elif role == "target":
            stage = "probe" if self.probing else "candidate"
        elif system in (MIX, CHECK):
            stage = "mix" if system == MIX else "check"
        elif GUIDANCE in user:
            stage = "merge"
        elif "## Selected Revise Suggestions" in user and self.count < 16:
            stage = "trial_rewrite"
            self.count += 1
        else:
            stage = "official"
        result = await super().send(arm, role, allowed, request, send)
        self.rows[n]["phase"] = stage
        if role == "optimizer" and n >= PREFIX:
            print(n + 1, stage, self.count, flush=True)
        return result


class ArchivedTrials(TrialExecution):
    """Pin the pre-field prompt and trace for exact historical request replay."""

    def merge_context(self, stage, system):
        self.record.setdefault("sent_to", []).append(stage)
        return archived_context(self.record["trials"], system)


def archived_context(trials, system):
    side = next((s for s in ("failure", "success") if f"from {s.upper()} analysis" in system), None)
    table = []
    for row in trials:
        if side and side not in row["sources"]:
            continue
        entry = {"proposal": row["proposal"], "status": row["status"]}
        for group in ("development", "mixed_provisional"):
            if group in row:
                stats = row[group]
                entry[group] = {k: len(v) if isinstance(v, list) else v for k, v in stats.items()}
                for field in ("lost_checks", "restored_checks"):
                    entry[group][field + "_by_name"] = dict(
                        Counter(check for _, check in stats[field])
                    )
        table.append(entry)
    return GUIDANCE + "\n" + json.dumps(table, ensure_ascii=False)


def parallel_trials(meter):
    # Isolated benchmark process only. Keep the real adapter, tracker and case order.
    class Batched(ArchivedTrials):
        # This frozen experiment predates post-Merge trials and field diagnostics.
        decision_evidence = False

        async def generate(self):
            await super().generate()
            meter.mixed = {c.question: c.key for c in self.mixed}
            require(not meter.mixed.keys() & meter.qid.keys(), "duplicate question")
            meter.qid.update(meter.mixed)
            print("mixed", len(self.mixed), self.trace["rejections"], flush=True)

        async def answer(self, content, cases):
            self.budget.require_batch(targets=len(cases))

            def payload(c):
                return {**site.post(content, c.question), "temperature": 0.0}

            async def execute(c):
                return (await super(Batched, self).answer(content, [c]))[0]

            meter.probing = True
            try:
                return await meter.target_batch(cases, payload, execute, 10)
            finally:
                meter.probing = False

    return Batched


async def search(meter, key):
    """Use the same isolated site, official trainer and adapters for continuations."""
    engine = create_engine("sqlite://")
    try:
        site.Base.metadata.create_all(engine)
        with patch.object(bridge, "ProposalTrials", parallel_trials(meter)):
            result = await site.search(
                sessionmaker(bind=engine),
                meter,
                key or "offline",
                study=meter,
                skill_update_mode=history.MODE,
                skillopt_prompt_profile=ARM,
                verify_suggestions=True,
                mixed_case_count=6,
                reserved_fingerprints=meter.forbidden,
                guide_edits=False,
                epochs=1,
                slow_samples=0,
                skill_aware=True,
                minibatch_size=8,
                report_protection=meter.p["protection_audit"],
            )
    finally:
        engine.dispose()
    return result


async def run(path, key=None, replay=None):
    start = time.monotonic()
    meter = Trial(path, bool(key), replay)
    result = await search(meter, key)
    result.update(
        receipts=meter.rows, retries=meter.retries, seconds=round(time.monotonic() - start, 2)
    )
    write(path / "search.json", result)
    print(result["stop"], result["retained"], len(meter.rows) - PREFIX, flush=True)
    require(
        sum(x["cost"] for x in meter.rows) == meter.used
        and meter.used <= meter.cap
        and len(meter.rows) - PREFIX + len(meter.retries) <= 600,
        "ledger mismatch",
    )
    tr = result["trace"]
    require(
        tr["selection"] == "skillopt.evaluate_gate:hard" and len(tr["attempts"]) == 1, "wrong gate"
    )
    v = tr["attempts"][0]["verification"]
    require(
        v["complete"] and v["proposed"] == 16 and "merged" in v and "merge" in v["sent_to"],
        "incomplete evidence",
    )
    return result


def main():
    parser = argparse.ArgumentParser()
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--live", metavar="PLAN_SHA256")
    choice.add_argument("--review", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    site.check_skillopt()
    spec = protocol()
    print("plan", digest(spec), flush=True)
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(spec) and not OUT.exists() and not ARCHIVE.exists(),
            "plan or repeat",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")), "missing key"
        )
        OUT.mkdir(mode=0o700, parents=True)
        write(OUT / "plan.json", spec)
        asyncio.run(run(OUT / "training", key))
        return
    with tempfile.TemporaryDirectory() as tmp:
        if args.review:
            record = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
            require(record["plan"] == spec, "plan mismatch")
            original = record["result"]
        else:
            original = asyncio.run(run(Path(tmp) / "mock"))
        replay = asyncio.run(run(Path(tmp) / "replay", replay=original["receipts"]))
        require(
            replay["versions"] == original["versions"]
            and replay["retained"] == original["retained"]
            and len(replay["receipts"]) == len(original["receipts"])
            and replay["trace"]["attempts"][0]["verification"]
            == original["trace"]["attempts"][0]["verification"],
            "replay drift",
        )


if __name__ == "__main__":
    main()
