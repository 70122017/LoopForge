"""One interrupted study. Verify all four exact request boundaries before continuing."""

import argparse
import asyncio
import json
import logging
import tempfile
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from packages.benchmark import rotating_study as study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write

PLAN = "5f5eecc1a7e18627d850fd5e86ac5fd1e594439f8cb75add1b184461d51bf95e"
MISSING = {
    ("airing", "A"): 237,
    ("airing", "B"): 1149,
    ("rental", "A"): 1058,
    ("rental", "B"): 1112,
}


class VerifiedBoundary(BaseException):
    """Stop the offline pass before dispatching the unconfirmed request."""


class Recovery(study.Meter):
    def __init__(self, directory, spec, n, a, slots, live):
        base = study.OUT / n / a
        self.missing = MISSING[n, a]
        self.live = live
        self.old = [load(base / f"call-{i:03}/meta.json") for i in range(1, self.missing)]
        self.attempt = load(base / f"call-{self.missing:03}/attempt-001.json")
        require(
            len(list(base.glob("call-*/meta.json"))) == self.missing - 1
            and len(list(base.rglob("attempt-*.json"))) == self.missing
            and not (base / "search.json").exists(),
            "changed prefix",
        )
        peer = (
            SimpleNamespace(
                rows=[load(base.parent / "B" / f"call-{i:03}/meta.json") for i in range(1, 29)]
            )
            if a == "A"
            else None
        )
        super().__init__(
            directory / n / a, study.training(spec["tasks"][n], a), a, "live", slots, peer=peer
        )
        self.used = self.attempt["reserved_micro_cny"]
        self.retries.append(
            {
                "before": self.missing,
                "reserve": self.used,
                "error": "transport interruption, no confirmed receipt",
                "request_sha256": self.attempt["request_sha256"],
            }
        )

    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows) + 1
        if i <= self.missing:
            row = self.old[i - 1] if i < self.missing else self.attempt
            require(
                role == row["role"]
                and digest(json.loads(request.content)) == row["request_sha256"],
                f"{self.label} drift at {i}",
            )
            if i == self.missing:
                require(all(self.rows), "unsettled prefix")
                if not self.live:
                    raise VerifiedBoundary()
            else:

                async def send(req):
                    return study.prior.print_probe.response(req, row)

        require(i < self.missing or self.live, "offline only")
        result = await super().send(arm, role, allowed, request, send)
        if i < self.missing:
            current = self.rows[i - 1]
            require(
                all(current[k] == v for k, v in row.items() if k != "elapsed_ms"),
                f"receipt mismatch {i}",
            )
            current["elapsed_ms"] = row["elapsed_ms"]
        return result


async def recover(directory, key=None):
    spec = load(study.OUT / "plan.json")
    require(spec == study.plan() and digest(spec) == PLAN, "plan")
    require(
        not (study.OUT / "freeze.json").exists() and not any(study.OUT.glob("*/test")),
        "test already started",
    )
    active = ContextVar("meter")
    slots = asyncio.Semaphore(20)
    frozen = {n: {"original": t["seed"]} for n, t in spec["tasks"].items()}

    def factory(*args, **kwargs):
        return study.prior.parallel_probes(active.get())(*args, **kwargs)

    async def arm(n, a):
        m = Recovery(directory, spec, n, a, slots, bool(key))
        active.set(m)
        try:
            r = await study.train(m, key or "offline")
        except VerifiedBoundary:
            require(not key and len(m.rows) + 1 == m.missing, "wrong stop")
            print("verified", n, a, m.missing, flush=True)
            return
        require(bool(key), "boundary missing")
        ids = study.check(n, a, r)
        r["recovery"] = {"verified_prefix": m.missing - 1, "unconfirmed": m.attempt}
        write(study.OUT / n / a / "search.json", r)
        if ids:
            frozen[n][a + "-first"] = r["versions"][str(ids[0])]
        frozen[n][a + "-final"] = r["versions"][str(ids[-1])] if ids else spec["tasks"][n]["seed"]
        print(n, a, "done", ids, len(m.rows), m.used, flush=True)

    with patch.object(study.prior.bridge, "ProposalTrials", factory):
        await study.site.drain(arm(n, a) for n, a in MISSING)
    if key:
        await study.freeze_and_test(study.OUT, spec, key, "live", slots, frozen)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(recover(Path(tmp)))
    if args.live_plan_sha:
        from dotenv import dotenv_values

        require(args.live_plan_sha == PLAN, "plan")
        key = dotenv_values(study.ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        directory = study.OUT / "recovery"
        directory.mkdir(exist_ok=False)
        asyncio.run(recover(directory, key))
