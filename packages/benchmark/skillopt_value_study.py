"""Four dynamic rounds of direct editing vs the unchanged V3 enhanced path."""

import argparse
import asyncio
import json
import logging
import tempfile
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from packages.benchmark import paired_study as paired
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.benchmark.skillopt_v1_study import archive
from packages.benchmark.skillopt_v3_study import V3Study
from packages.benchmark.skillopt_versions import joint

OUT = ROOT / "benchmark_runs/skillopt-value-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skillopt-value-01"
ARMS = ("enhanced", "direct")
base = joint.base
review = joint.review
site = base.site


class Study:
    VERSIONS = ARMS

    def __init__(self, mock=False):
        self.mock = mock
        self.v3 = V3Study("v3")

    def plan(self):
        spec = self.v3.plan()
        spec.update(
            mode="value-mock" if self.mock else "value",
            tasks={name: joint.task(name, variant=3 if self.mock else 7) for name in spec["tasks"]},
            arms={"enhanced": self.v3.options("change"), "direct": {"editor": paired.EDITOR}},
            train=dict.fromkeys(ARMS, 64),
            editor={"enhanced": self.v3.editor, "direct": "direct full revision"},
            comparison="V3 enhanced vs DeepSeek direct, four equal-cap rounds, identical release schedule and hard gate",
            shared="Only the 12 seed validation and first 16 seed development answers. Logical charges to both.",
        )
        return spec

    def assess(self, record):
        from packages.benchmark.skillopt_value_review import assess

        return assess(self, record)


class ThreeWay(Study):
    VERSIONS = (*ARMS, "official")

    def plan(self):
        spec = super().plan()
        spec.update(
            mode="three-mock" if self.mock else "three",
            tasks={n: joint.task(n, variant=3 if self.mock else 8) for n in spec["tasks"]},
            train=dict.fromkeys(self.VERSIONS, 64),
            comparison="DeepSeek direct, official SkillOpt and V3 enhanced, four equal-cap rounds",
            shared="Within each business, 12 validation and 16 initial development answers charged to each path.",
            test_cap=[320, 2000000],
            max_calls=13840,
            max_micro=46000000,
        )
        spec["arms"]["official"] = {
            **self.v3.options("control"),
            "repeat_mode": "off",
            "verify_suggestions": False,
        }
        spec["editor"]["official"] = self.v3.editor
        return spec


class OfficialMeter(base.Meter):
    prefix = 28

    def scope(self, data, role, allowed):
        idx = super().scope(data, role, allowed)
        if role == "optimizer":
            text = data["messages"][1]["content"]
            require(
                not any(
                    s in text
                    for s in (
                        "Current working development results (D1",
                        '"repeated_development":',
                        '"earlier_development":',
                        '"never_fixed_by_raw_trials":',
                        '"raw_trial_numbers_by_field_and_case":',
                        '"rechecked_previous_changes":',
                    )
                ),
                "custom context in official path",
            )
        return idx


def gate(current, draft, parent, child, best, step):
    from skillopt.evaluation.gate import evaluate_gate

    before = paired.cash_direct.count(parent, "V") / 12
    after = paired.cash_direct.count(child, "V") / 12
    return evaluate_gate(
        draft, after, current, before, current, before, best or 0, step, metric="hard"
    )


def program(task, *, matched=False):
    """Yield requests in the same order for live training and offline reconstruction."""
    seed = task["seed"]
    cases = task["cases"]
    dev = []
    validation = [k for k in cases if k.startswith("V")]
    pool = list(cases)
    initial = yield ("shared", 0, seed, validation + [pool[i] for i in base.batches()[0]])
    cache = {seed: paired.grade(task, initial)}
    history = []
    versions = {}
    best = None
    previous = {}
    for step, batch in enumerate(base.batches(), 1):
        dev.extend(pool[i] for i in batch)
        parent_text = versions.get(str(best), seed)
        parent = cache[parent_text]
        new = [k for k in dev if k not in parent]
        if new:
            parent.update(paired.grade(task, (yield ("target", step, parent_text, new))))
        if matched:
            # Reflect on this DataLoader batch only. Keep cumulative scores for regression reports.
            current = {pool[i]: parent[pool[i]] for i in batch}
            evidence = paired.cash_direct.feedback(task, seed, parent_text, current, history, {})
        else:
            evidence = paired.cash_direct.feedback(
                task, seed, parent_text, parent, history, previous
            )
        reply = yield ("optimizer", step, paired.EDITOR, evidence)
        obj = json.loads(reply)
        draft = obj["prompt"].strip()
        require(draft and not site.UNSAFE.search(draft), "invalid direct draft")
        versions[str(step)] = draft
        child = cache.setdefault(draft, {})
        fresh = [k for k in dev + validation if k not in child]
        if fresh:
            child.update(paired.grade(task, (yield ("target", step, draft, fresh))))
        require(set(parent) == set(child) == set(dev + validation), "incomplete batch")
        result = gate(parent_text, draft, parent, child, best, step)
        diff = site.changes(parent, child, size=len(child))
        history.append(
            {
                "round": step,
                "parent": best,
                "decision": result.action,
                "reasoning": obj.get("reasoning", ""),
                "vs_parent": {"fixed": diff["fixed"], "lost": diff["regressed"]},
                "validation": paired.cash_direct.count(child, "V"),
                "retained": result.best_step or None,
                "draft_changed": draft != parent_text,
                "dev_seen": len(dev),
            }
        )
        best = result.best_step or None
        previous = dict(child)
    yield ("done", {"steps": history, "versions": versions, "retained": best})


def fingerprint(task, role, system, user):
    body = site.post(system, user)
    body["temperature"], body["max_tokens"] = task["settings"][role]
    return digest(body)


def reconstruct(task, run, *, matched=False):
    it = iter(run["receipts"])
    gen = program(task, matched=matched)
    request = next(gen)
    while request[0] != "done":
        role, step, system, jobs = request
        if role == "optimizer":
            row = next(it)
            require(
                row["role"] == role
                and row["step"] == step
                and row["request_sha256"] == fingerprint(task, role, system, jobs),
                "direct feedback drift",
            )
            response = row["content"]
        else:
            response = []
            for k in jobs:
                row = next(it)
                require(
                    row["role"] == "target"
                    and row["case"] == k
                    and row["system_sha"] == digest(system)
                    and not row["probe"],
                    "wrong direct target",
                )
                if role != "shared":
                    require(
                        row["step"] == step
                        and row["request_sha256"]
                        == fingerprint(task, role, system, task["cases"][k]["question"]),
                        "target drift",
                    )
                response.append(row)
        request = gen.send(response)
    require(
        next(it, None) is None and all(run[k] == v for k, v in request[1].items()),
        "direct trace drift",
    )
    return request[1]


def direct_texts(task, run, *, matched=False):
    r = reconstruct(task, run, matched=matched)

    def text(i):
        return r["versions"].get(str(i), task["seed"])

    out = {"direct-r2": text(r["steps"][1]["retained"]), "direct-final": text(r["retained"])}
    first = next((s["retained"] for s in r["steps"] if s["retained"]), None)
    if first:
        out["direct-first"] = text(first)
    return out


async def direct(m, key, owner, *, matched=False):
    await owner.ready.wait()
    require(len(owner.rows) >= 28 and all(owner.rows[:28]), "missing seed")
    m.run = SimpleNamespace(current_round=0)
    m.rows = [
        {**r, "shared": True, "cost": 2 * r["input"] + 8 * r["output"]} for r in owner.rows[:28]
    ]
    m.calls["target"] = 28
    m.used = sum(r["cost"] for r in m.rows)
    gen = program(m.p, matched=matched)
    request = next(gen)
    while request[0] != "done":
        role, step, text, jobs = request
        m.run.current_round = step
        if role == "shared":
            response = m.rows[:28]
        elif role == "optimizer":
            response = await paired.ask(m, key, "A", role, text, jobs)
        else:

            def payload(k, text=text):
                return site.post(text, m.p["cases"][k]["question"])

            async def one(k, text=text):
                await paired.ask(m, key, "A", "target", text, m.p["cases"][k]["question"])

            await m.target_batch(jobs, payload, one, 6)
            response = m.rows[-len(jobs) :]
        request = gen.send(response)
    result = dict(
        **request[1],
        receipts=m.rows,
        retries=m.retries,
        shared_prefix=28,
        peak_uncached_micro_cny=m.used,
    )
    write(m.directory / "search.json", result)
    return result


async def execute(exp, root, spec, key=None):
    require(exp.mock == (not key) and spec == exp.plan(), "mode or plan drift")
    joint.runtime.source_bytes()
    root.mkdir(exist_ok=False, parents=True)
    write(root / "plan.json", spec)
    mode = "mock" if exp.mock else "live"
    key = key or "offline"
    slots = asyncio.Semaphore(20)
    active = ContextVar("meter")
    frozen = {}

    def factory(*args, **kw):
        return paired.parallel_probes(active.get())(*args, **kw)

    async def business(name, t):
        task = base.training(t, "B")
        owner = exp.v3.meter(root / name / "enhanced", task, "B", mode, slots, version="change")
        owner.label = name + "-enhanced"
        m = base.Meter(root / name / "direct", task, "B", mode, slots)
        m.label = name + "-direct"

        async def enhanced():
            active.set(owner)
            try:
                return await base.train(owner, key, **spec["arms"]["enhanced"])
            finally:
                owner.ready.set()

        async def official():
            await owner.ready.wait()
            require(len(owner.rows) >= 28 and all(owner.rows[:28]), "missing common answers")
            meter = OfficialMeter(root / name / "official", task, "B", mode, slots, peer=owner)
            meter.label = name + "-official"
            return await base.train(meter, key, **spec["arms"]["official"])

        jobs = [enhanced(), direct(m, key, owner)]
        if "official" in exp.VERSIONS:
            jobs.append(official())
        a, b, *others = await site.drain(jobs)
        group = {"enhanced": a, "direct": b}
        review.check_sharing(group, arms=ARMS, fork_at_rewrite=False)
        joint.validate_trace(a, "on")
        frozen[name] = {
            "original": t["seed"],
            **joint.prior.snapshots(t, "enhanced", a),
            **direct_texts(task, b),
        }
        if others:
            group["official"] = others[0]
            from packages.benchmark.skillopt_value_review import official_texts

            frozen[name].update(official_texts(t, group))
        print(name, "complete", {v: len(group[v]["receipts"]) for v in exp.VERSIONS}, flush=True)

    with patch.object(paired.bridge, "ProposalTrials", factory):
        await site.drain(business(n, t) for n, t in spec["tasks"].items())
    require(len(frozen) == 2, "missing freeze")
    write(root / "freeze.json", frozen)
    print("Frozen", digest(frozen), flush=True)

    async def test(n):
        m = exp.v3.meter(root / n / "test", spec["tasks"][n], "test", mode, slots, frozen=frozen[n])
        m.logical_limit, m.cap = spec["test_cap"]
        m.limits["max_target_calls"] = m.logical_limit
        result = await site.acceptance(m, key, size=32)
        require(len(m.rows) <= m.logical_limit and not m.retries and m.used <= m.cap, "test limit")
        write(m.directory / "test.json", result)

    await site.drain(test(n) for n in frozen)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live-plan-sha")
    group.add_argument("--verify", action="store_true")
    group.add_argument("--mock", action="store_true")
    parser.add_argument("--three-way", action="store_true")
    args = parser.parse_args()
    if args.three_way:
        OUT = OUT.with_name("skillopt-three-01")
        ARCHIVE = ARCHIVE.with_name("skillopt-three-01")
    logging.disable(logging.CRITICAL)
    exp = (ThreeWay if args.three_way else Study)(args.mock)
    spec = exp.plan()
    print(spec["mode"], digest(spec), flush=True)
    if args.mock:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", joint.prior.replay.deny),
        ):
            path = Path(tmp)
            asyncio.run(execute(exp, path / "mock", spec))
            print(archive(exp, path / "mock", path / "report")["total"])
    if args.live_plan_sha:
        from dotenv import dotenv_values

        require(
            not OUT.exists() and not ARCHIVE.exists() and args.live_plan_sha == digest(spec),
            "already started or plan drift",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(execute(exp, OUT, spec, key))
    if args.verify or args.live_plan_sha:
        print(archive(exp, OUT, ARCHIVE)["total"])
