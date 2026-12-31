"""One prospective 8/24 comparison. Dry-run by default. No live resume or test retries."""

import argparse
import asyncio
import gzip
import json
import logging
import sys
import tempfile
import time
from pathlib import Path

import httpx

from packages.benchmark import (
    basis_review,
    basis_study,
    failure_review,
    minibatch_cases,
    rewrite_review,
    rewrite_study,
    sar_cases,
    sar_study,
)
from packages.benchmark.grading_basis import development_basis
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

site = sar_study.site
ARMS = {"m8": 8, "m24": 24}
OUT = basis_study.OUT.with_name("minibatch-01")
EVIDENCE = basis_study.EVIDENCE.with_name(OUT.name)
PREFIX = 40


def protocol():
    spec = basis_study.protocol()
    for name, task in spec["tasks"].items():
        before = sar_study.training_task(task)
        task["cases"] = minibatch_cases.cases(name)
        task["audit"] = sar_cases.audit(name, task["cases"])
        require(before == sar_study.training_task(task), "training drift")
    spec.update(
        experiment=OUT.name,
        arms=ARMS,
        variable="minibatch_size",
        development_basis=True,
        shared="only identical initial 16 selection and 24 development requests per task, charged once",
        conflicts="inspect incompatible clauses on the same condition within and between proposals, after merge and in applied text; separate wrong rules and omissions",
        stability="paired first and final repairs, regressions, lost fields and recurrence; all accepted steps on development, frozen snapshots on new cases",
    )
    return spec


def protocol_for(spec):
    require(spec["experiment"] == OUT.name, "wrong study")
    return protocol()


class Trial(sar_study.Trial):
    arms = dict.fromkeys(ARMS, True)
    first_arm, second_arm = ARMS

    async def target_batch(self, *args, **kwargs):
        result = await super().target_batch(*args, **kwargs)
        if self.arm == self.first_arm and len(self.rows) == PREFIX:
            self.ready.set()
        return result

    async def send(self, arm, role, allowed, request, send):
        n = len(self.rows)
        if self.arm == self.second_arm and n < PREFIX:
            source = self.peer.rows[n]
            require(
                role == source["role"] == "target"
                and digest(json.loads(request.content)) == source["request_sha256"],
                "shared request drift",
            )

            async def send(req):
                return httpx.Response(
                    200,
                    request=req,
                    json={
                        "model": source["model"],
                        "usage": {
                            "prompt_tokens": source["input"],
                            "completion_tokens": source["output"],
                            "prompt_cache_hit_tokens": source["cached"],
                        },
                        "choices": [
                            {"finish_reason": "stop", "message": {"content": source["content"]}}
                        ],
                    },
                )

        response = await super().send(arm, role, allowed, request, send)
        if self.arm == self.second_arm and n < PREFIX:
            self.rows[n]["shared_from"] = self.first_arm
        return response

    def simulate(self, request, idx):
        if self.arm == self.second_arm and len(self.rows) <= PREFIX and idx:
            src = next(r for r in self.peer.rows[:PREFIX] if r["case"] == idx)
            result = super().simulate(request, idx)
            data = result.json()
            data["choices"][0]["message"]["content"] = src["content"]
            return httpx.Response(200, request=request, json=data)
        return super().simulate(request, idx)


async def train(meter, key):
    return await site.train(
        meter,
        key,
        single_epoch_sar=True,
        guide_edits=False,
        failure_only=False,
        skill_update_mode="patch",
        minibatch_size=ARMS[meter.arm],
        development_basis=development_basis(meter.directory.parent.name, meter.p["cases"]),
    )


def verify_shared(runs, arms=ARMS):
    first, second = arms
    prefix = runs[second]["receipts"][:PREFIX]
    require(
        len(prefix) == PREFIX
        and {r["case"] for r in prefix}
        == {f"{p}{i + 1:02}" for p, n in (("V", 16), ("D", 24)) for i in range(n)},
        "wrong initial cases",
    )
    for a, b in zip(runs[first]["receipts"][:PREFIX], prefix, strict=True):
        require(
            b["shared_from"] == first
            and all(
                a[k] == b[k]
                for k in ("request_sha256", "case", "content", "model", "input", "output", "cached")
            ),
            "different baseline",
        )
    require(not any("shared_from" in r for r in runs[second]["receipts"][PREFIX:]), "late sharing")
    return sar_study.usage(prefix, [])


def freeze(task, runs):
    verify_shared(runs)
    for arm, run in runs.items():
        require(run["trace"]["minibatch_size"] == ARMS[arm], "adapter setting")
    return basis_study.freeze(task, runs, arms=Trial.arms)


async def conduct(root, spec, key, mode):
    require(digest(spec) == digest(protocol()), "plan drift")
    return await paired_run(root, spec, key, mode, Trial, train, freeze)


async def paired_run(root, spec, key, mode, meter_type, train, freeze):
    """Run two paths per business sharing only the identical initial target requests."""
    first, second = meter_type.arms
    start = time.monotonic()
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(24)
    runs = {n: {} for n in spec["tasks"]}

    async def pair(name, task):
        ready = asyncio.Event()
        meters = {
            a: meter_type(root / name / a, sar_study.training_task(task), a, mode, slots)
            for a in meter_type.arms
        }
        meters[first].ready = ready
        meters[second].peer = meters[first]

        async def one(arm):
            meter = meters[arm]
            if arm == second:
                await ready.wait()
                require(
                    len(meter.peer.rows) >= PREFIX and all(meter.peer.rows[:PREFIX]),
                    "initial batch incomplete",
                )
            try:
                run = await train(meter, key)
                runs[name][arm] = run
                print(name, arm, run["stop"], len(meter.rows), meter.used, flush=True)
            finally:
                if arm == first:
                    ready.set()

        await site.drain(one(a) for a in meter_type.arms)

    await site.drain(pair(n, t) for n, t in spec["tasks"].items())
    return await rewrite_study.finish(root, spec, key, mode, runs, slots, start, freeze_pair=freeze)


def review(root=None, *, export=False):
    trial = sys.modules[__name__]
    record = (
        rewrite_review.collect(root, trial=trial)
        if root
        else json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes()))
    )
    if root and (root / "course/m8/prior.json").exists():
        record["unconfirmed"] = [
            load(root.parent / f"course/m8/call-{n}/attempt-001.json") for n in range(355, 361)
        ]
    report = rewrite_review.audit(record, trial=trial)

    def verify(name, arm, meter, run):
        by_step = []
        for event in site.events(run):
            rows = [
                r
                for r in run["receipts"]
                if r["step"] == event["round"] and r["role"] == "optimizer"
            ]
            groups = [meter.analysts[r["n"]] for r in rows if r["n"] in meter.analysts]
            require(
                sorted(i for _, ids in groups for i in ids) == [f"D{i + 1:02}" for i in range(24)],
                "incomplete reflection",
            )
            for side in ("failure", "success"):
                lengths = [len(ids) for s, ids in groups if s == side]
                size = ARMS[arm]
                require(
                    lengths == [min(size, sum(lengths) - j) for j in range(0, sum(lengths), size)],
                    "wrong batch size",
                )
            for r in rows:
                if r["n"] in meter.originals:
                    require(
                        "判分依据" in meter.originals[r["n"]]["messages"][1]["content"],
                        "missing grading basis",
                    )
            calls = event["calls"]
            by_step.append(
                {
                    "step": event["round"],
                    "groups": groups,
                    "proposals": sum(
                        len(c.get("proposals", [])) for c in calls if c["stage"] == "analyst"
                    ),
                    "merges": sum(c["stage"] == "merge" for c in calls),
                    "merged": len(event["merged_edits"]),
                    "applied": sum(s.startswith("applied") for s in event["edit_statuses"]),
                }
            )
        report["businesses"][name]["development"][arm]["reflection_steps"] = by_step

    asyncio.run(
        rewrite_review.replay(
            record, trial=trial, meter_type=basis_review.History, inspect_run=verify
        )
    )
    report["logical_total"] = report["total"].copy()
    for name, g in record["results"].items():
        shared = verify_shared(g["search"])
        report["businesses"][name]["shared"] = shared
        for k, v in shared.items():
            report["total"][k] -= v
    if "unconfirmed" in record:
        from packages.benchmark.minibatch_continue import PENDING, PREFIX

        lost = record["unconfirmed"]
        run = record["results"]["course"]["search"]["m8"]
        require(
            digest(lost) == PENDING
            and digest(
                [{k: v for k, v in r.items() if k != "phase"} for r in run["receipts"][:354]]
            )
            == PREFIX,
            "interrupted prefix drift",
        )
        for attempt, receipt in zip(lost, run["receipts"][354:360], strict=True):
            require(
                attempt["role"] == receipt["role"] == "target"
                and attempt["request_sha256"] == receipt["request_sha256"],
                "different replacement",
            )
        reserve = sum(x["reserved_micro_cny"] for x in lost)
        require(run["peak_uncached_micro_cny"] + reserve <= sar_study.TRAIN_CAP, "recovery budget")
        report["recovery"] = {
            "name": "course",
            "arm": "m8",
            "confirmed_prefix": 354,
            "unconfirmed": len(lost),
            "reserved_micro": reserve,
            "pre_interruption_seconds": run["pre_interruption_seconds"],
        }
        report["total"]["requests"] += len(lost)
        report["total"]["retries"] += len(lost)
        report["total"]["micro"] += reserve
    require(
        report["total"]["micro"] <= record["plan"]["max_micro"]
        and report["total"]["requests"] <= record["plan"]["max_requests"],
        "global limit",
    )
    if export:
        failure_review.export(record, report, EVIDENCE)
        rewrite_review.export_training_paths(record, EVIDENCE)
    if not root:
        require(digest(report) == digest(load(EVIDENCE / "summary.json")), "archive drift")
    print(report["total"])
    return report


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--live", metavar="PLAN_SHA256")
    action.add_argument("--export", action="store_true")
    action.add_argument("--review", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    site.check_skillopt()
    if args.review or args.export:
        root = OUT / "continued" if (OUT / "continued").exists() else OUT
        review(root if args.export else None, export=args.export)
        return
    spec = protocol()
    print("plan", digest(spec), flush=True)
    if not args.live:
        with tempfile.TemporaryDirectory() as tmp:
            frozen = asyncio.run(conduct(Path(tmp), spec, "offline", "mock"))
            require(all(v["screen"]["open_test"] for v in frozen.values()), "incomplete mock")
            review(Path(tmp))
        return
    from dotenv import dotenv_values

    require(
        args.live == digest(spec) and not OUT.exists() and not EVIDENCE.exists(),
        "wrong or repeated run",
    )
    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "missing project key",
    )
    OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
    asyncio.run(conduct(OUT, spec, key, "live"))


if __name__ == "__main__":
    main()
