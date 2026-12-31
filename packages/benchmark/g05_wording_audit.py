"""Offline replay and post-hoc overlap analysis. Never used to choose an instruction."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.benchmark import g05_wording as trial
from packages.benchmark.g05_claims import require, save
from packages.benchmark.materials import canonical, digest, load

CHECKPOINT = trial.ARCHIVE.with_name("g05a-wording.json")
PARTS = ("protocol", "frozen", "development", "result", "seal")
ENTRY = ("n", "stage", "arm", "role", "body", "input_bound", "reserve")


def overlap(validation):
    """Keep all seven business facts, omitting channel and the copied batch count."""
    fields = [k for k in trial.base.VOCAB.facts if k != "入口"]

    def signature(facts):
        return tuple(facts[k] for k in fields)

    known = defaultdict(list)
    for row in trial.base.checked("D.json"):
        known[signature(json.loads(row["question"]))].append(row["id"])
    fresh = trial.previous.probes()
    signatures = {r["id"]: signature(r["facts"]) for r in fresh}
    seen = {i: known[s] for i, s in signatures.items() if s in known}
    require(
        all(scores.keys() == signatures.keys() for scores in validation["rows"].values()),
        "incomplete L answers",
    )

    def subset(ids):
        return {
            "ids": ids,
            "distinct_combinations": len({signatures[i] for i in ids}),
            "correct": {
                arm: sum(scores[i]["passed"] for i in ids)
                for arm, scores in validation["rows"].items()
            },
        }

    return {
        "fields": fields,
        "matched_development": seen,
        "seen": subset(list(seen)),
        "unseen": subset([i for i in signatures if i not in seen]),
        "improved_sources": sorted(
            {r["source"] for r in fresh if r["id"] in validation["paired"]["delta"]["fixed"]}
        ),
    }


def snapshot(root):
    record = {name: load(root / f"{name}.json") for name in PARTS}
    record["receipts"] = [load(p) for p in sorted(root.glob("receipt-*.json"))]
    if record["result"]["validation"]:
        record["posthoc_business_overlap"] = overlap(record["result"]["validation"])
    return record


async def replay(record):
    """Rebuild the schedule from frozen instructions and local questions, with no credentials."""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for name in PARTS:
            save(root / f"{name}.json", record[name])
        for n, rec in enumerate(record["receipts"], 1):
            require(rec["n"] == n, "receipt order")
            save(root / f"attempt-{n:03}.json", {k: rec[k] for k in ENTRY})
            save(root / f"receipt-{n:03}.json", rec)
        phases = [("D", trial.base.checked("D.json"), trial.ARMS, trial.REPEATS)]
        if winner := record["development"]["winner"]:
            phases.append(("V", trial.previous.probes(), ("M", winner), 1))
        for phase, rows, arms, repeats in phases:
            jobs = trial.schedule(record["frozen"], rows, arms, repeats)
            save(root / f"schedule-{phase}.json", [digest(m) for _, _, _, m in jobs])
        result = await trial.conduct(root)
        require(digest(record) == digest(snapshot(root)), "post-hoc audit mismatch")
        return {
            "seal": digest(result),
            "usage": result["usage"],
            "dev": result["dev"],
            "winner": result["winner"],
            "overlap": record.get("posthoc_business_overlap"),
        }


if __name__ == "__main__":
    print(canonical(asyncio.run(replay(load(CHECKPOINT)))))
