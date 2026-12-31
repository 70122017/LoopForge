"""One paired official Failure Only study. Offline by default."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path

import httpx

from packages.benchmark import failure_cases, sar_cases, sar_diagnosis, sar_review
from packages.benchmark import sar_study as base
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers.skillopt_review import error_history

site = base.site
OUT = base.OUT.with_name("failure-only-01")
EVIDENCE = base.EVIDENCE.with_name("failure-only-01")
ARMS = {"off": False, "on": True}


def protocol():
    spec = base.protocol()
    old = load(sar_diagnosis.REPORT)
    for name, task in spec["tasks"].items():
        task["cases"] = failure_cases.cases(name)
        task["audit"] = sar_cases.audit(name, task["cases"])
        task["prior"] = old[name + "-sar"]["development"]["repeated"]
    spec.update(
        arms=ARMS,
        variable="failure_only",
        skill_aware=True,
        edit_guidance="original_contract_v1",
        update="patch",
        screen="both eligible with selected text; on improves own initial train and matches or beats off; strictly Pareto reduces prior errors remaining and new harms on common originally correct cases and fields",
    )
    return spec


class Trial(base.Trial):
    arms = dict.fromkeys(ARMS, True)

    def simulate(self, request, idx):
        response = super().simulate(request, idx)
        if (
            self.arm == "on"
            and idx in ("D08", "D14")
            and "建议1" in json.loads(request.content)["messages"][0]["content"]
        ):
            body = response.json()
            body["choices"][0]["message"]["content"] = self.p["cases"][idx]["expected_answer"]
            return httpx.Response(200, request=request, json=body)
        return response


def errors(state):
    return {f"{i}/{f}" for i, fields in state.items() for f in fields}


def delta(before, after):
    b, a = errors(before), errors(after)
    x = {i for i in before if before[i]}
    y = {i for i in after if after[i]}
    return {
        "initial": len(before) - len(x),
        "correct": len(after) - len(y),
        "fixed": sorted(x - y),
        "regressed": sorted(y - x),
        "lost": sorted(a - b),
        "restored": sorted(b - a),
    }


def development(task, arm, run):
    trace = run["trace"]
    require(
        bool(trace.get("failure_only")) == ARMS[arm]
        and trace["edit_guidance"]
        == ("explicit_only" if "adapter_protocol" in trace else "original_contract_v1"),
        "wrong treatment",
    )
    _, states = sar_diagnosis.observations(run, base.training_task(task))
    path = [None]
    for event in site.events(run):
        require(event["parent_candidate_id"] == path[-1], "parent drift")
        if event["decision"] == "accepted":
            path.append(event["candidate_id"])
    seq = [states[k]["train"] for k in path]
    require(
        all(len(s) == 24 for s in seq) and path[-1] == run["retained"], "incomplete development"
    )
    history = error_history(seq)
    require(history == trace["proposal_summary"]["development"], "history drift")
    cost = sar_review.costs(run["receipts"], run["retries"])
    require(
        cost["micro"] == run["peak_uncached_micro_cny"]
        and cost["input"] + cost["output"] == run["tokens"],
        "usage drift",
    )
    return {
        "path": path,
        "stop": run["stop"],
        "eligible": base.eligible(run) and len(path) > 1,
        "initial": seq[0],
        "final": seq[-1],
        "change": delta(seq[0], seq[-1]),
        "first": delta(seq[0], seq[1]) if len(path) > 1 else None,
        "after_first": delta(seq[1], seq[-1]) if len(path) > 1 else None,
        "prior_remaining": sorted(errors(seq[-1]) & set(task["prior"])),
        "proposals": trace["proposal_summary"],
        "losses": sar_review.losses(run, task),
        "validation": [
            (b["candidate_id"], sum(b["scores"]))
            for b in trace["batches"]
            if b["partition"] == "validation"
        ],
        "decisions": [e["decision"] for e in site.events(run)],
        "seconds": run["seconds"],
        "usage": cost,
    }


def screen(dev):
    before = set().union(*(errors(d["initial"]) for d in dev.values()))
    wrong_cases = {i for d in dev.values() for i, v in d["initial"].items() if v}
    measures = {}
    for arm, d in dev.items():
        lost = errors(d["final"]) - before
        harmed = {i for i, v in d["final"].items() if v} - wrong_cases
        measures[arm] = {
            "remaining": len(d["prior_remaining"]),
            "hurt_cases": len(harmed),
            "lost_fields": len(lost),
        }
    off, on = measures["off"], measures["on"]
    c = dev["on"]["change"]
    passed = (
        all(d["eligible"] for d in dev.values())
        and c["correct"] > c["initial"]
        and c["correct"] >= dev["off"]["change"]["correct"]
        and all(on[k] <= off[k] for k in on)
        and on != off
    )
    return {
        "open_test": passed,
        "measures": measures,
        "common_correct": 24 - len(wrong_cases),
        "common_fields": 120 - len(before),
    }


def freeze(task, runs):
    texts = base.freeze(task, runs, arms=Trial.arms)
    dev = {arm: development(task, arm, runs[arm]) for arm in ARMS}
    return {"texts": texts, "development": dev, "screen": screen(dev)}


async def conduct(root, spec, key, mode):
    require(digest(spec) == digest(protocol()), "protocol drift")
    slots = asyncio.Semaphore(24)
    write(root / "plan.json", spec)
    results = {n: {} for n in spec["tasks"]}

    async def one(name, task, arm):
        study = Trial(root / name / arm, base.training_task(task), arm, mode, slots)
        # This fixed historical experiment promises the old prompt in its plan.
        study.archive_adapter = mode == "mock"
        result = await site.train(
            study, key, single_epoch_sar=True, failure_only=ARMS[arm], guide_edits=True
        )
        results[name][arm] = result
        print(name, arm, result["stop"], len(study.rows), study.used, flush=True)

    await site.drain(one(n, t, a) for n, t in spec["tasks"].items() for a in ARMS)
    frozen = {n: freeze(t, results[n]) for n, t in spec["tasks"].items()}
    write(root / "freeze.json", frozen)
    print("freeze", digest(frozen), flush=True)
    for name, task in spec["tasks"].items():
        require(
            digest(load(root / "freeze.json")) == digest(frozen)
            and digest(load(root / "plan.json")) == digest(spec),
            "freeze drift",
        )
        print(name, frozen[name]["screen"], flush=True)
        if not frozen[name]["screen"]["open_test"]:
            continue
        study = Trial(root / name / "test", task, "test", mode, slots, frozen=frozen[name]["texts"])
        test = await site.acceptance(study, key, size=base.TESTS)
        write(study.directory / "test.json", test)
        print(name, "acceptance", len(study.rows), study.used, flush=True)
    return frozen


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="PLAN_SHA256")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    site.check_skillopt()
    spec = protocol()
    print("plan", digest(spec), flush=True)
    if args.live is None:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(conduct(Path(tmp), spec, "offline", "mock"))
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
