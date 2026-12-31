"""Audit the paired Rewrite trial, including exact offline replay before exporting."""

import argparse
import asyncio
import csv
import gzip
import json
import logging
import tempfile
from collections import Counter

from packages.benchmark import failure_review, failure_study, sar_diagnosis, sar_review, sar_study
from packages.benchmark import rewrite_study as trial
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_review import error_history


def collect(root, *, trial=trial):
    plan = load(root / "plan.json")
    frozen = load(root / "freeze.json")
    require(
        digest(plan) == digest(trial.protocol_for(plan)),
        "protocol drift",
    )
    groups = {}
    for name, task in plan["tasks"].items():
        runs = {a: load(root / name / a / "search.json") for a in trial.ARMS}
        require(digest(trial.freeze(task, runs)) == digest(frozen[name]), "freeze drift")
        for arm, r in runs.items():
            prior = root / name / arm / "prior.json"
            if prior.exists():
                r["pre_interruption_seconds"] = load(prior)["seconds"]
                for retry in r["retries"]:
                    if "request_sha256" not in retry:
                        continue
                    n = retry["before"]
                    source = root.parent / name / arm
                    attempt = load(source / f"call-{n:03}" / "attempt-001.json")
                    require(
                        attempt["request_sha256"] == retry["request_sha256"]
                        and attempt["reserved_micro_cny"] == retry["reserve"],
                        "retry drift",
                    )
                    for row in r["receipts"][: n - 1]:
                        recorded = load(source / f"call-{row['n']:03}" / "meta.json")
                        require(all(row[k] == v for k, v in recorded.items()), "prefix mismatch")
        if frozen[name]["screen"]["open_test"]:
            test = load(root / name / "test" / "test.json")
        else:
            require(not (root / name / "test").exists(), "unsealed without a pair")
            test = {"rows": {}, "receipts": []}
        groups[name] = {"search": runs, "frozen": frozen[name], "test": test}
    return {
        "plan": failure_review.visible(plan, groups),
        "results": groups,
        "seconds": load(root / "elapsed.json")["seconds"],
    }


def followup(states):
    """A fix at the last observed version has no subsequent opportunity to relapse."""
    full = error_history(states)
    observed = error_history(states[:-1])["repaired"]
    require(set(full["relapsed"]) <= set(observed), "relapse without follow-up")
    final = failure_study.errors(states[-1])
    return {
        "repairs_with_followup": observed,
        "relapsed": full["relapsed"],
        "relapsed_still_wrong": sorted(final.intersection(full["relapsed"])),
        "repeated_still_wrong": sorted(final.intersection(full["repeated"])),
    }


def describe(task, run, dev):
    batches, states = sar_diagnosis.observations(run, sar_study.training_task(task))
    path = dev["path"]
    steps = []
    for event in trial.site.events(run):
        cid = event.get("candidate_id")
        _, working = batches[tuple(event["development_execution_ids"])]
        parent = states[event["parent_candidate_id"]]["train"]
        step = {
            "step": event["round"],
            "decision": event["decision"],
            # A post-gate appendix refresh can fail after an official rejection.
            "official_action": event.get("upstream_action"),
            "parent": event["parent_candidate_id"],
            "candidate": cid,
            "working_vs_retained": failure_study.delta(parent, working),
            "selection": event.get("ranking", {}).get("selected_indices", []),
            "gap": event.get("gap"),
            "protection": event.get("protection"),
        }
        if "interruption" in event:
            step["interruption"] = event["interruption"]
        if cid is not None:
            step.update(
                candidate_vs_working=failure_study.delta(working, states[cid]["train"]),
                candidate_vs_retained=failure_study.delta(parent, states[cid]["train"]),
                validation_correct=sum(not wrong for wrong in states[cid]["validation"].values()),
            )
        steps.append(step)
    calls = [c for e in trial.site.events(run) for c in e["calls"]]
    tags = Counter(c["stage"] for c in calls)
    sources = Counter(c["source"] for c in calls if c["stage"] == "analyst")
    require(
        len(calls) == sum(r["role"] == "optimizer" for r in run["receipts"]),
        "missing optimizer receipt",
    )
    if "appendix_protocol" in run["trace"]:
        dev.update(
            training_complete=run["trace"]["training_complete"],
            interruption=run["trace"].get("interruption"),
            development_followup=followup([states[cid]["train"] for cid in path]),
            validation_followup=followup([states[cid]["validation"] for cid in path]),
        )
    validations = [states[cid]["validation"] for cid in path]
    dev.update(
        steps=steps,
        stages=tags,
        reflection=sources,
        rewrite_usage=run["trace"].get("rewrite_usage"),
        validation_history=error_history(validations),
        validation_accepted=[sum(not wrong for wrong in v.values()) for v in validations],
        development_accepted=[
            sum(not wrong for wrong in states[c]["train"].values()) for c in path
        ],
        extra_development=sum(
            len(b["case_ids"]) for b in run["trace"]["batches"] if b["partition"] == "train"
        )
        - 24 * len(states),
        response_issues=[c["response_issue"] for c in calls if "response_issue" in c],
    )


def audit(record, *, trial=trial):
    plan = trial.protocol_for(record["plan"])
    groups = record["results"]
    require(groups.keys() == plan["tasks"].keys(), "missing task")
    report = {"plan_sha256": digest(plan), "seconds": record["seconds"], "businesses": {}}
    require(
        digest(failure_review.visible(plan, groups)) == digest(record["plan"]), "protocol drift"
    )
    totals = Counter()
    for name, g in groups.items():
        task = plan["tasks"][name]
        frozen = trial.freeze(task, g["search"])
        require(digest(frozen) == digest(g["frozen"]), "changed freeze")
        texts = frozen.pop("texts")
        dev = frozen["development"]
        report["businesses"][name] = frozen
        frozen["versions"] = {k: digest(t) for k, t in texts.items()}
        frozen["prior"] = task["prior"]
        for arm, run in g["search"].items():
            if "appendix_protocol" in plan:
                require(
                    run["trace"].get("appendix_protocol") == plan["appendix_protocol"]
                    and run["trace"].get("adapter_protocol") == plan.get("adapter_protocol"),
                    "wrong protection protocol",
                )
            totals.update(dev[arm]["usage"])
            dev[arm]["pre_interruption_seconds"] = run.get("pre_interruption_seconds", 0)
            for retry in run["retries"]:
                if "request_sha256" in retry:
                    require(
                        retry["request_sha256"]
                        == run["receipts"][retry["before"] - 1]["request_sha256"],
                        "changed retry",
                    )

            describe(task, run, dev[arm])
        old, other = (dev[a]["initial"] for a in trial.ARMS)
        common = {i for i in old if not old[i] and not other[i]}
        prior_wrong = failure_study.errors(old) | failure_study.errors(other)
        frozen["common"] = {"cases": len(common), "fields": 120 - len(prior_wrong)}
        for arm, d in dev.items():
            frozen["common"][arm] = {
                "hurt": sorted(k for k in common if d["final"][k]),
                "lost": sorted(failure_study.errors(d["final"]) - prior_wrong),
            }
        test = g["test"]
        if not frozen["screen"]["open_test"]:
            require(not test["rows"] and not test["receipts"], "unexpected test")
            continue
        usage = sar_review.costs(test["receipts"], [])
        totals.update(usage)
        require(usage["micro"] <= sar_study.TEST_CAP and usage["requests"] <= 200, "test budget")
        sealed = sar_review.verify_holdout(task, texts, test)
        require(len(sealed) == 40, "wrong holdout size")
        result = sar_study.summarize(g["search"], texts, test, pair=tuple(trial.ARMS))
        result["seconds"] = test["seconds"]
        result["contrasts"] = sar_review.contrast_scores(name, sealed, texts, test["rows"])
        for arm in trial.ARMS:
            labels = ("original", arm + "-first", arm + "-final")
            snapshots = list(dict.fromkeys(digest(texts[label]) for label in labels))
            series = [
                {i: item["wrong"] for i, item in test["rows"][sha].items()} for sha in snapshots
            ]
            result["arms"][arm]["distinct_snapshots"] = len(series)
            result["arms"][arm]["snapshot_history"] = error_history(series)
            if "appendix_protocol" in plan:
                result["arms"][arm]["snapshot_followup"] = followup(series)
        frozen["acceptance"] = result
    require(
        totals["requests"] <= plan["max_requests"] and totals["micro"] <= plan["max_micro"],
        "over budget",
    )
    report["total"] = dict(totals)
    return report


async def replay(record, *, trial=trial, inspect_run=None, **meter_options):
    with tempfile.TemporaryDirectory() as tmp:
        for name, g in record["results"].items():
            task = sar_study.training_task(record["plan"]["tasks"][name])
            for arm, r in g["search"].items():
                meter = sar_review.replay_meter(tmp, name, arm, task, r, **meter_options)
                got = await trial.train(meter, "offline")
                require(len(meter.rows) == len(meter.source), "missing receipt")
                for field in (
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ):
                    require(digest(got[field]) == digest(r[field]), f"{name} {arm} {field} drift")
                if inspect_run:
                    inspect_run(name, arm, meter, r)


def export_training_paths(record, directory):
    """Show accepted states only. Never read any locked answer for these rows."""
    with (directory / "training-fields.tsv").open("x", encoding="utf-8", newline="") as out:
        table = csv.writer(out, delimiter="\t", lineterminator="\n")
        table.writerow(
            [
                "业务",
                "改法",
                "分区",
                "题号",
                "入选步（0 为起点）",
                "各步错误字段",
                "末稿相对起点修复字段",
                "末稿相对起点丢失字段",
                "曾修好又复发",
            ]
        )
        for name, group in record["results"].items():
            task = sar_study.training_task(record["plan"]["tasks"][name])
            for arm, run in group["search"].items():
                _, states = sar_diagnosis.observations(run, task)
                accepted = [e for e in trial.site.events(run) if e["decision"] == "accepted"]
                path = [None, *(e["candidate_id"] for e in accepted)]
                steps = " → ".join(["0", *(str(e["round"]) for e in accepted)])
                for i, case in task["cases"].items():
                    seq = [set(states[cid][case["partition"]][i]) for cid in path]
                    relapses = error_history([{i: fields} for fields in seq])["relapsed"]
                    table.writerow(
                        [
                            {"course": "报名", "print": "印刷"}[name],
                            arm,
                            {"train": "开发", "validation": "验证"}[case["partition"]],
                            i,
                            steps,
                            " → ".join("、".join(sorted(w)) or "全对" for w in seq),
                            "、".join(sorted(seq[0] - seq[-1])),
                            "、".join(sorted(seq[-1] - seq[0])),
                            "、".join(x.split("/", 1)[1] for x in relapses),
                        ]
                    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    version = parser.add_mutually_exclusive_group()
    version.add_argument("--current", action="store_true", help="Audit rewrite-04")
    version.add_argument("--native", action="store_true", help="Audit rewrite-03")
    version.add_argument("--scoped", action="store_true", help="Audit the post-fix rewrite-02 run")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    archive = trial.EVIDENCE.with_name("rewrite-02") if args.scoped else trial.EVIDENCE
    root = trial.OUT.with_name("rewrite-02") if args.scoped else trial.OUT
    if args.current:
        archive, root = trial.EVIDENCE.with_name("rewrite-04"), trial.OUT.with_name("rewrite-04")
    if args.native:
        archive, root = trial.EVIDENCE.with_name("rewrite-03"), trial.OUT.with_name("rewrite-03")
    record = (
        collect(root / "continued" if (root / "continued").is_dir() else root)
        if args.export
        else json.loads(gzip.decompress((archive / "receipts.json.gz").read_bytes()))
    )
    report = audit(record)
    asyncio.run(replay(record))
    if args.export:
        failure_review.export(record, report, archive)
        if args.scoped or args.native or args.current:
            export_training_paths(record, archive)
    else:
        require(digest(report) == digest(load(archive / "summary.json")), "summary drift")
    print(report["total"])


if __name__ == "__main__":
    main()
