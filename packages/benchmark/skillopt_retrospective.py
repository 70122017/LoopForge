"""Offline cross-check of archived SkillOpt trajectories and already released answers.

All observations are paths, not independent experiments. Training-only pilot
forks share earlier calls and are reported separately in README.
"""

import csv
import gzip
import json
from collections import Counter
from pathlib import Path

from packages.benchmark.materials import digest
from packages.evaluation.graders import Grader

ROOT = Path(__file__).resolve().parents[2] / "docs/checkpoints"
OUT = ROOT / "2026-12-28/skillopt-review"
SERIES = {
    "cycles": ("epoch-study", "epoch-repeat", "epoch-pairs"),
    "reflection": (
        "sar-01",
        "failure-only-01",
        "rewrite-01",
        "rewrite-02",
        "rewrite-03",
        "rewrite-04",
        "basis-01",
        "minibatch-01",
        "evidence-01",
    ),
    "transfer": ("paired-skill-01", "rotating-skill-01", "retention-skill-01", "appendix-skill-01"),
    "public": ("banking77-01",),
}
GRADER = Grader(kind="json")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def grade(answer, ref):
    return bool(GRADER.grade(answer, ref)[0]), {
        f for f in GRADER.passed_checks(answer, ref) if f.startswith("/")
    }


def validation(task, run):
    refs = {k: v["expected_answer"] for k, v in task["cases"].items() if k.startswith("V")}
    receipts = iter(r for r in run["receipts"] if str(r.get("case")).startswith("V"))
    batches = {}
    for b in run["trace"]["batches"]:
        if b["partition"] != "validation":
            continue
        candidate = b["candidate_id"]
        h = digest(task["seed"] if candidate is None else run["versions"][str(candidate)])
        check(candidate not in batches, "duplicate validation")
        scores = batches[candidate] = {}
        for value in b["scores"]:
            r = next(receipts, None)
            check(r and r["system_sha"] == h and r["case"] not in scores, "validation drift")
            key = r["case"]
            scores[key] = grade(r["content"], refs[key])
            check(scores[key][0] == value, "validation score drift")
        check(scores.keys() == refs.keys(), "partial validation")
    check(next(receipts, None) is None, "unaccounted validation")
    return batches


def rescore(task, test, texts):
    if not test["receipts"]:
        check(not test["rows"], "scores without receipts")
        return {}
    keys = {k for k in task["cases"] if k.startswith("T")}
    data = {digest(text): {} for text in texts.values()}
    for row in test["receipts"]:
        k, h = row["case"], row["system_sha"]
        check(
            k in keys and row["role"] == "target" and h in data and k not in data[h],
            "unexpected test row",
        )
        ref = task["cases"][k]["expected_answer"]
        ans = row["content"]
        ok, fields = grade(ans, ref)
        saved = test["rows"][h][k]
        check(
            ok == saved["ok"]
            and ans == saved["actual"]
            and fields == {f for f in saved["checks"] if f.startswith("/")},
            "grade drift",
        )
        data[h][k] = (ok, fields)
    check(
        all(set(x) == keys for x in data.values()) and set(data) == set(test["rows"]),
        "partial test",
    )
    return {k: data[digest(v)] for k, v in texts.items()}


def right(x):
    return {i for i, (ok, _) in x.items() if ok}


def compare(before, after):
    check(before.keys() == after.keys(), "not paired")
    fixed = right(after) - right(before)
    hurt = right(before) - right(after)
    lost = sum(len(before[k][1] - after[k][1]) for k in before)
    return {
        "net": len(fixed) - len(hurt),
        "fixed": len(fixed),
        "hurt": len(hurt),
        "lost": lost,
        "clean": bool(fixed and not hurt and not lost),
    }


def path_record(series, study, task, arm, run, ft, scores, batches):
    trace = run["trace"]
    steps = trace["attempts"]
    events = sorted([*steps, *trace.get("slow_updates", [])], key=lambda x: x["round"])
    accepted = [x for x in events if x["decision"] == "accepted"]
    prior = None
    for event in events:
        if "parent_candidate_id" in event:
            check(event["parent_candidate_id"] == prior, "parent mismatch")
        if event["decision"] == "accepted":
            prior = event["candidate_id"]
    check(prior == run["retained"], "retained mismatch")

    def text(e):
        return run["versions"][str(e["candidate_id"])]

    if accepted:
        check(
            ft[arm + "-first"] == text(accepted[0]) and ft[arm + "-final"] == text(accepted[-1]),
            "snapshot drift",
        )
    else:
        check(ft.get(arm + "-final", ft["original"]) == ft["original"], "unexpected draft")
    complete = trace.get(
        "training_complete", run["stop"] in {"max_rounds_reached", "target_reached"}
    )
    status = (
        "incomplete"
        if not complete
        else "not_tested"
        if not scores
        else "no_selection"
        if not accepted
        else "paired"
    )
    row = {
        "series": series,
        "study": study,
        "task": task,
        "arm": arm,
        "status": status,
        "stop": run["stop"],
        "rounds": len(steps),
        "accepted_steps": ",".join(str(e["round"]) for e in accepted),
        "has_slow_update": bool(trace.get("slow_updates")),
        "validation_accepts": len(accepted),
        "validation_hurt": sum(bool(e["validation"]["regressed"]) for e in accepted),
        "validation_lost": sum(
            any(
                f.startswith("/") for loss in e["validation"]["lost_checks"] for f in loss["fields"]
            )
            for e in accepted
        ),
    }
    row["validation_answers"] = sum(len(v) for v in batches.values())
    if None in batches:
        v = batches[None]
        for e in accepted:
            candidate = batches[e["candidate_id"]]
            delta = compare(v, candidate)
            check(delta["hurt"] == len(e["validation"]["regressed"]), "validation regression drift")
            check(
                delta["lost"]
                == sum(
                    f.startswith("/")
                    for loss in e["validation"]["lost_checks"]
                    for f in loss["fields"]
                ),
                "validation field drift",
            )
            v = candidate
        row.update({"v_final_" + k: x for k, x in compare(batches[None], v).items()})
    if status != "paired":
        return row
    seed, first, final = (scores[k] for k in ("original", arm + "-first", arm + "-final"))
    changed = ft[arm + "-first"] != ft[arm + "-final"]
    row.update(
        size=len(seed),
        seed=len(right(seed)),
        first=len(right(first)),
        final=len(right(final)),
        changed=changed,
    )
    for label, x, y in (("first", seed, first), ("final", seed, final), ("later", first, final)):
        row.update({label + "_" + k: v for k, v in compare(x, y).items()})
    if changed:
        fixed = right(first) - right(seed)
        row.update(first_repairs=len(fixed), missing_at_end=len(fixed - right(final)))
    row["last_hurt_cases"] = ",".join(sorted(right(seed) - right(final)))
    row["last_lost_check_count_on_seed_errors"] = sum(
        len(seed[k][1] - final[k][1]) for k in seed.keys() - right(seed)
    )
    early = [e for e in accepted if e["round"] <= 2]
    second_text = text(early[-1]) if early else ft["original"]
    explicit = arm + "-r2"
    if explicit in ft:
        check(ft[explicit] == second_text, "second snapshot drift")
    source = (
        explicit if explicit in ft else next((k for k, v in ft.items() if v == second_text), None)
    )
    row.update(
        r2_source=source or "unmeasured",
        r2_has_selection=bool(early),
        r2_changed=second_text != ft[arm + "-final"],
        r2_explicit=explicit in ft,
    )
    if source is not None:
        second = scores[source]
        row.update(r2=len(right(second)))
        row.update({"after2_" + k: v for k, v in compare(second, final).items()})
    return row


def summarize(rows):
    paired = [r for r in rows if r["status"] == "paired"]
    changed = [r for r in paired if r["changed"]]
    measurable = [r for r in paired if "r2" in r]
    early = [r for r in measurable if r["r2_has_selection"]]
    return {
        "study_task_pairs_tested": len({(r["study"], r["task"]) for r in paired}),
        "clean_validation_failed_on_test": sum(
            r["v_final_clean"] and not r["final_clean"] for r in paired
        ),
        "clean_validation_hurt_on_test": sum(
            r["v_final_clean"] and r["final_hurt"] > 0 for r in paired
        ),
        "improved_but_lost_after_first": sum(
            r["later_net"] > 0 and r["later_lost"] > 0 for r in changed
        ),
        "clean_first_and_final": sum(r["first_clean"] and r["final_clean"] for r in paired),
        "hidden_field_losses": sum(not r["final_hurt"] and r["final_lost"] > 0 for r in paired),
        "r2_explicit": sum(r["r2_explicit"] for r in paired),
        "r2_still_same": sum(not r["r2_changed"] for r in paired),
        "r2_changed_final_pass": sum(r["r2_changed"] and r["final_clean"] for r in early),
        "validation_answers": sum(r["validation_answers"] for r in rows),
        "r2_unmeasured": len(paired) - len(measurable),
        "r2_changed_early": sum(r["r2_changed"] and r["r2_has_selection"] for r in paired),
        "r2_measured_early": len(early),
        "r2_first_later": len(measurable) - len(early),
        "paths": len(rows),
        "status": dict(Counter(r["status"] for r in rows)),
        "accepted_steps_all": sum(r["validation_accepts"] for r in rows),
        "accepted_steps_hurt": sum(r["validation_hurt"] for r in rows),
        "accepted_steps_lost": sum(r["validation_lost"] for r in rows),
        "changed_after_first": len(changed),
        "first_repairs_with_followup": sum(r["first_repairs"] for r in changed),
        "missing_at_end": sum(r["missing_at_end"] for r in changed),
        **{
            label: {
                "n": len(group),
                "positive": sum(r[label + "_net"] > 0 for r in group),
                "negative": sum(r[label + "_net"] < 0 for r in group),
                "tie": sum(r[label + "_net"] == 0 for r in group),
                "any_hurt": sum(r[label + "_hurt"] > 0 for r in group),
                "any_field_loss": sum(r[label + "_lost"] > 0 for r in group),
                "clean": sum(r[label + "_clean"] for r in group),
            }
            for label, group in (
                ("first", paired),
                ("final", paired),
                ("later", changed),
                ("v_final", paired),
                ("after2", [r for r in early if r["r2_changed"]]),
            )
        },
    }


def audit():
    rows = []
    sizes = {}
    for series, studies in SERIES.items():
        for study in studies:
            (file,) = ROOT.glob(f"*/{study}/receipts.json.gz")
            with gzip.open(file, "rt") as f:
                raw = json.load(f)
            sizes[study] = 0
            for task, g in raw["results"].items():
                t = raw["plan"]["tasks"][task]
                ft = g["frozen"]["texts"] if "frozen" in g else raw["frozen"][task]
                check(t["seed"] == ft["original"], "original mismatch")
                scores = rescore(t, g["test"], ft)
                sizes[study] += len(g["test"]["receipts"])
                for arm, run in g.get("search", g).items():
                    if "trace" in run:
                        rows.append(
                            path_record(
                                series, study, task, arm, run, ft, scores, validation(t, run)
                            )
                        )
    return rows, {
        "test_answers_total": sum(sizes.values()),
        "rescored_test_answers": sizes,
        "all": summarize(rows),
        "tasks": {
            k: summarize([r for r in rows if r["task"] == k])
            for k in sorted({r["task"] for r in rows})
        },
        "series": {k: summarize([r for r in rows if r["series"] == k]) for k in SERIES},
    }


if __name__ == "__main__":
    rows, summary = audit()
    OUT.mkdir(exist_ok=True, parents=True)
    with (OUT / "paths.tsv").open("w", encoding="utf-8-sig", newline="") as f:
        table = csv.DictWriter(
            f,
            fieldnames=list(dict.fromkeys(k for row in rows for k in row)),
            delimiter="\t",
            lineterminator="\n",
        )
        table.writeheader()
        table.writerows(rows)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(summary["all"])
