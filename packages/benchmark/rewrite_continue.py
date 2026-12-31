"""Exact prefix check and single recovery of three unconfirmed optimizer calls only."""

import argparse
import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path

from packages.benchmark import epoch_review, sar_study
from packages.benchmark import rewrite_study as trial
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

PLAN = "29f43de08f11971ab7c4cd384138208b081222f9bc780de19028b453a618cc98"
PENDING = {
    ("course", "patch"): (400, "fcdbb839a8cefd348ec1f7d2011e21863bc14d5cbcbddb5e0481b9909f5a02b7"),
    ("course", "rewrite"): (
        263,
        "66d9cc3e43cc71f4c8a7a3e5a3bf8282811aa828db0d03f553874377ff4508c5",
    ),
    ("print", "rewrite"): (225, "8b8f0d7e3f6f00fa1186fd808687d06e5273e67965daf30b84abdad295c097a4"),
}
OUT = trial.OUT / "continued"


class Boundary(Exception):
    pass


class Recover(epoch_review.Replay):
    replay_original = False
    train_count = 24

    def __init__(self, root, name, task, arm, slots, offline):
        super().__init__(
            root / name / arm, sar_study.training_task(task), arm, sar_study.SEED, "replay", slots
        )
        self.offline = offline
        self.cap = sar_study.TRAIN_CAP
        self.limits.update(
            max_target_calls=sar_study.TARGETS, max_optimizer_calls=sar_study.EDITORS
        )
        path = trial.OUT / name / arm
        n, expected = PENDING[name, arm]
        require(
            len(list(path.glob("call-*"))) == n and not list(path.rglob("retry")),
            "unexpected attempts",
        )
        self.source = [load(path / f"call-{i:03}" / "meta.json") for i in range(1, n)]
        last = path / f"call-{n:03}"
        require([p.name for p in last.iterdir()] == ["attempt-001.json"], "not unconfirmed")
        self.attempt = load(last / "attempt-001.json")
        require(
            self.attempt["request_sha256"] == expected and self.attempt["role"] == "optimizer",
            "boundary drift",
        )
        self.used = self.attempt["reserved_micro_cny"]
        self.retries = [
            {
                "before": n,
                "reserve": self.used,
                "error": "transport interrupted, receipt unconfirmed",
                "request_sha256": expected,
            }
        ]
        self.prior_seconds = (last / "attempt-001.json").stat().st_mtime - (
            trial.OUT / "plan.json"
        ).stat().st_mtime

    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows)
        if i < len(self.source):
            response = await super().send(arm, role, allowed, request, send)
            self.rows[i]["elapsed_ms"] = self.source[i]["elapsed_ms"]
            require(self.rows[i] == self.source[i], "prefix receipt drift")
            return response
        if i == len(self.source):
            data = json.loads(request.content)
            self.scope(data, role, allowed)
            require(
                role == "optimizer"
                and digest(data) == self.attempt["request_sha256"]
                and trial.site.reservation(request.content, data)
                == self.attempt["reserved_micro_cny"],
                "different retry",
            )
            print(self.directory.parent.name, self.arm, "verified", i, "retry", i + 1, flush=True)
            if self.offline:
                raise Boundary()
        require(not self.offline, "offline only")
        return await trial.site.Study.send(self, arm, role, allowed, request, send)


async def recover(root, spec, key=None):
    slots = asyncio.Semaphore(24)
    runs = {n: {} for n in spec["tasks"]}
    runs["print"]["patch"] = load(trial.OUT / "print/patch/search.json")
    if key:
        write(root / "plan.json", spec)
        (root / "print/patch").mkdir(parents=True)
        write(root / "print/patch/search.json", runs["print"]["patch"])

    async def one(n, a):
        meter = Recover(root, n, spec["tasks"][n], a, slots, key is None)
        try:
            r = await trial.train(meter, key or "offline")
        except Boundary:
            require(key is None, "unexpected interruption")
            return
        require(key and len(meter.rows) > len(meter.source), "failed to reach original request")
        write(meter.directory / "prior.json", {"seconds": round(meter.prior_seconds, 2)})
        runs[n][a] = r
        print(n, a, r["stop"], len(meter.rows), meter.used, flush=True)

    await trial.site.drain(one(n, a) for n, a in PENDING)
    if key:
        start = time.monotonic() - (time.time() - (trial.OUT / "plan.json").stat().st_mtime)
        await trial.finish(root, spec, key, "live", runs, slots, start)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = load(trial.OUT / "plan.json")
    require(
        digest(spec) == digest(trial.protocol()) == PLAN
        and not (trial.OUT / "freeze.json").exists(),
        "plan drift",
    )
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(recover(Path(tmp), spec))
    if args.live is None:
        return
    from dotenv import dotenv_values

    require(args.live == PLAN and not OUT.exists() and not trial.EVIDENCE.exists(), "no reruns")
    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "missing project key",
    )
    OUT.mkdir(mode=0o700, exist_ok=False)
    asyncio.run(recover(OUT, spec, key))


if __name__ == "__main__":
    main()
