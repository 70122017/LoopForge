"""Audit actual second-round outputs locally without changing the SkillOpt decision."""

import csv
import difflib
import gzip
import json
from collections import Counter

from packages.benchmark import print_round2 as run
from packages.benchmark.materials import digest, load
from packages.benchmark.print_probe_review import assess
from packages.benchmark.skillopt_refund import require, write


def cohort(rows, cases):
    answers = {row["case"]: row["content"] for row in rows}
    require(
        len(rows) == len(answers) == 40 and answers.keys() == cases.keys(),
        "incomplete or duplicate batch",
    )
    return answers


def compare(cases, left, right):
    return {
        p: assess(
            cases,
            {k: left[k] for k in cases if k.startswith(p)},
            {k: right[k] for k in cases if k.startswith(p)},
        )
        for p in ("D", "V")
    }


def follow_up(previous, change):
    return {
        "repaired_damage": [k for k in previous["regressed"] if k in change["fixed"]],
        "preserved_repairs": [k for k in previous["fixed"] if k not in change["regressed"]],
        "relapse": [k for k in previous["fixed"] if k in change["regressed"]],
        "recovered_fields": [
            [k, f] for k, f in previous["lost_fields"] if f not in change["missed"][k]
        ],
        "unrecovered_fields": [
            [k, f] for k, f in previous["lost_fields"] if f in change["missed"][k]
        ],
        "lost_previous_field_gains": [
            [k, f[1:]]
            for k, f in previous["restored_checks"]
            if f.startswith("/") and f[1:] in change["missed"][k]
        ],
    }


def trial_table(cases, parent, previous, step):
    """Score each actually measured trial against the same first-round answers."""
    dev = {k: parent[k] for k in cases if k.startswith("D")}
    table = []
    for i, t in enumerate(step.get("verification", {}).get("trials", []), 1):
        row = {"trial": i, "title": t["proposal"].get("title", ""), "status": t["status"]}
        if "answers" in t:
            stats = assess(cases, dev, dict(zip(dev, t["answers"], strict=True)))
            require(stats["correct"] == t["development"]["correct"], "standalone drift")
            follow = follow_up(previous, stats)
            row.update(
                correct=stats["correct"],
                fixed=len(stats["fixed"]),
                regressed=len(stats["regressed"]),
                lost_fields=len(stats["lost_fields"]),
                D03=int("D03" in stats["fixed"]),
                D21=int("D21" in stats["fixed"]),
                recovered_reviews=len(follow["recovered_fields"]),
                kept_nine=len(follow["preserved_repairs"]),
                quantity=stats["correct_by_field"]["合格"],
                mixed=t.get("mixed_provisional", {}).get("correct"),
            )
        table.append(row)
    return table


def audit(result):
    original = run.original()
    task = run.first.source()[0]
    cases = task["cases"]
    tr = result["trace"]
    rows = result["receipts"]
    require(
        result["stopped_before_third"]
        and len(tr["attempts"]) == 2
        and tr["training_complete"]
        and tr["selection"] == "skillopt.evaluate_gate:hard",
        "unfinished",
    )
    step = tr["attempts"][1]
    require(
        step["parent_candidate_id"] == 1
        and result["versions"]["1"] == original["versions"]["1"]
        and rows[0]["request_sha256"] == run.protocol()["next_request"]
        and all(
            x["step"] == 2
            and x["n"] == i
            and x["model"] == run.first.site.MODEL
            and (
                not x["case"]
                or (x["case"] in cases and (x["phase"] == "candidate" or x["case"].startswith("D")))
                or x["case"] == "M4"
            )
            for i, x in enumerate(rows, run.PREFIX + 1)
        ),
        "wrong parent, step or partition",
    )
    cost = sum(x["cost"] for x in rows)
    tokens = {k: sum(x[k] for x in rows) for k in ("input", "output", "cached")}
    require(
        len(rows) + len(result["retries"]) <= run.MAX_CALLS
        and cost
        == result["peak_uncached_micro_cny"] - original["peak_uncached_micro_cny"]
        <= run.CAP
        and tokens["input"] + tokens["output"] == result["tokens"] - original["tokens"],
        "ledger mismatch",
    )
    summary = {
        "plan_sha": digest(run.protocol()),
        "requests": len(rows) + len(result["retries"]),
        "retries": len(result["retries"]),
        "tokens": tokens,
        "peak_micro": cost,
        "seconds": result["seconds"],
        "phases": dict(Counter(x["phase"] for x in rows)),
        "retained": result["retained"],
        "decision": step["decision"],
        "action": step.get("upstream_action"),
        "independent_acceptance": False,
        "feedback": step["combination_feedback"],
        "trial_status": dict(
            Counter(x["status"] for x in step.get("verification", {}).get("trials", []))
        ),
    }
    old = original["receipts"]
    seed = cohort(old[:40], cases)
    parent = cohort([x for x in old if x["phase"] == "candidate"], cases)
    summary["first"] = compare(cases, seed, parent)
    summary["trials"] = trial_table(cases, parent, summary["first"]["D"], step)
    measured = [x for x in rows if x["phase"] == "candidate"]
    kept = parent
    if measured:
        draft = cohort(measured, cases)
        comparison = summary["candidate_vs_first"] = compare(cases, parent, draft)
        summary["candidate_vs_seed"] = compare(cases, seed, draft)
        check = step["verification"]
        require(
            check["complete"]
            and check["merged"]["development"]["correct"] == comparison["D"]["correct"],
            "candidate mismatch",
        )
        summary["mixed_provisional"] = check["merged"].get("mixed_provisional")
        summary["follow_up"] = {
            k: follow_up(summary["first"][k], comparison[k]) for k in ("D", "V")
        }
        require(
            (result["retained"] == step["candidate_id"]) == (step["decision"] == "accepted"),
            "selection drift",
        )
        if step["decision"] == "accepted":
            kept = draft
    else:
        require(result["retained"] == 1, "unmeasured candidate")
    summary["retained_vs_first"] = compare(cases, parent, kept)
    summary["retained_vs_seed"] = compare(cases, seed, kept)
    return summary


def export():
    plan = load(run.OUT / "plan.json")
    require(plan == run.protocol(), "wrong plan")
    result = load(run.OUT / "training/search.json")
    summary = audit(result)
    folder = run.ARCHIVE
    raw = json.dumps({"plan": plan, "result": result}, ensure_ascii=False)
    require(not run.first.site.UNSAFE.search(raw), "unsafe record")
    folder.mkdir(exist_ok=False)
    write(folder / "summary.json", summary)
    (folder / "receipts.json.gz").write_bytes(gzip.compress(raw.encode(), mtime=0))
    with (folder / "proposals.tsv").open("x", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "trial",
                "title",
                "status",
                "correct",
                "fixed",
                "regressed",
                "lost_fields",
                "D03",
                "D21",
                "recovered_reviews",
                "kept_nine",
                "quantity",
                "mixed",
            ],
            delimiter="\t",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(summary["trials"])
    versions = result["versions"]
    write(folder / "versions.json", {"original": run.first.source()[0]["seed"], **versions})
    if "2" in versions:
        (folder / "second.diff").write_text(
            "".join(
                difflib.unified_diff(
                    versions["1"].splitlines(True),
                    versions["2"].splitlines(True),
                    fromfile="first",
                    tofile="candidate",
                )
            )
        )
    seed = {x["case"]: x["content"] for x in run.original()["receipts"][:40]}
    (folder / "retained.md").write_text(versions[str(result["retained"])])
    with (folder / "fields.tsv").open("x", encoding="utf-8") as f:
        out = csv.writer(f, delimiter="\t", lineterminator="\n")
        out.writerow(
            ["case", "original_errors", "first_errors", "candidate_errors", "retained_errors"]
        )
        for k, c in run.first.source()[0]["cases"].items():
            before = summary["first"][k[0]]
            origin = run.first.site.GRADER.wrong_fields(
                seed[k],
                c["expected_answer"],
            )
            out.writerow(
                [
                    k,
                    ",".join(origin),
                    ",".join(before["missed"][k]),
                    ",".join(summary["candidate_vs_seed"][k[0]]["missed"][k])
                    if "candidate_vs_seed" in summary
                    else "n/a",
                    ",".join(summary["retained_vs_seed"][k[0]]["missed"][k]),
                ]
            )
    print(summary["requests"], summary["peak_micro"], summary["decision"])


if __name__ == "__main__":
    export()
