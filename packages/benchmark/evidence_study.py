"""Paired six-step SAR Rewrite. Offline unless explicitly given the frozen plan digest."""

import argparse
import asyncio
import gzip
import json
import logging
import sys
import tempfile
from pathlib import Path

from packages.benchmark import (
    evidence_cases,
    failure_review,
    failure_study,
    minibatch_study,
    rewrite_review,
    rewrite_study,
    sar_cases,
    sar_study,
)
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require

site = sar_study.site
ARMS = ("official", "evidence_v1")
MODE = "rewrite_from_suggestions"
OUT = rewrite_study.OUT.with_name("evidence-01")
EVIDENCE = minibatch_study.EVIDENCE.with_name(OUT.name)


def protocol():
    spec = rewrite_study.protocol(native=True)
    for name, task in spec["tasks"].items():
        before = sar_study.training_task(task)
        task["cases"] = evidence_cases.cases(name)
        task["audit"] = sar_cases.audit(name, task["cases"])
        require(before == sar_study.training_task(task), "training drift")
    spec.update(
        experiment=OUT.name,
        arms=list(ARMS),
        variable="skillopt_prompt_profile",
        skill_update_mode=MODE,
        minibatch_size=8,
        development_basis=False,
        shared="16 initial validation and 24 initial development answers per task, charged once",
        screen="freeze four paths, then open once per task with two complete six-step paths and accepted drafts on both",
        stability="distinct repaired fields with follow-up on accepted drafts; original, first and final only on unseen cases",
    )
    return spec


def protocol_for(spec):
    require(spec["experiment"] == OUT.name, "wrong study")
    return protocol()


class Trial(minibatch_study.Trial, rewrite_study.Trial):
    """Reuse the paired initial rollout and the stock offline rewrite stub."""

    arms = dict.fromkeys(ARMS, True)
    first_arm, second_arm = ARMS
    rewrite_arms = ARMS

    async def send(self, arm, role, allowed, request, send):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if role == "optimizer":
            stage = any(
                token in user
                for token in (
                    "## Failed Trajectories",
                    "## Successful Trajectories",
                    "## Patches to merge",
                    "## Two pre-merged patch groups",
                )
            )
            require(
                ("## Evidence and scope" in system) == (stage and self.arm == "evidence_v1"),
                "prompt profile mismatch",
            )
        return await super().send(arm, role, allowed, request, send)


async def train(meter, key):
    return await site.train(
        meter,
        key,
        single_epoch_sar=True,
        guide_edits=False,
        failure_only=False,
        skill_update_mode=MODE,
        minibatch_size=8,
        skillopt_prompt_profile=meter.arm,
    )


def freeze(task, runs):
    minibatch_study.verify_shared(runs, ARMS)
    texts = sar_study.freeze(task, runs, arms=Trial.arms)
    dev = {}
    for arm, run in runs.items():
        t = run["trace"]
        require(
            t.get("skillopt_prompt_profile", "official") == arm
            and t.get("skill_update_mode") == MODE
            and t.get("minibatch_size") == 8
            and not t.get("failure_only")
            and not t.get("consolidate_threshold"),
            "training configuration drift",
        )
        dev[arm] = failure_study.development(task, "off", run)
    complete = all(d["eligible"] and len(d["decisions"]) == 6 for d in dev.values())
    return {"texts": texts, "development": dev, "screen": {"open_test": complete}}


async def conduct(root, spec, key, mode):
    require(digest(spec) == digest(protocol()), "plan drift")
    return await minibatch_study.paired_run(root, spec, key, mode, Trial, train, freeze)


def review(root=None, *, export=False):
    trial = sys.modules[__name__]
    record = (
        rewrite_review.collect(root, trial=trial)
        if root
        else json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes()))
    )
    report = rewrite_review.audit(record, trial=trial)
    asyncio.run(rewrite_review.replay(record, trial=trial))
    report["logical_total"] = report["total"].copy()
    for name, group in record["results"].items():
        shared = minibatch_study.verify_shared(group["search"], ARMS)
        report["businesses"][name]["shared"] = shared
        for k, v in shared.items():
            report["total"][k] -= v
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
