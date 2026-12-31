"""Paired SAR + Patch / Rewrite. Offline by default, no resuming a live run."""

import argparse
import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path

import httpx

from packages.benchmark import failure_study, rewrite_cases, sar_cases, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers.skillopt_appendix import (
    ARCHIVED_NATIVE_PROTOCOL,
    NATIVE_PROTOCOL,
    PROTOCOL,
)

site = sar_study.site
OUT = sar_study.OUT.with_name("rewrite-01")
EVIDENCE = sar_study.EVIDENCE.with_name("rewrite-01")
ARMS = {"patch": "patch", "rewrite": "rewrite_from_suggestions"}


def protocol(*, scoped=False, native=False, archived_native=False):
    spec = failure_study.protocol()
    for name, task in spec["tasks"].items():
        original = sar_study.training_task(task)
        task["cases"] = rewrite_cases.cases(name)
        task["audit"] = sar_cases.audit(name, task["cases"])
        require(original == sar_study.training_task(task), "training set changed")
    spec.pop("update")
    spec.update(
        arms=ARMS,
        variable="skill_update_mode",
        failure_only=False,
        screen="freeze all four first, then both runs complete and both with accepted candidates per task",
        history="distinct case-fields across original and accepted versions; include final losses and after-first changes",
    )
    require((spec["max_requests"], spec["max_micro"]) == (2344, 15000000), "budget drift")
    if native:
        version = ARCHIVED_NATIVE_PROTOCOL if archived_native else NATIVE_PROTOCOL
        if not archived_native:
            # The old fixture inferred a lock from line position, not from user input.
            for task in spec["tasks"].values():
                task["protected"] = []
        spec.update(
            appendix_protocol=version,
            adapter_protocol=version,
            edit_guidance="explicit_only",
            experiment="rewrite-03" if archived_native else "rewrite-04",
        )
    elif scoped:
        spec.update(appendix_protocol=PROTOCOL, experiment="rewrite-02")
    return spec


def protocol_for(spec):
    return protocol(
        scoped="appendix_protocol" in spec,
        native="adapter_protocol" in spec,
        archived_native=spec.get("adapter_protocol") == ARCHIVED_NATIVE_PROTOCOL,
    )


class Trial(sar_study.Trial):
    arms = dict.fromkeys(ARMS, True)
    rewrite_arms = ("rewrite",)

    def simulate(self, request, idx):
        response = super().simulate(request, idx)
        if idx or self.arm not in self.rewrite_arms:
            return response
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if "update-size controller" in system or "0-based indices" in user:
            return response
        body = response.json()
        msg = body["choices"][0]["message"]
        items = [{"type": "clarify", "instruction": f"建议{self.round}"}]
        if "## Selected Revise Suggestions" in user:
            parent = user.split("## Current Skill\n", 1)[1].split(
                "\n\n## Selected Revise Suggestions"
            )[0]
            data = {"new_skill": f"建议{self.round}\n\n" + parent}
        elif "Trajectories" in user:
            data = json.loads(msg["content"])
            data["patch"] = {"revise_suggestions": items}
        else:
            require("revise_suggestions" in system, "bad merge")
            data = {"revise_suggestions": items}
        msg["content"] = json.dumps(data, ensure_ascii=False)
        return httpx.Response(200, request=request, json=body)


async def train(meter, key, *, development_basis=None):
    return await site.train(
        meter,
        key,
        single_epoch_sar=True,
        guide_edits=getattr(meter, "archive_adapter", False),
        failure_only=False,
        skill_update_mode=ARMS[meter.arm],
        development_basis=development_basis,
    )


def freeze(task, runs):
    texts = sar_study.freeze(task, runs, arms=Trial.arms)
    dev = {}
    for arm, mode in ARMS.items():
        run = runs[arm]
        trace = run["trace"]
        require(
            trace.get("skill_update_mode", "patch") == mode and not trace.get("failure_only"),
            "wrong arm",
        )
        # Both paths use the same success AND failure reflection setting.
        dev[arm] = failure_study.development(task, "off", run)
    complete = (
        all(d["eligible"] for d in dev.values()) and runs["rewrite"]["trace"]["training_complete"]
    )
    return {"texts": texts, "development": dev, "screen": {"open_test": complete}}


async def conduct(root, spec, key, mode):
    native = "adapter_protocol" in spec
    require(
        digest(spec) == digest(protocol_for(spec)),
        "plan drift",
    )
    require(
        mode != "live" or spec.get("adapter_protocol") == NATIVE_PROTOCOL, "old run is archived"
    )
    start = time.monotonic()
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(24)
    runs = {n: {} for n in spec["tasks"]}

    async def one(name, task, arm):
        meter = Trial(root / name / arm, sar_study.training_task(task), arm, mode, slots)
        meter.archive_adapter = not native
        meter.replay_native_v1 = spec.get("adapter_protocol") == ARCHIVED_NATIVE_PROTOCOL
        meter.legacy_appendix_protocol = "appendix_protocol" not in spec
        run = await train(meter, key)
        runs[name][arm] = run
        print(name, arm, run["stop"], len(meter.rows), meter.used, flush=True)

    await site.drain(one(n, t, a) for n, t in spec["tasks"].items() for a in ARMS)
    return await finish(root, spec, key, mode, runs, slots, start)


async def finish(root, spec, key, mode, runs, slots, start, *, freeze_pair=freeze):
    if "appendix_protocol" in spec:
        require(
            all(
                runs[n][a]["trace"].get("appendix_protocol") == spec["appendix_protocol"]
                and runs[n][a]["trace"].get("adapter_protocol") == spec.get("adapter_protocol")
                for n in spec["tasks"]
                for a in spec["arms"]
            ),
            "missing scoped protection",
        )
    frozen = {n: freeze_pair(t, runs[n]) for n, t in spec["tasks"].items()}
    write(root / "freeze.json", frozen)
    print("freeze", digest(frozen), flush=True)
    for name, task in spec["tasks"].items():
        require(
            digest(load(root / "plan.json")) == digest(spec)
            and digest(load(root / "freeze.json")) == digest(frozen),
            "changed freeze",
        )
        if not frozen[name]["screen"]["open_test"]:
            print(name, "sealed", flush=True)
            continue
        meter = Trial(root / name / "test", task, "test", mode, slots, frozen=frozen[name]["texts"])
        then = time.monotonic()
        test = await site.acceptance(meter, key, size=sar_study.TESTS)
        test["seconds"] = round(time.monotonic() - then, 2)
        write(meter.directory / "test.json", test)
        print(name, "acceptance", len(meter.rows), meter.used, flush=True)
    write(root / "elapsed.json", {"seconds": round(time.monotonic() - start, 2)})
    return frozen


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="PLAN_SHA256")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    site.check_skillopt()
    spec = protocol(native=True)
    out = OUT.with_name(spec["experiment"])
    print("plan", digest(spec), flush=True)
    if args.live is None:
        with tempfile.TemporaryDirectory() as tmp:
            frozen = asyncio.run(conduct(Path(tmp), spec, "offline", "mock"))
            require(all(v["screen"]["open_test"] for v in frozen.values()), "incomplete mock")
        return
    from dotenv import dotenv_values

    require(
        args.live == digest(spec)
        and not out.exists()
        and not EVIDENCE.with_name(spec["experiment"]).exists(),
        "wrong or repeated run",
    )
    # This replicate may use exactly the two previously sealed partitions once.
    prior = OUT / "continued"
    frozen = load(prior / "freeze.json")
    require(digest(load(prior / "plan.json")) == digest(protocol()), "prior plan drift")
    previous = OUT.with_name("rewrite-02")
    require(
        digest(load(previous / "plan.json")) == digest(protocol(scoped=True)), "prior plan drift"
    )
    previous_frozen = load(previous / "freeze.json")
    third = OUT.with_name("rewrite-03")
    require(
        digest(load(third / "plan.json")) == digest(protocol(native=True, archived_native=True)),
        "prior plan drift",
    )
    third_frozen = load(third / "freeze.json")
    for name in spec["tasks"]:
        require(
            not third_frozen[name]["screen"]["open_test"]
            and not (third / name / "test").exists()
            and not previous_frozen[name]["screen"]["open_test"]
            and not (previous / name / "test").exists()
            and not frozen[name]["screen"]["open_test"]
            and not (prior / name / "test").exists()
            and not (OUT / name / "test").exists(),
            "previously used acceptance cases",
        )
    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "missing project key",
    )
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    asyncio.run(conduct(out, spec, key, "live"))


if __name__ == "__main__":
    main()
