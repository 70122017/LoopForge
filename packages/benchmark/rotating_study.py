"""Controlled four-step fixed vs shuffled SkillOpt training; mock unless explicitly pinned."""

import argparse
import asyncio
import logging
import tempfile
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.benchmark import paired_study as prior
from packages.benchmark import rotating_cases
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import ROOT, require, write

site = prior.site
OUT = ROOT / "benchmark_runs/rotating-skill-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-27/rotating-skill-01"


def batches():
    from skillopt.datasets.base import SplitDataLoader

    class Positions(SplitDataLoader):
        @property
        def train_items(self):
            return list(range(64))

    return [
        b.payload
        for b in Positions().plan_train_epoch(
            epoch=1, steps_per_epoch=4, accumulation=1, batch_size=16, seed=17
        )
    ]


def plan():
    return {
        **prior.plan(),
        "tasks": {n: rotating_cases.task(n) for n in ("rental", "airing")},
        "arms": {"A": "fixed 16", "B": "official SplitDataLoader 64, 16 per step"},
        "train": {"A": 16, "B": 64},
        "steps": 4,
        "editor": "official SAR + rewrite_from_suggestions + verify_suggestions, both arms",
        "schedule": batches(),
        "training_cap": [2200, 7000000],
        "test_cap": [160, 1500000],
        "max_calls": 9120,
        "max_micro": 31000000,
        "holdout": "all four complete, freeze original, first accepted and final (otherwise original), deduplicate, new 32 per task; never retry",
        "shared": "same 16 seed D and 12 V answers only. Independently generated revisions; trajectory IDs and reflection shuffle can differ.",
        "comparison": "first to final on holdout, whole and field regressions vs original, recurrence of fixed fields on accepted versions with follow-up. Also compare common development and fixed validation.",
    }


def training(task, a):
    # Put the original 16 development cases at the positions actually sampled
    # by the official first batch. Remaining 48 items stay in pool order.
    first = batches()[0]
    extras = iter(range(17, 65))
    slots = (
        [first.index(i) + 1 if i in first else next(extras) for i in range(64)]
        if a == "B"
        else range(1, 17)
    )
    keys = [f"D{i:02}" for i in slots] + [f"V{i:02}" for i in range(1, 13)]
    return {**task, "cases": {k: task["cases"][k] for k in keys}}


class Meter(prior.Meter):
    training_requests = 2200
    train_cap = 7000000
    test_requests = 160

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.train_count = 64 if self.arm == "B" else 16

        self.release = {
            list(self.p["cases"])[i]: s
            for s, b in enumerate(batches() if self.arm == "B" else [range(16)], 1)
            for i in b
        }

    def scope(self, data, role, allowed):
        idx = super().scope(data, role, allowed)
        if not self.frozen:
            if idx and idx.startswith("D"):
                require(self.release[idx] <= self.round, "future dev target")
            if role == "optimizer":
                text = "".join(m["content"] for m in data["messages"])
                require(
                    all(
                        c["question"] not in text
                        for k, c in self.p["cases"].items()
                        if k.startswith("D") and self.release[k] > self.round
                    ),
                    "future dev reflection",
                )
        return idx


async def train(
    m,
    key,
    *,
    gate_appendix=None,
    update_mode="rewrite_from_suggestions",
    repeat_mode="off",
    history=False,
    verify_suggestions=True,
):
    engine = create_engine("sqlite://")
    try:
        site.Base.metadata.create_all(engine)
        r = await site.search(
            sessionmaker(bind=engine),
            m,
            key,
            study=m,
            train_batch_size=16 if m.arm == "B" else None,
            skill_update_mode=update_mode,
            repeat_mode=repeat_mode,
            history_probes=history,
            skillopt_prompt_profile="official",
            verify_suggestions=verify_suggestions,
            skill_aware=True,
            **({"skill_aware_gate_appendix": gate_appendix} if gate_appendix is not None else {}),
            guide_edits=False,
            minibatch_size=8,
            epochs=1,
            slow_samples=0,
        )
    finally:
        engine.dispose()
    if getattr(m, "version", None) in ("v1", "v2"):
        r["trace"]["decision_evidence"] = "development_" + m.version
        r["shared_prefix"] = m.prefix
    if gate_appendix is not None and hasattr(m, "prefix"):
        r["shared_prefix"] = m.prefix
    r.update(receipts=m.rows, retries=m.retries, peak_uncached_micro_cny=m.used)
    write(m.directory / "search.json", r)
    return r


def check(n, a, r, *, update_mode="rewrite_from_suggestions", verify_suggestions=True):
    tr = r["trace"]
    require(
        tr.get("training_complete") and len(tr["attempts"]) == 4 and tr["upstream"]["steps"] == 4,
        f"{n}-{a}: incomplete {r['stop']}",
    )
    require(
        bool(tr.get("decision_evidence")) == verify_suggestions
        and tr["skill_aware"]
        and tr["selection"] == "skillopt.evaluate_gate:hard"
        and tr.get("skill_update_mode", "patch") == update_mode
        and tr["minibatch_size"] == 8
        and not tr.get("failure_only"),
        "wrong path",
    )
    require(("dataloader" in tr) == (a == "B"), "batch mode")
    if a == "B":
        require(
            [b["positions"] for b in tr["dataloader"]["batches"]] == batches(),
            "official plan drift",
        )
    require(
        len(r["receipts"]) + len(r["retries"]) <= 2200
        and sum(x["cost"] for x in r["receipts"]) == r["peak_uncached_micro_cny"] <= 7000000,
        "budget",
    )
    ids = [t["candidate_id"] for t in tr["attempts"] if t["decision"] == "accepted"]
    require((ids[-1] if ids else None) == r["retained"], "gate mismatch")
    return ids


async def execute(root, spec, key=None):
    require(plan() == spec, "plan drift")
    mode = "live" if key else "mock"
    key = key or "offline"
    root.mkdir(parents=True, exist_ok=False)
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(20)
    active = ContextVar("meter")

    def factory(*args, **kwargs):
        return prior.parallel_probes(active.get())(*args, **kwargs)

    frozen = {}

    async def business(n, t):
        owner = Meter(root / n / "B", training(t, "B"), "B", mode, slots)
        texts = {"original": t["seed"]}

        async def arm(a):
            m = owner
            if a == "A":
                await owner.ready.wait()
                require(len(owner.rows) >= 28 and all(owner.rows[:28]), "incomplete baseline")
                m = Meter(root / n / a, training(t, a), a, mode, slots, peer=owner)
            active.set(m)
            try:
                r = await train(m, key)
                ids = check(n, a, r)
                if ids:
                    texts[a + "-first"] = r["versions"][str(ids[0])]
                texts[a + "-final"] = r["versions"][str(ids[-1])] if ids else t["seed"]
                print(n, a, "done", ids, len(m.rows), m.used, flush=True)
            finally:
                if a == "B":
                    owner.ready.set()

        await site.drain(arm(a) for a in ("B", "A"))
        frozen[n] = texts

    with patch.object(prior.bridge, "ProposalTrials", factory):
        await site.drain(business(n, t) for n, t in spec["tasks"].items())
    await freeze_and_test(root, spec, key, mode, slots, frozen)


async def freeze_and_test(root, spec, key, mode, slots, frozen):
    require(not (root / "freeze.json").exists() and not any(root.glob("*/test")), "already frozen")
    require(
        len(frozen) == 2 and all("A-final" in t and "B-final" in t for t in frozen.values()),
        "freeze",
    )
    write(root / "freeze.json", frozen)
    print("All four frozen", digest(frozen), flush=True)

    async def test(n):
        m = Meter(root / n / "test", spec["tasks"][n], "test", mode, slots, frozen=frozen[n])
        result = await site.acceptance(m, key, size=32)
        require(len(m.rows) <= 160 and not m.retries and m.used <= 1500000, "test budget")
        write(m.directory / "test.json", result)
        print(n, "test done", len(m.rows), m.used, flush=True)

    await site.drain(test(n) for n in frozen)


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
            not OUT.exists() and args.live_plan_sha == digest(spec),
            "already started or protocol drift",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(execute(OUT, spec, key))
