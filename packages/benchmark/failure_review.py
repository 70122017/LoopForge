"""Offline replay, rescoring and export. Omit unopened cases from public receipts."""

import argparse
import asyncio
import difflib
import gzip
import json
import logging
import tempfile
from collections import Counter

from packages.benchmark import epoch_review, sar_review
from packages.benchmark import failure_study as trial
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require


def visible(plan, results):
    for name, group in results.items():
        if not group["frozen"]["screen"]["open_test"]:
            task = plan["tasks"][name]
            task["cases"] = trial.base.training_task(task)["cases"]
    return plan


def collect(root):
    plan = load(root / "plan.json")
    require(digest(plan) == digest(trial.protocol()), "plan drift")
    frozen = load(root / "freeze.json")
    results = {}
    for name, task in plan["tasks"].items():
        runs = {arm: load(root / name / arm / "search.json") for arm in trial.ARMS}
        require(digest(trial.freeze(task, runs)) == digest(frozen[name]), "freeze drift")
        path = root / name / "test"
        if frozen[name]["screen"]["open_test"]:
            test = load(path / "test.json")
        else:
            require(not path.exists(), "unexpected acceptance")
            test = {"rows": {}, "receipts": []}
        results[name] = {"search": runs, "test": test, "frozen": frozen[name]}
    return {"plan": visible(plan, results), "results": results}


def audit(record):
    plan = trial.protocol()
    groups = record["results"]
    require(set(plan["tasks"]) == set(groups), "missing task")
    report = {"plan_sha256": digest(plan), "businesses": {}}
    require(digest(visible(plan, groups)) == digest(record["plan"]), "protocol drift")
    totals = Counter()
    for name, g in groups.items():
        task = plan["tasks"][name]
        frozen = trial.freeze(task, g["search"])
        require(digest(frozen) == digest(g["frozen"]), "altered selection")
        texts = frozen["texts"]
        item = {k: v for k, v in frozen.items() if k != "texts"}
        report["businesses"][name] = item
        item["prior"] = task["prior"]
        item["versions"] = {label: digest(t) for label, t in texts.items()}
        for arm, r in g["search"].items():
            dev = item["development"][arm]
            totals.update(dev["usage"])
            calls = [c for e in trial.site.events(r) for c in e["calls"]]
            sources = Counter(c["source"] for c in calls if c["stage"] == "analyst")
            require(
                not trial.ARMS[arm] or not sources.keys() - {"failure"},
                "unexpected success reflection",
            )
            _, states = trial.sar_diagnosis.observations(r, trial.base.training_task(task))
            dev["scores_by_candidate"] = [
                {
                    "id": cid,
                    "accepted_path": cid in dev["path"],
                    "development": sum(not errors for errors in scores["train"].values()),
                    "validation": sum(not errors for errors in scores["validation"].values()),
                    "prior_remaining": sorted(trial.errors(scores["train"]) & set(task["prior"])),
                    "probe_errors": {
                        i: scores["train" if i.startswith("D") else "validation"][i]
                        for i in trial.sar_diagnosis.PROBES[name]
                    },
                }
                for cid, scores in states.items()
                if "train" in scores and "validation" in scores
            ]
            dev["sources"] = sources
            dev["phases"] = Counter(row.get("phase", row["role"]) for row in r["receipts"])
            dev["steps"] = [
                {
                    "round": e["round"],
                    "parent": e["parent_candidate_id"],
                    "candidate": e.get("candidate_id"),
                    "decision": e["decision"],
                    "action": e.get("upstream_action"),
                    "edits": len(e.get("edits", [])),
                }
                for e in trial.site.events(r)
            ]
        test = g["test"]
        if not item["screen"]["open_test"]:
            require(not test["rows"] and not test["receipts"], "sealed")
            continue
        usage = sar_review.costs(test["receipts"], [])
        require(usage["micro"] <= trial.base.TEST_CAP, "test cap")
        totals.update(usage)
        sealed = sar_review.verify_holdout(task, texts, test)
        require(len(sealed) == 40, "missing acceptance cases")
        result = trial.base.summarize(g["search"], texts, test, pair=("off", "on"))
        result["contrasts"] = sar_review.contrast_scores(name, sealed, texts, test["rows"])
        item["acceptance"] = result
    require(
        totals["requests"] <= trial.base.MAX_REQUESTS and totals["micro"] <= trial.base.MAX_COST,
        "budget",
    )
    report["total"] = dict(totals)
    return report


async def replay(record):
    with tempfile.TemporaryDirectory() as tmp:
        for name, g in record["results"].items():
            task = trial.base.training_task(record["plan"]["tasks"][name])
            for arm, r in g["search"].items():
                meter = sar_review.replay_meter(tmp, name, arm, task, r)
                got = await trial.site.train(
                    meter,
                    "offline",
                    single_epoch_sar=True,
                    failure_only=trial.ARMS[arm],
                    guide_edits=True,
                )
                require(len(meter.rows) == len(meter.source), "missing receipts")
                for field in (
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ):
                    require(digest(got[field]) == digest(r[field]), f"{name} {arm} {field} drift")


def export(record, report, directory):
    epoch_review.export(record, report, directory)
    for name, g in record["results"].items():
        if not g["frozen"]["screen"]["open_test"]:
            (directory / f"{name}.tsv").unlink()
        lines = []
        for arm, r in g["search"].items():
            versions = r["versions"]
            for e in trial.site.events(r):
                cid = e.get("candidate_id")
                if cid is None:
                    continue
                parent = e["parent_candidate_id"]
                prev = versions[str(parent)] if parent else g["frozen"]["texts"]["original"]
                lines.extend(
                    difflib.unified_diff(
                        prev.splitlines(),
                        versions[str(cid)].splitlines(),
                        f"{arm}/parent-{parent}",
                        f"{arm}/step-{e['round']}-{e['decision']}",
                        lineterm="",
                    )
                )
        (directory / f"{name}.diff").write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    directory = trial.EVIDENCE
    record = (
        collect(trial.OUT)
        if args.export
        else json.loads(gzip.decompress((directory / "receipts.json.gz").read_bytes()))
    )
    report = audit(record)
    asyncio.run(replay(record))
    if args.export:
        export(record, report, directory)
    else:
        require(digest(report) == digest(load(directory / "summary.json")), "report mismatch")
    print(report["total"])


if __name__ == "__main__":
    main()
