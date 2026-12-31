"""One network interruption: match 354 exact receipts and all six in-flight requests."""

import argparse
import asyncio
import logging
import tempfile
import time
from pathlib import Path

from packages.benchmark import epoch_review, rewrite_study, sar_study
from packages.benchmark import minibatch_study as study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

OUT = study.OUT / "continued"
PLAN = "e13b28bcf9615058344117f9e0ccce9d5349982c05fcf7fe53c712b1fe737afb"
PREFIX = "65af5ae85181c4f92634ce586c6d32ee25bb4a065fabe87145582bffc80711f2"
PENDING = "45980e85bbb0ea5ffb9feefc22090a10df128854beae7ff5d5c0056eb327c509"
DONE = {
    ("course", "m24"): "0cdb37a2d80db6a79e7d381f495ef586dd9228e5a818292c3860782e752b70b7",
    ("print", "m8"): "cbde7acc1e8de9b640f56bc032da4ea2e56c077b42f7abc16f303a04dcd08eba",
    ("print", "m24"): "f93234e9f0496e69cb53c2086c7d401bc9cd292737fabaaeacbbde55c3a58f07",
}


class Boundary(Exception):
    pass


class Recover(epoch_review.Replay):
    archive_adapter = False
    replay_original = False
    train_count = 24

    def __init__(self, root, task, slots, offline):
        super().__init__(
            root / "course/m8", sar_study.training_task(task), "m8", sar_study.SEED, "replay", slots
        )
        folder = study.OUT / "course/m8"
        self.source = [load(folder / f"call-{n:03}/meta.json") for n in range(1, 355)]
        pending = [folder / f"call-{n:03}" for n in range(355, 361)]
        require(
            len(list(folder.glob("call-*"))) == 360
            and not list(folder.rglob("retry"))
            and all([f.name for f in p.iterdir()] == ["attempt-001.json"] for p in pending),
            "unexpected window",
        )
        self.missing = [load(p / "attempt-001.json") for p in pending]
        require(digest(self.source) == PREFIX and digest(self.missing) == PENDING, "original drift")
        self.offline = offline
        self.matched = set()
        self.cap = sar_study.TRAIN_CAP - sum(x["reserved_micro_cny"] for x in self.missing)
        self.limits.update(
            max_target_calls=sar_study.TARGETS, max_optimizer_calls=sar_study.EDITORS
        )
        self.prior = (pending[-1] / "attempt-001.json").stat().st_mtime - (
            study.OUT / "plan.json"
        ).stat().st_mtime

    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows)
        if i < len(self.source):
            response = await super().send(arm, role, allowed, request, send)
            self.rows[i]["elapsed_ms"] = self.source[i]["elapsed_ms"]
            require(self.rows[i] == self.source[i], "prefix drift")
            return response
        if i < 360:
            import json

            data = json.loads(request.content)
            case = self.scope(data, role, allowed)
            index = int(case[1:]) - 19
            require(role == "target" and case.startswith("D") and 0 <= index < 6, "wrong window")
            item = self.missing[index]
            require(
                item["role"] == role
                and item["request_sha256"] == digest(data)
                and item["reserved_micro_cny"] == study.site.reservation(request.content, data),
                "window drift",
            )
            self.matched.add(case)
            if self.offline:
                raise Boundary()
        require(not self.offline, "no live requests in preview")
        return await study.site.Study.send(self, arm, role, allowed, request, send)


async def recover(root, spec, key=None):
    slots = asyncio.Semaphore(6)
    runs = {n: {} for n in spec["tasks"]}
    for (name, arm), sha in DONE.items():
        run = load(study.OUT / name / arm / "search.json")
        require(digest(run) == sha and not run["retries"], "completed run changed")
        runs[name][arm] = run
        if key:
            folder = root / name / arm
            folder.mkdir(parents=True)
            write(folder / "search.json", run)
    if key:
        write(root / "plan.json", spec)
    meter = Recover(root, spec["tasks"]["course"], slots, not key)
    try:
        run = await study.train(meter, key or "offline")
    except Boundary:
        require(not key and len(meter.matched) == 6, "partial recovery check")
        print("verified", len(meter.rows), "confirmed and", sorted(meter.matched), flush=True)
        return
    require(key and len(meter.matched) == 6, "incomplete recovery")
    write(meter.directory / "prior.json", {"seconds": round(meter.prior, 2)})
    runs["course"]["m8"] = run
    start = time.monotonic() - (time.time() - (study.OUT / "plan.json").stat().st_mtime)
    await rewrite_study.finish(
        root, spec, key, "live", runs, slots, start, freeze_pair=study.freeze
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = load(study.OUT / "plan.json")
    require(
        digest(spec) == digest(study.protocol()) == PLAN
        and not (study.OUT / "freeze.json").exists(),
        "plan drift",
    )
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(recover(Path(tmp), spec))
    if not args.live:
        return
    from dotenv import dotenv_values

    require(args.live == PLAN and not OUT.exists() and not study.EVIDENCE.exists(), "no reruns")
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
