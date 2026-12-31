"""Replay and export the Sprint 3 receipts. No live provider or key access."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
from pathlib import Path

from packages.benchmark import epoch_coverage, epoch_review, sar_cases
from packages.benchmark import sar_study as trial
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_appendix import ARCHIVED_NATIVE_PROTOCOL


def collect(root):
    spec = load(root / "plan.json")
    require(digest(spec) == digest(trial.protocol()), "plan mismatch")
    saved = load(root / "freeze.json")
    record = {"plan": spec, "results": {}}
    for name, task in spec["tasks"].items():
        runs = {a: load(root / name / a / "search.json") for a in trial.ARMS}
        texts = trial.freeze(task, runs)
        require(texts == saved[name], "text changed since freeze")
        test = (
            load(root / name / "test/test.json") if len(texts) > 1 else {"rows": {}, "receipts": []}
        )
        record["results"][name] = {"search": runs, "frozen": {"texts": texts}, "test": test}
    return record


def costs(rows, retries):
    reservations = {x["before"]: x["reserve"] for x in retries}
    require(len(reservations) == len(retries) <= 2, "bad retry count")
    for i, row in enumerate(rows, 1):
        require(row["n"] == i and row["model"] == trial.site.MODEL, "receipt drift")
        billed = row["input"] * 2 + row["output"] * 8
        require(row["cost"] == billed + reservations.get(i, 0), "bad cost")
    return trial.usage(rows, retries)


def losses(r, task):
    """Trace losses to the final *selected* development batch, not its working notes."""
    observations = iter(x for x in r["receipts"] if x.get("phase") == "train")
    chosen = r["retained"]
    versions = r["versions"]
    final = None
    for b in r["trace"]["batches"]:
        if b["partition"] != "train":
            continue
        rows = [next(observations) for _ in b["case_ids"]]
        if (
            chosen
            and b["candidate_id"] == chosen
            and rows[0]["system_sha"] == digest(versions[str(chosen)])
        ):
            require(
                final is None and all(x["system_sha"] == rows[0]["system_sha"] for x in rows),
                "bad final",
            )
            final = {
                x["case"]: trial.site.score(
                    trial.site.GRADER, task["cases"][x["case"]], x["content"]
                )["checks"]
                for x in rows
            }
    require(
        next(observations, None) is None and (not chosen or (final and len(final) == 24)),
        "missing selected development",
    )
    out = []
    for event in trial.site.events(r):
        if event["decision"] != "accepted":
            continue
        for item in event["development"]["lost_checks"]:
            case = f"D{item['case_id']:02}"
            fields = [f for f in item["fields"] if f.startswith("/")]
            if fields:
                out.append(
                    {
                        "round": event["round"],
                        "case": case,
                        "lost": fields,
                        "still_missing": [f for f in fields if f not in final[case]],
                    }
                )
    return out


def contrast_scores(name, sealed, texts, rows):
    """Inspect the prespecified contrasts without changing scores or selection."""
    read = epoch_coverage.course if name == "course" else epoch_coverage.printing
    report = {}
    for key, case in sealed.items():
        facts, ref, _ = read(case["question"])
        for group, match in sar_cases.contrasts(name, facts, ref).items():
            if not match:
                continue
            field = "通知" if group == "admitted_opt_out" else "复核"
            report.setdefault(group, {"field": field, "cases": []})["cases"].append(key)
    for item in report.values():
        item["versions"] = {}
        for label, text in texts.items():
            observations = [rows[digest(text)][key] for key in item["cases"]]
            item["versions"][label] = {
                "correct": sum(row["ok"] for row in observations),
                "field_correct": sum("/" + item["field"] in row["checks"] for row in observations),
            }
    return report


def verify_holdout(task, texts, test):
    unique = {digest(t): t for t in texts.values()}
    sealed = {i: c for i, c in task["cases"].items() if i.startswith("T")}
    missing = {(sha, i) for sha in unique for i in sealed}
    for row in test["receipts"]:
        pair = (row["system_sha"], row["case"])
        require(pair in missing and row["role"] == "target", "unexpected or repeated test")
        missing.remove(pair)
        sha, i = pair
        c = sealed[i]
        require(
            row["request_sha256"] == digest(trial.site.post(unique[sha], c["question"])),
            "test drift",
        )
        require(
            trial.site.score(trial.site.GRADER, c, row["content"]) == test["rows"][sha][i],
            "score drift",
        )
    require(not missing, "incomplete holdout")
    return sealed


def audit(record):
    spec = record["plan"]
    require(digest(spec) == digest(trial.protocol()), "plan drift")
    require(record["results"].keys() == spec["tasks"].keys(), "missing business")
    report = {"plan_sha256": digest(spec), "businesses": {}}
    totals = []
    require(set(record["results"]) == set(trial.site.GOALS), "incomplete freeze")
    for name, g in record["results"].items():
        task = spec["tasks"][name]
        runs = g["search"]
        texts = trial.freeze(task, runs)
        require(texts == g["frozen"]["texts"], "altered text")
        test = g["test"]
        for arm, r in runs.items():
            usage = costs(r["receipts"], r["retries"])
            require(
                usage["input"] + usage["output"] == r["tokens"]
                and usage["micro"] == r["peak_uncached_micro_cny"],
                "training usage drift",
            )
            totals.append(usage)
        if len(texts) == 1:
            require(not test["receipts"] and not test["rows"], "unneeded holdout")
            report["businesses"][name] = {"sealed": True}
            continue
        usage = costs(test["receipts"], [])
        require(usage["micro"] <= trial.TEST_CAP, "test cap")
        totals.append(usage)
        sealed = verify_holdout(task, texts, test)
        result = trial.summarize(runs, texts, test)
        result["contrasts"] = contrast_scores(name, sealed, texts, test["rows"])
        for arm, r in runs.items():
            item = result["arms"][arm]
            item["development_losses"] = losses(r, task)
            item["validation_by_step"] = [
                {"candidate": b["candidate_id"], "correct": sum(b["scores"])}
                for b in r["trace"]["batches"]
                if b["partition"] == "validation"
            ]
            item["initial_development_has_appendix"] = bool(r["trace"].get("skill_aware"))
        report["businesses"][name] = result
    report["total"] = {k: sum(t[k] for t in totals) for k in totals[0]}
    require(
        report["total"]["requests"] <= trial.MAX_REQUESTS
        and report["total"]["micro"] <= trial.MAX_COST,
        "budget",
    )
    return report


def replay_meter(tmp, name, arm, task, original, meter_type=epoch_review.Replay):
    m = meter_type(Path(tmp) / name / arm, task, arm, trial.SEED, "replay", asyncio.Semaphore(1))
    m.train_count = 24
    m.limits.update(max_target_calls=trial.TARGETS, max_optimizer_calls=trial.EDITORS)
    m.replay_original = False
    # Keep each recorded adapter version pinned during exact replay.
    m.replay_native_v1 = original["trace"].get("adapter_protocol") == ARCHIVED_NATIVE_PROTOCOL
    m.archive_adapter = "adapter_protocol" not in original["trace"]
    m.legacy_appendix_protocol = m.archive_adapter and "appendix_protocol" not in original["trace"]
    m.cap = trial.TRAIN_CAP
    m.retries = original["retries"]
    m.used = sum(r["reserve"] for r in m.retries)
    m.source = original["receipts"]
    return m


async def replay(record, meter_type=epoch_review.Replay, inspect_run=None):
    with tempfile.TemporaryDirectory() as tmp:
        for name, g in record["results"].items():
            task = trial.training_task(record["plan"]["tasks"][name])
            for arm, sar in trial.ARMS.items():
                original = g["search"][arm]
                m = replay_meter(tmp, name, arm, task, original, meter_type)
                got = await trial.site.train(m, "offline", single_epoch_sar=sar)
                require(len(m.rows) == len(m.source), "receipt count")
                for field in [
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ]:
                    require(
                        digest(got[field]) == digest(original[field]), f"{name} {arm} {field} drift"
                    )
                if inspect_run:
                    inspect_run(name, arm, m, got)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if args.export:
        record = collect(trial.OUT)
    else:
        record = json.loads(gzip.decompress((trial.EVIDENCE / "receipts.json.gz").read_bytes()))
    report = audit(record)
    asyncio.run(replay(record))
    if args.export:
        epoch_review.export(record, report, trial.EVIDENCE)
    else:
        require(report == load(trial.EVIDENCE / "summary.json"), "report mismatch")
    print(report["total"])


if __name__ == "__main__":
    main()
