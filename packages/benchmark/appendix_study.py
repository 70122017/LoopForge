"""Paired on/off test of a pinned official SkillOpt revision. Offline by default."""

import argparse
import asyncio
import gzip
import json
import logging
import sys
import tempfile
from contextvars import ContextVar
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from random import Random
from unittest.mock import patch

from packages.benchmark import retention_review as review
from packages.benchmark import retention_study as prior
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers import skillopt_runtime as runtime

base = prior.base
OUT = ROOT / "benchmark_runs/appendix-skill-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/appendix-skill-01"
VERSIONS = ("off", "on")


def task(n, *, variant=0):
    # Prior holdouts are deterministic. Keep cached instances private to this generator.
    return deepcopy(_variant(n, variant))


@lru_cache(maxsize=24)
def _variant(n, variant):
    old = prior.task(n)
    rows = {k: v for k, v in old["cases"].items() if not k.startswith("T")}
    seen = {
        tuple(sorted(prior.numbers(v["question"])))
        for source in (old, prior.cases.task(n), prior.cases.prior.task(n))
        for v in source["cases"].values()
    }
    if variant:
        for earlier in range(variant):
            seen.update(
                tuple(sorted(prior.numbers(c["question"])))
                for k, c in _variant(n, earlier)["cases"].items()
                if k.startswith("T")
            )
    rng = Random(2026122801 + variant)
    for i in range(32):
        while True:
            parts, ans = (prior.cases.fleet if n == "rental" else prior.cases.show)(i, True, rng)
            a, b = map(prior.numbers, parts[:2])
            sig = tuple(sorted(a + b))
            if sig not in seen and (n == "rental" or min(a) >= 1 and max(a) <= 28):
                seen.add(sig)
                break
        if n == "rental":
            stock, repair, lock, dup, restored = a
            outstanding, need = b
            parts[:2] = [
                f"外借占用{lock}台，维修名单有{repair}台，重合{dup}台。维修名单中另有{restored}台已修复可用。含以上设备共{stock}台",
                f"新单要{need}台，前面排着的旧单尚需{outstanding}台",
            ]
        else:
            start, end, day = a
            total, used, locked, dup, held = b
            parts[:2] = [
                f"本月拟排在{day}日，许可最晚到{end}日，从{start}日起算",
                f"锁定{locked}次，包括此单预留的{held}次，与已使用次数重合{dup}次。合同限额{total}次，已用{used}次",
            ]
        group = i // 4
        if variant:
            if n == "rental":
                parts[:2] = [
                    f"共登记{stock}台，送修{repair}台中已有{restored}台恢复。另有{lock}台被借出，其中{dup}台也列入送修",
                    f"前单还缺{outstanding}台，本次计划租{need}台",
                ]
            else:
                parts[:2] = [
                    f"排期为本月{day}日，授权期本月{start}日至{end}日",
                    f"额度{total}次，已播{used}次，冻结{locked}次，已播和冻结重复{dup}次，冻结内本单占{held}次",
                ]
        Random(1820 + group + 100 * variant).shuffle(parts)
        q = (
            ("库房" if n == "rental" else "编务")
            + (
                ["转签", "交割记录", "排班便笺", "值班转述"]
                if not variant
                else ["交班核单", "资源确认", "异步复核", "排队明细"]
            )[group % 4]
            + "。"
            + "；".join(parts)
            + "。"
        )
        require(tuple(sorted(prior.numbers(q))) == sig, "changed facts")
        rows[f"T{i + 1:02}"] = {
            "question": q,
            "expected_answer": canonical(ans),
            "partition": "locked_test",
            "family_id": f"{n}-joint-{group}"
            if not variant
            else f"{n}-iteration-{variant}-{group}",
        }
    require(len({x["question"] for x in rows.values()}) == 108, "duplicate")
    return {**old, "cases": rows}


def plan():
    return {
        **prior.plan(),
        "tasks": {n: task(n) for n in ("rental", "airing")},
        "arms": {"off": False, "on": True},
        "train": dict.fromkeys(VERSIONS, 64),
        "revision": runtime.REVISION,
        "source_sha256": runtime.SHA256,
        "shared": "Exact common requests up to first divergence within step 1, including rewrite. Both pay logical budget.",
        "comparison": "Only change skill_aware_gate_appendix. Holdout first, end of step 2 and final vs original; recurrence and field losses.",
    }


class Meter(prior.Meter):
    # Release the other path once all step 1 calls are available locally.
    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows)
        if not self.frozen and self.prefix is None:
            if not self.leader and self.round > 1:
                require(all(self.rows), "unfinished first step")
                self.prefix = i
                self.fork.set()
            if self.leader and (
                self.round > 1
                or i >= self.leader.prefix
                or self.leader.rows[i]["request_sha256"] != digest(json.loads(request.content))
            ):
                self.prefix = i
                require(i >= 28, "baseline drift")
                self.leader.prefix = i
        return await super().send(arm, role, allowed, request, send)


async def execute(root, spec, key=None, *, comparison=None):
    require(spec == (comparison.plan() if comparison else plan()), "plan drift")
    versions = comparison.VERSIONS if comparison else VERSIONS
    meter_cls = comparison.meter if comparison else Meter
    runtime.source_bytes()
    root.mkdir(exist_ok=False, parents=True)
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(20)
    mode = "live" if key else "mock"
    key = key or "offline"
    active = ContextVar("meter")
    frozen = {}

    def factory(*args, **kw):
        return base.prior.parallel_probes(active.get())(*args, **kw)

    async def business(n, t):
        owner = meter_cls(
            root / n / versions[0], base.training(t, "B"), "B", mode, slots, version=versions[0]
        )
        drafts = {"original": t["seed"]}

        async def arm(v):
            m = owner
            if v == versions[1]:
                await owner.fork.wait()
                require(owner.prefix is not None, "first step incomplete")
                m = meter_cls(
                    root / n / v, base.training(t, "B"), "B", mode, slots, version=v, leader=owner
                )
            active.set(m)
            try:
                options = spec["arms"][v] if comparison else {"gate_appendix": spec["arms"][v]}
                run = await base.train(m, key, **options)
                require(m.prefix is not None, "missing fork")
                validate_trace(run, "on" if comparison else v)
                drafts.update(
                    prior.snapshots(
                        t,
                        v,
                        run,
                        update_mode=options.get("update_mode", "rewrite_from_suggestions"),
                    )
                )
                print(n, v, "complete", len(m.rows), m.used, flush=True)
            finally:
                m.fork.set()

        await base.site.drain(arm(v) for v in versions)
        group = {v: load(root / n / v / "search.json") for v in versions}
        review.check_sharing(group, arms=versions, fork_at_rewrite=False)
        frozen[n] = drafts

    with patch.object(prior.replay.bridge, "ProposalTrials", factory):
        await base.site.drain(business(n, t) for n, t in spec["tasks"].items())
    require(
        len(frozen) == 2 and all(all(v + "-final" in t for v in versions) for t in frozen.values()),
        "incomplete",
    )
    write(root / "freeze.json", frozen)
    print("Frozen", digest(frozen), flush=True)

    async def test(n):
        m = meter_cls(root / n / "test", spec["tasks"][n], "test", mode, slots, frozen=frozen[n])
        result = await base.site.acceptance(m, key, size=32)
        require(len(m.rows) <= 224 and not m.retries and m.used <= 1500000, "test cap")
        write(m.directory / "test.json", result)

    await base.site.drain(test(n) for n in frozen)


def validate_trace(run, v, *, verify_suggestions=True):
    import hashlib

    tr = run["trace"]
    require(
        tr["upstream_revision"] == runtime.REVISION
        and tr["skill_aware_gate_appendix"] is (v == "on")
        and tr.get("decision_evidence") == ("development_v2" if verify_suggestions else None),
        "wrong configuration",
    )
    retained = tr["appendix"][0]["version_id"]
    changed = []
    for a, z in zip(tr["attempts"], tr["appendix"][1:], strict=True):
        require(a["parent_version_id"] == retained, "working parent drift")
        rejected = a.get("upstream_action") == "reject"
        if v == "on":
            require(z["before_gate"] and z["parent_version_id"] == retained, "staging drift")
            if "candidate_id" in a:
                candidate = run["versions"][str(a["candidate_id"])]
                require(
                    z["candidate_sha256"] == hashlib.sha256(candidate.encode()).hexdigest()
                    and z["official_action"] == a["upstream_action"],
                    "gate mismatch",
                )
            require(
                a["decision"] == "accepted" or z["version_id"] == retained,
                "rejected candidate inherited",
            )
        if rejected and z["version_id"] != retained:
            changed.append(a["round"])
        retained = z["version_id"]
    require(retained == tr["upstream"]["current_version_id"], "final parent drift")
    return changed


def assess(record, out=None):
    for group in record["results"].values():
        for v in VERSIONS:
            validate_trace(group[v], v)
    exp = sys.modules[__name__]
    result = review.assess(record, experiment=exp)
    for n, group in record["results"].items():
        for v in VERSIONS:
            report = result["businesses"][n]["arms"][v]
            changes = validate_trace(group[v], v)
            report["rejected_changes"] = changes
            report["carried_to_next"] = [step for step in changes if step < 4]
    if out:
        pairs = [
            (x, y)
            for v in VERSIONS
            for x, y in (
                ("original", v + "-first"),
                ("original", v + "-final"),
                (v + "-first", v + "-final"),
                (v + "-r2", v + "-final"),
            )
        ]
        review.base.save_review(record, out, result, pairs)
    return result


def run(root, spec, key, out):
    asyncio.run(execute(root, spec, key))
    result = assess(review.base.collect(root, VERSIONS), out)
    require(
        result == assess(json.loads(gzip.decompress((out / "receipts.json.gz").read_bytes()))),
        "receipt drift",
    )
    print(result["total"])


def verify_archive():
    """Recompute the recorded decisions and repeat scores, with no provider access."""
    from packages.benchmark import skillopt_offline as offline

    with gzip.open(ARCHIVE / "receipts.json.gz", "rt", encoding="utf-8") as f:
        record = json.load(f)
    result = assess(record)
    require(
        result == load(ARCHIVE / "summary.json")
        and record["frozen"] == load(ARCHIVE / "frozen.json"),
        "archive mismatch",
    )
    epochs = []
    for name, arm in offline.SOURCES:
        with gzip.open(
            offline.DATA / f"{name}-skill-01/receipts.json.gz", "rt", encoding="utf-8"
        ) as f:
            epochs.append(offline.originals(json.load(f), arm))
    epochs.append(offline.originals(record, "off"))
    repeat = offline.repeat_scores(epochs)
    path = ARCHIVE / "originals.json"
    if path.is_file():
        require(load(path) == repeat, "repeat drift")
    else:
        write(path, repeat)
    print("Verified", result["total"], "repeat epochs", repeat["epochs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live-plan-sha")
    group.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = plan()
    print("plan", digest(spec), flush=True)
    if args.verify:
        verify_archive()
    elif not args.live_plan_sha:
        with tempfile.TemporaryDirectory() as tmp:
            run(Path(tmp) / "mock", spec, None, Path(tmp) / "report")
    else:
        from dotenv import dotenv_values

        require(
            not OUT.exists() and not ARCHIVE.exists() and args.live_plan_sha == digest(spec),
            "already started or plan drift",
        )
        secret = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(secret), "missing key")
        run(OUT, spec, secret, ARCHIVE)
