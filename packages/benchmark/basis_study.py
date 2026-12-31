"""Six-step development feedback comparison, offline unless explicitly invoked with the plan hash."""

import argparse
import asyncio
import gzip
import json
import logging
import sys
import tempfile
import time
from pathlib import Path

from packages.benchmark import (
    basis_cases,
    basis_review,
    failure_review,
    failure_study,
    rewrite_review,
    rewrite_study,
    sar_cases,
    sar_study,
)
from packages.benchmark.grading_basis import development_basis
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

site = sar_study.site
ARMS = {"plain": False, "basis": True}
OUT = rewrite_study.OUT.with_name("basis-01")
EVIDENCE = ROOT / "docs/checkpoints/2026-12-27/basis-01"


def protocol():
    spec = rewrite_study.protocol(native=True)
    for name, task in spec["tasks"].items():
        before = sar_study.training_task(task)
        task["cases"] = basis_cases.cases(name)
        task["audit"] = sar_cases.audit(name, task["cases"])
        require(before == sar_study.training_task(task), "training drift")
        development_basis(name, before["cases"])
    spec.update(
        experiment=OUT.name, arms=ARMS, variable="development_basis", skill_update_mode="patch"
    )
    return spec


def protocol_for(spec):
    require(spec["experiment"] == OUT.name, "wrong study")
    return protocol()


class Trial(sar_study.Trial):
    arms = dict.fromkeys(ARMS, True)


async def train(meter, key):
    name = meter.directory.parent.name
    basis = development_basis(name, meter.p["cases"]) if ARMS[meter.arm] else None
    return await site.train(
        meter,
        key,
        single_epoch_sar=True,
        guide_edits=False,
        failure_only=False,
        skill_update_mode="patch",
        development_basis=basis,
    )


def freeze(task, runs, *, arms=Trial.arms):
    texts = sar_study.freeze(task, runs, arms=arms)
    dev = {}
    for arm, run in runs.items():
        trace = run["trace"]
        require(
            trace.get("skill_update_mode", "patch") == "patch" and not trace.get("failure_only"),
            "changed training settings",
        )
        dev[arm] = failure_study.development(task, "off", run)
    return {
        "texts": texts,
        "development": dev,
        "screen": {"open_test": all(d["eligible"] for d in dev.values())},
    }


async def conduct(root, spec, key, mode):
    require(digest(spec) == digest(protocol()), "plan drift")
    start = time.monotonic()
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(24)
    runs = {n: {} for n in spec["tasks"]}

    async def one(name, task, arm):
        meter = Trial(root / name / arm, sar_study.training_task(task), arm, mode, slots)
        run = await train(meter, key)
        runs[name][arm] = run
        print(name, arm, run["stop"], len(meter.rows), meter.used, flush=True)

    await site.drain(one(n, t, a) for n, t in spec["tasks"].items() for a in ARMS)
    return await rewrite_study.finish(root, spec, key, mode, runs, slots, start, freeze_pair=freeze)


def review(root=None, *, export=False):
    trial = sys.modules[__name__]
    record = (
        rewrite_review.collect(root, trial=trial)
        if root
        else json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes()))
    )
    report = rewrite_review.audit(record, trial=trial)

    def verify_feedback(name, arm, meter, run):
        basis = development_basis(name, meter.p["cases"])
        batches = {}
        for batch in run["trace"]["batches"]:
            if batch["partition"] == "validation":
                require("failures" not in batch, "validation feedback")
                continue
            batches[tuple(batch["execution_ids"])] = {
                f"D{int(f['task_id']) + 1:02}": f for f in batch["failures"]
            }
        failures = {
            step["round"]: batches[tuple(step["development_execution_ids"])]
            for step in run["trace"]["attempts"]
        }
        observations = []
        for n, payload in meter.originals.items():
            step = run["receipts"][n - 1]["step"]
            user = payload["messages"][1]["content"]
            for key in meter.analysts[n][1]:
                fact = failures[step][key]
                case = meter.p["cases"][key]
                detail = (
                    basis(case["question"], case["expected_answer"], fact["wrong_fields"])
                    if ARMS[arm]
                    else None
                )
                reason = fact["fail_reason"] + (": " + detail if detail else "")
                block = user.split(f"(id={fact['task_id']})\n", 1)[1].split("### Trajectory ", 1)[0]
                require(
                    f"Task: {case['question']}\n" in block
                    and f"Failure reason: {reason}" in block.splitlines()
                    and fact.get("grading_basis") == detail,
                    "wrong feedback",
                )
                observations.append(
                    {"step": step, "receipt": n, "case": key, "explained": bool(detail)}
                )
        report["businesses"][name]["development"][arm]["failure_inputs"] = observations

    asyncio.run(
        rewrite_review.replay(
            record, trial=trial, meter_type=basis_review.History, inspect_run=verify_feedback
        )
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
        review(OUT if args.export else None, export=args.export)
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
