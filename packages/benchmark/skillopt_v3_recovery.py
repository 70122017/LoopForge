"""Resume the one unconfirmed V3 request using the rotating study's exact-prefix protocol."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from packages.benchmark.materials import digest, load
from packages.benchmark.rotating_recovery import VerifiedBoundary
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.benchmark.skillopt_v1_study import archive
from packages.benchmark.skillopt_v3_study import ARCHIVE, OUT, V3Study
from packages.benchmark.skillopt_versions import Meter, joint

PLAN = "f1648b59a217e2ba5f9290ca85a40e6b35c2f9b9b3ff2bbce7e210b048fa01c7"
REQUEST = "fd513b2d58011b9faab5be028c68f1b268da7c51f495767e822b76c309600c16"
SOURCE = OUT / "rental/change"
MISSING = 681


class Resume(Meter):
    def __init__(self, root, spec, slots, live):
        self.live = live
        self.old = [load(SOURCE / f"call-{i:03}" / "meta.json") for i in range(1, MISSING)]
        self.attempt = load(SOURCE / "call-681/attempt-001.json")
        require(
            self.attempt["request_sha256"] == REQUEST
            and self.attempt["reserved_micro_cny"] == 142900
            and len(list(SOURCE.rglob("attempt-*.json"))) == MISSING
            and len(list(SOURCE.rglob("receipt-*.json"))) == MISSING - 1
            and not (SOURCE / "search.json").exists(),
            "unexpected recovery boundary",
        )
        first = load(OUT / "rental/control/search.json")
        leader = SimpleNamespace(rows=first["receipts"], prefix=first["shared_prefix"])
        super().__init__(
            root / "rental/change",
            joint.base.training(spec["tasks"]["rental"], "B"),
            "B",
            "live",
            slots,
            version="change",
            leader=leader,
        )
        self.used = self.attempt["reserved_micro_cny"]
        self.retries.append(
            {
                "before": MISSING,
                "reserve": self.used,
                "error": "no confirmed receipt: SSLError",
                "request_sha256": REQUEST,
            }
        )

    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows) + 1
        if i <= MISSING:
            saved = self.old[i - 1] if i < MISSING else self.attempt
            require(
                role == saved["role"]
                and digest(json.loads(request.content)) == saved["request_sha256"],
                f"payload mismatch {i}",
            )
            if i == MISSING:
                require(all(self.rows) and self.prefix == 369, "incomplete prefix")
                print("Verified 680 responses and exact unanswered request 681", flush=True)
                if not self.live:
                    raise VerifiedBoundary()
            else:

                async def send(req):
                    return joint.base.prior.print_probe.response(req, saved)

        require(i < MISSING or self.live, "offline")
        response = await super().send(arm, role, allowed, request, send)
        if i < MISSING:
            row = self.rows[i - 1]
            require(
                all(row[k] == v for k, v in saved.items() if k != "elapsed_ms"),
                f"receipt drift {i}",
            )
            row["elapsed_ms"] = saved["elapsed_ms"]
        return response


async def resume(root, key=None):
    spec = load(OUT / "plan.json")
    exp = V3Study("v3")
    require(
        digest(spec) == PLAN
        and not (OUT / "freeze.json").exists()
        and not any(OUT.glob("*/test"))
        and not ARCHIVE.exists(),
        "changed plan or tests already started",
    )
    joint.runtime.source_bytes()
    slots = asyncio.Semaphore(20)
    meter = Resume(root, spec, slots, bool(key))
    with patch.object(
        joint.prior.replay.bridge, "ProposalTrials", joint.base.prior.parallel_probes(meter)
    ):
        try:
            r = await joint.base.train(meter, key or "offline", **exp.options("change"))
        except VerifiedBoundary:
            require(not key and len(meter.rows) == MISSING - 1, "unexpected boundary")
            return
    require(bool(key), "offline boundary missing")
    r["recovery"] = {"verified_prefix": MISSING - 1, "unconfirmed": meter.attempt}
    write(SOURCE / "search.json", r)
    frozen = {}
    for name, task in spec["tasks"].items():
        group = {arm: load(OUT / name / arm / "search.json") for arm in exp.VERSIONS}
        joint.review.check_sharing(group, arms=exp.VERSIONS, fork_at_rewrite=False)
        frozen[name] = {"original": task["seed"]}
        for arm, run in group.items():
            joint.validate_trace(run, "on")
            frozen[name].update(joint.prior.snapshots(task, arm, run, update_mode=exp.modes[arm]))
    write(OUT / "freeze.json", frozen)
    print("Frozen", digest(frozen), flush=True)

    async def test(name):
        m = exp.meter(
            OUT / name / "test", spec["tasks"][name], "test", "live", slots, frozen=frozen[name]
        )
        result = await joint.base.site.acceptance(m, key, size=32)
        require(len(m.rows) <= 224 and not m.retries and m.used <= 1500000, "test cap")
        write(m.directory / "test.json", result)

    await joint.base.site.drain(test(name) for name in frozen)
    print(archive(exp, OUT, ARCHIVE)["total"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if args.live_plan_sha:
        from dotenv import dotenv_values

        require(
            args.live_plan_sha == PLAN and not (OUT / "recovery").exists(),
            "recovery already started or plan mismatch",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(resume(OUT / "recovery", key))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(resume(Path(tmp)))
