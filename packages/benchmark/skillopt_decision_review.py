"""Offline only. Replay archived requests exactly, then inspect NEW input data without dispatch."""

import csv
import gzip
import json
from collections import defaultdict
from copy import deepcopy
from types import SimpleNamespace

from packages.benchmark import print_field_merge as run
from packages.benchmark import print_field_merge_review, print_round2_review
from packages.benchmark.skillopt_refund import ROOT, require
from packages.evaluation.graders import Grader
from packages.optimizers.skillopt_decisions import (
    decision_context,
    development_snapshot,
    field_score,
)
from packages.optimizers.skillopt_probes import ProposalTrials

GRADER = Grader(kind="json")
ARCHIVE = run.ARCHIVE.with_name("decision-evidence-01")


def check_accepted():
    """Check our field diagnostic against the official actions and paired field histories."""
    results = {}
    for batch in ("rewrite-04", "basis-01", "minibatch-01", "evidence-01"):
        folder = next((ROOT / "docs/checkpoints").glob(f"*/{batch}"))
        with gzip.open(folder / "receipts.json.gz") as fd:
            archive = json.load(fd)["results"]
        groups = defaultdict(list)
        with (folder / "training-fields.tsv").open(encoding="utf-8") as fd:
            for line in csv.DictReader(fd, delimiter="\t"):
                if line["分区"] == "验证":
                    groups[line["业务"], line["改法"]].append(line)
        accepted = []
        for (task, arm), rows in groups.items():
            name = {"报名": "course", "印刷": "print"}[task]
            trace = archive[name]["search"][arm]["trace"]
            steps = [e for e in trace["attempts"] if e["decision"] == "accepted"]
            expected = [0, *(e["round"] for e in steps)]
            require(
                len(rows) == 16
                and all(
                    list(map(int, row["入选步（0 为起点）"].split(" → "))) == expected
                    for row in rows
                ),
                "step mismatch",
            )
            missed = [
                [
                    set() if v == "全对" else set(v.split("、"))
                    for v in row["各步错误字段"].split(" → ")
                ]
                for row in rows
            ]
            for i, event in enumerate(steps):
                before, after = [[v[j] for v in missed] for j in (i, i + 1)]
                lost = sum(len(b - a) for a, b in zip(before, after, strict=True))
                change = sum(map(len, before)) - sum(map(len, after))
                gain = sum(not f for f in after) - sum(not f for f in before)
                val = event["validation"]
                require(
                    gain == len(val["fixed"]) - len(val["regressed"]) > 0
                    and event["upstream_action"].startswith("accept")
                    and lost == sum(f != "$" for c in val["lost_checks"] for f in c["fields"]),
                    "gate or field mismatch",
                )
                accepted.append((lost, change))
        results[batch] = {
            "accepted": len(accepted),
            "with_field_loss": sum(n > 0 for n, _ in accepted),
            "with_loss_and_net_field_gain": sum(n > 0 and gain > 0 for n, gain in accepted),
        }
    return results


def preview(step, train, original, current, validation):
    # Never supply a model client or grader access to validation during the preview.
    p = ProposalTrials(
        None, SimpleNamespace(mixed_case_count=0), train, [], GRADER, None, None, None, False
    )
    p.base = current
    p.record = step["verification"]
    step["working_development"] = development_snapshot(p.development, current, original, GRADER)
    needed = p.prepare_pool(step["merged_suggestions"])
    # Old receipts contain the aggregate draft, not independent tests of the new wording.
    for row in p.record["pool_trials"]:
        row["status"] = "missing_historical_measurement"
    p.finish_pool()
    views = {}
    for stage in ("analyst", "merge", "lr_autonomous", "ranking", "rewrite"):
        text = decision_context(step, stage, True)
        require(not any(q in text for q in validation), "held-out question")
        facts = json.loads(text.splitlines()[-1])
        require(facts["current"]["failed"] == step["working_development"]["failed"], "stale count")
        if "pool" in facts:
            for item in facts["pool"]:
                if item["source"] == "pool_trials":
                    require("development" not in item, "unobserved proposal given a grade")
        views[stage] = facts
    require(
        [r["index"] for r in views["rewrite"]["pool"]] == step["ranking"]["selected_indices"],
        "selected order changed",
    )
    return {
        "step": step["round"],
        "current_failed": views["analyst"]["current"]["failed"],
        "counterexamples": list(views["analyst"]["current"]["counterexamples_to_check"]),
        "raw_trials": len(p.record["trials"]),
        "needs_independent_tests": needed,
        "raw_unresolved": views["rewrite"]["never_fixed_by_raw_trials"],
        "preview_only": step["decision_inputs"],
    }


def audit():
    with gzip.open(run.ARCHIVE / "receipts.json.gz") as fd:
        data = json.load(fd)
    result = data["result"]
    old = print_field_merge_review.verify(data["plan"], result)
    cases = run.first.source()[0]["cases"]
    rows = run.second.original()["receipts"]
    cohort = print_round2_review.cohort
    answers = [
        cohort(rows[:40], cases),
        *[
            cohort([r for r in records if r["phase"] == "candidate"], cases)
            for records in (rows, result["receipts"])
        ],
    ]
    dev = [k for k in cases if k.startswith("D")]
    val = [k for k in cases if k.startswith("V")]
    train = [SimpleNamespace(**cases[k]) for k in dev]
    scores = []
    for group in answers:
        split = {}
        for keys in (dev, val):
            per_case = []
            for k in keys:
                ref = cases[k]["expected_answer"]
                passed = GRADER.passed_checks(group[k], ref)
                hard = int(GRADER.grade(group[k], ref)[0])
                soft = field_score(GRADER, ref, passed, hard)
                a, b = json.loads(group[k]), json.loads(ref)
                require(
                    a.keys() == b.keys()
                    and len(b) == 5
                    and soft == sum(type(a[f]) is type(v) and a[f] == v for f, v in b.items()) / 5,
                    "leaf score drift",
                )
                per_case.append((hard, round(soft * 5)))
            split[keys[0][0]] = {
                "whole_correct": sum(a for a, _ in per_case),
                "fields_correct": sum(b for _, b in per_case),
                "fields": len(keys) * 5,
            }
        scores.append(split)
    previews = []
    for n, step in enumerate(deepcopy(result["trace"]["attempts"])):
        previews.append(
            preview(
                step,
                train,
                [answers[0][k] for k in dev],
                [answers[n][k] for k in dev],
                [cases[k]["question"] for k in val],
            )
        )
    return {
        "archived_matches": old["replayed"] + old["requests"],
        "new_requests": 0,
        "archived_gate": old["action"],
        "archived_retained": old["retained"],
        "diagnostics": dict(zip(("seed", "first", "candidate"), scores, strict=True)),
        "previews": previews,
        "historical_gates": check_accepted(),
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
