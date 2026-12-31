"""Read-only P1 replay of development answers from the matched 2026-12-28 study."""

import gzip
import json
from collections import defaultdict
from pathlib import Path

from packages.benchmark.materials import digest
from packages.evaluation.comparison import TrialKey, score_text
from packages.evaluation.graders import Grader
from packages.evaluation.iteration import development_progress

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/checkpoints/2026-12-28/skillopt-matched-01"


def follow_first(original, first, panel, fields):
    subset = {k: panel[k] for k in first}
    return development_progress([original, first, subset], fields, first)


def replay_arm(task, run, stored):
    """Pair only cases available at that step. Never promote a hypothetical draft."""
    dev = {k: c for k, c in task["cases"].items() if c["partition"] == "train"}
    grader = Grader(kind="json")
    observed = defaultdict(dict)
    records = []
    versions = {None: task["seed"], **{int(i): v for i, v in run["versions"].items()}}
    parent = None
    original = first = first_step = None
    first_fixed = set()
    for step, expected in zip(stored["training"], stored["development_deltas"], strict=True):
        n = step["round"]
        if step["parent"] != parent or expected["round"] != n:
            raise ValueError("historical step mismatch")
        for row in run["receipts"]:
            uid = row.get("case")
            if row["step"] != n or row["role"] != "target" or row["probe"] or uid not in dev:
                continue
            body = row["system_sha"]
            observed[body][uid, 1] = score_text(
                TrialKey("matched", "development", uid, 1, body),
                digest(dev[uid]),
                grader,
                row["content"],
                dev[uid]["expected_answer"],
            )
        before = observed[digest(versions[parent])]
        after = observed[digest(versions[step.get("candidate", n)])]
        if len(before) != 16 * n:
            raise ValueError("missing historical development answers")
        # All five fields were checked for loss in this historical study.
        fields = set(next(iter(before.values())).fields)
        comparison = development_progress([before, after], fields)
        outcomes = comparison["by_case"]
        lost = {i: d["lost_fields"] for i, d in outcomes.items() if d.get("lost_fields")}
        if (
            sorted(i for i, d in outcomes.items() if d.get("fixed")) != sorted(expected["fixed"])
            or sorted(i for i, d in outcomes.items() if d.get("harmed"))
            != sorted(expected["regressed"])
            or lost != {k: sorted(v) for k, v in expected["lost"].items()}
        ):
            raise ValueError("development evidence diverged from archived decisions")
        m = comparison["vs_original"]
        # Later batches add cases. Follow only the cohort actually observed at
        # first admission. Never count a rejected trial as a retained regression.
        trial_relapse = retained_relapse = None
        if first is not None:
            trial = follow_first(original, first, after, fields)
            relapsed = {i for i, d in trial["by_case"].items() if d.get("first_repair_relapsed")}
            if parent != first_step or relapsed != first_fixed.intersection(expected["regressed"]):
                raise ValueError("unexpected historical repair lineage")
            trial_relapse = trial["first_repairs"]
            kept = observed[digest(versions[step["retained"]])]
            retained_relapse = follow_first(original, first, kept, fields)["first_repairs"]
        elif step["retained"] == n:
            first_step = n
            original, first = dict(before), dict(after)
            first_fixed = set(expected["fixed"])
        records.append(
            {
                "round": n,
                "parent": parent,
                "retained": step["retained"],
                "paired": len(before),
                "fixed": m["fixed"],
                "harmed": m["harmed"],
                "lost_fields": m["harmed_fields"],
                "lost_while_wrong": m["harmed_both_failed"],
                "failed_on_both_distinct_bodies": comparison["consecutive_failures"],
                "candidate_first_repairs": trial_relapse,
                "retained_first_repairs": retained_relapse,
            }
        )
        parent = step["retained"]
    return records


def replay():
    archived = json.loads((ARCHIVE / "summary.json").read_text())
    with gzip.open(ARCHIVE / "receipts.json.gz", "rt") as f:
        data = json.load(f)
    return {
        business: {
            arm: replay_arm(data["plan"]["tasks"][business], data["results"][business][arm], report)
            for arm, report in results["arms"].items()
        }
        for business, results in archived["businesses"].items()
    }


if __name__ == "__main__":
    print(json.dumps(replay(), ensure_ascii=False, indent=2))
