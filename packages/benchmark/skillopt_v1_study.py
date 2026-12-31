"""Single-use full V1 contrast. Default: print the offline plan fingerprint."""

import argparse
import asyncio
import gzip
import json
import logging

from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require
from packages.benchmark.skillopt_versions import Comparison, joint

OUT = ROOT / "benchmark_runs/skillopt-v1-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skillopt-v1-01"


class LiveStudy(Comparison):
    version: str
    holdout: int

    def plan(self):
        require(self.stage == self.version, "wrong study")
        spec = super().plan()
        for name, original in spec["tasks"].items():
            # 0 was previously tested. Variants 1–3 belong to the offline fixtures.
            fresh = joint.task(name, variant=self.holdout)
            for k, case in original["cases"].items():
                if not k.startswith("T"):
                    require(fresh["cases"][k] == case, "training changed")
            spec["tasks"][name] = fresh
        require(
            spec["model"] == "deepseek-flash"
            and spec["endpoint"] == "https://api.deepseek.com/chat/completions"
            and spec["training_cap"] == [2200, 7000000]
            and spec["test_cap"] == [224, 1500000]
            and spec["max_calls"] == 9248
            and spec["max_micro"] == 31000000,
            "scope drift",
        )
        return spec


class V1Study(LiveStudy):
    version = "v1"
    holdout = 4


def archive(study, out=OUT, archive_dir=ARCHIVE):
    if archive_dir.exists():
        with gzip.open(archive_dir / "receipts.json.gz", "rt", encoding="utf-8") as stream:
            record = json.load(stream)
        report = study.assess(record)
        require(
            report == load(archive_dir / "summary.json")
            and record["frozen"] == load(archive_dir / "frozen.json"),
            "archive drift",
        )
    else:
        record = joint.review.base.collect(out, study.VERSIONS)
        report = study.assess(record)
        pairs = [
            (a, b)
            for v in study.VERSIONS
            for a, b in (
                ("original", v + "-first"),
                ("original", v + "-final"),
                (v + "-first", v + "-final"),
                (v + "-r2", v + "-final"),
            )
        ]
        joint.review.base.save_review(record, archive_dir, report, pairs)
    return report


def run_study(experiment, out, archive_dir):
    parser = argparse.ArgumentParser(description=experiment.__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live-plan-sha")
    group.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = experiment.plan()
    print(experiment.stage.upper(), digest(spec), flush=True)
    if args.live_plan_sha:
        from dotenv import dotenv_values

        require(
            not out.exists() and not archive_dir.exists() and digest(spec) == args.live_plan_sha,
            "already started or plan drift",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(joint.execute(out, spec, key, comparison=experiment))
    if args.live_plan_sha or args.verify:
        print(archive(experiment, out, archive_dir)["total"])


if __name__ == "__main__":
    run_study(V1Study("v1"), OUT, ARCHIVE)
