"""Paired dynamic SkillOpt study. No provider traffic without a pinned live plan."""

import argparse
import asyncio
import json
import logging
import re
import tempfile
from contextlib import ExitStack
from contextvars import ContextVar
from pathlib import Path
from random import Random
from unittest.mock import patch

from packages.benchmark import rotating_cases as cases
from packages.benchmark import rotating_p0 as replay
from packages.benchmark import rotating_study as base
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import ROOT, require, write

OUT = ROOT / "benchmark_runs/retention-skill-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-27/retention-skill-01"
VERSIONS = ("v1", "v2")


def numbers(q):
    return tuple(map(int, re.findall(r"\d+", q)))


def task(n):
    old = cases.task(n)
    rows = {k: v for k, v in old["cases"].items() if not k.startswith("T")}
    if n == "airing":
        row = rows["D38"]
        require("欲播0日，授权区间1日至26日" in row["question"], "calendar drift")
        row["question"] = row["question"].replace(
            "欲播0日，授权区间1日至26日", "欲播1日，授权区间2日至26日"
        )
    seen = {
        tuple(sorted(numbers(v["question"])))
        for source in (old, cases.prior.task(n))
        for v in source["cases"].values()
    }
    rng = Random(2026122799)
    for i in range(32):
        while True:
            parts, ans = (cases.fleet if n == "rental" else cases.show)(i, True, rng)
            a, b = map(numbers, parts[:2])
            sig = tuple(sorted(a + b))
            if sig not in seen and (n == "rental" or min(a) >= 1 and max(a) <= 28):
                seen.add(sig)
                break
        if n == "rental":
            stock, repair, lock, dup, restored = a
            outstanding, need = b
            parts[:2] = [
                f"总库存{stock}台。外借锁住{lock}台，报修台账{repair}台，两表重复{dup}台，另有{restored}台只在报修表且已修复可用",
                f"客户这次要{need}台，另有在先订单共{outstanding}台待履约",
            ]
        else:
            start, end, day = a
            total, used, locked, dup, held = b
            parts[:2] = [
                f"计划本月{day}日播出，许可自本月{start}日至{end}日",
                f"已使用{used}次，授权总量{total}次。锁定{locked}次中，{dup}次也算在已用内，另有本申请预留{held}次",
            ]
        group = i // 4
        Random(800 + group).shuffle(parts)
        q = (
            ("履约调度" if n == "rental" else "播控申请")
            + ["交接单", "核对单", "复核单", "登记表"][group % 4]
            + "。"
            + "；".join(parts)
            + "。"
        )
        require(tuple(sorted(numbers(q))) == sig, "template drift")
        rows[f"T{i + 1:02}"] = {
            "question": q,
            "partition": "locked_test",
            "family_id": f"{n}-retention-{group}",
            "expected_answer": canonical(ans),
        }
    require(len(rows) == 108 and len({v["question"] for v in rows.values()}) == 108, "duplicate")
    if n == "airing":
        for k, v in rows.items():
            days = list(map(int, re.findall(r"(\d+)[日号]", v["question"])))
            require(len(days) == 3 and all(1 <= d <= 31 for d in days), f"calendar {k}")
    return {**old, "cases": rows}


def plan():
    return {
        **base.plan(),
        "tasks": {n: task(n) for n in ("rental", "airing")},
        "arms": {
            "v1": "development_v1 (historical wire inputs)",
            "v2": "development_v2 (three retention changes)",
        },
        "train": dict.fromkeys(VERSIONS, 64),
        "test_cap": [224, 1500000],
        "max_calls": 9248,
        "shared": "Per task, replay exact matching requests before the first formal rewrite, counted against both training caps.",
        "holdout": "After all four complete, freeze seed, first accepted if present, retained at step 2 and final per arm. Deduplicate, 32 new per business, no test retry.",
        "comparison": "Selected standalone repairs retained by the combined candidate, losses, accepted recurrence, first and end-of-step-2 to final gain on holdout.",
    }


class Meter(base.Meter):
    test_requests = 224

    def __init__(self, *args, version=None, leader=None, **kw):
        super().__init__(*args, **kw)
        self.version = version
        self.leader = leader
        self.fork = asyncio.Event()
        self.prefix = None
        self.label = self.directory.parent.name + "-" + (version or "test")

    def simulate(self, request, idx):
        i = len(self.rows) - 1
        if self.leader and i < self.leader.prefix:
            return base.prior.print_probe.response(request, self.leader.rows[i])
        return super().simulate(request, idx)

    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows)
        shared = bool(self.leader and i < self.leader.prefix)
        if shared:
            saved = self.leader.rows[i]
            require(
                saved["role"] == role
                and saved["request_sha256"] == digest(json.loads(request.content)),
                f"prefix drift {i + 1}",
            )

            async def send(req):
                return base.prior.print_probe.response(req, saved)

        result = await super().send(arm, role, allowed, request, send)
        self.rows[i]["shared"] = shared
        return result


def snapshots(
    task, version, run, *, update_mode="rewrite_from_suggestions", verify_suggestions=True
):
    ids = base.check(
        task.get("name", version),
        "B",
        run,
        update_mode=update_mode,
        verify_suggestions=verify_suggestions,
    )
    early = [a["candidate_id"] for a in run["trace"]["attempts"][:2] if a["decision"] == "accepted"]

    def text(seq):
        return run["versions"][str(seq[-1])] if seq else task["seed"]

    items = {version + "-r2": text(early), version + "-final": text(ids)}
    if ids:
        items[version + "-first"] = text(ids[:1])
    return items


async def execute(root, spec, key=None):
    require(spec == plan(), "plan drift")
    mode = "live" if key else "mock"
    key = key or "offline"
    root.mkdir(parents=True, exist_ok=False)
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(20)
    active = ContextVar("meter")
    frozen = {}

    def factory(*args, **kw):
        return base.prior.parallel_probes(active.get())(*args, **kw)

    def context(step, stage, sar, *, parent):
        m = active.get()
        if stage == "rewrite" and m.prefix is None:
            require(step["round"] == 1 and all(m.rows), "first formal rewrite unavailable")
            m.prefix = len(m.rows)
            m.fork.set()
            if m.leader:
                require(m.prefix == m.leader.prefix, "prefix length drift")
        if m.version == "v1":
            old = {k: v for k, v in step.items() if k != "repair_context"}
            old["decision_inputs"] = step.setdefault("decision_inputs", [])
            return replay.decision_context(old, stage, sar)
        return replay.decision_context(step, stage, sar, parent=parent)

    def feedback(review, current):
        fn = replay.legacy_feedback if active.get().version == "v1" else replay.render_feedback
        return fn(review, current)

    async def business(n, t):
        owner = Meter(root / n / "v1", base.training(t, "B"), "B", mode, slots, version="v1")
        texts = {"original": t["seed"]}

        async def arm(v):
            m = owner
            if v == "v2":
                await owner.fork.wait()
                require(owner.prefix is not None, "missing shared prefix")
                m = Meter(
                    root / n / v, base.training(t, "B"), "B", mode, slots, version=v, leader=owner
                )
            active.set(m)
            try:
                run = await base.train(m, key)
                require(m.prefix is not None, "no paired rewrite")
                texts.update(snapshots(t, v, run))
                print(n, v, "done", len(m.rows), m.used, flush=True)
            finally:
                m.fork.set()

        await base.site.drain(arm(v) for v in VERSIONS)
        frozen[n] = texts

    with ExitStack() as stack:
        for name, fn in (
            ("ProposalTrials", factory),
            ("decision_context", context),
            ("render_feedback", feedback),
        ):
            stack.enter_context(patch.object(replay.bridge, name, fn))
        await base.site.drain(business(n, t) for n, t in spec["tasks"].items())
    require(
        len(frozen) == 2 and all(all(v + "-final" in t for v in VERSIONS) for t in frozen.values()),
        "incomplete",
    )
    write(root / "freeze.json", frozen)
    print("Frozen", digest(frozen), flush=True)

    async def test(n):
        m = Meter(root / n / "test", spec["tasks"][n], "test", mode, slots, frozen=frozen[n])
        result = await base.site.acceptance(m, key, size=32)
        require(len(m.rows) <= 224 and not m.retries and m.used <= 1500000, "test budget")
        write(m.directory / "test.json", result)
        print(n, "test done", len(m.rows), m.used, flush=True)

    await base.site.drain(test(n) for n in frozen)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = plan()
    print("plan", digest(spec), flush=True)
    if not args.live_plan_sha:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(execute(Path(tmp) / "mock", spec))
    else:
        from dotenv import dotenv_values

        require(
            not OUT.exists() and args.live_plan_sha == digest(spec), "already started or plan drift"
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(execute(OUT, spec, key))
