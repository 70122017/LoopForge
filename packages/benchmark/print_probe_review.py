"""Post-training audit only. The reference parser never feeds the optimizer."""

import csv
import difflib
import gzip
import json
from collections import Counter

from packages.benchmark import print_probe as trial
from packages.benchmark.epoch_coverage import printing
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require, write
from packages.optimizers.skillopt_probes import Question, delta

GRADER = trial.site.GRADER


def assess(cases, left, right):
    qs = [Question(k, cases[k]["question"], cases[k]["expected_answer"]) for k in left]
    require(left.keys() == right.keys(), "pair mismatch")
    stats = delta(GRADER, qs, list(left.values()), [right[k] for k in left])
    good = {}
    missed = {}
    for q in qs:
        facts, ref, _ = printing(q.question)
        require(GRADER.grade(json.dumps(ref), q.expected)[0], "label mismatch")
        good[q.key] = facts[4] > 0
        checks = GRADER.passed_checks(right[q.key], q.expected)
        missed[q.key] = [field for field in ref if "/" + field not in checks]
    stats["lost_fields"] = [[k, f[1:]] for k, f in stats["lost_checks"] if f.startswith("/")]
    stats["missed"] = missed
    stats["correct_by_field"] = {f: sum(f not in v for v in missed.values()) for f in ref}
    group = [k for k, v in good.items() if v]
    stats["overlap"] = {
        "correct_quantity": sum("合格" not in missed[k] for k in group),
        "n": len(group),
    }
    return stats


def report(result):
    task, old, _ = trial.source()
    rows = result["receipts"]
    cases = task["cases"]
    prefix = rows[: trial.PREFIX]
    paid = rows[trial.PREFIX :]
    require(
        all(
            a["request_sha256"] == b["request_sha256"] and a["content"] == b["content"]
            for a, b in zip(prefix, old["receipts"][: trial.PREFIX], strict=True)
        ),
        "prefix mismatch",
    )
    require(not any((r["case"] or "").startswith("T") for r in rows), "locked test")
    meta = result["trace"]["proposal_verification"]
    step = result["trace"]["attempts"][0]
    v = step["verification"]
    require(
        v["complete"]
        and result["trace"]["training_complete"]
        and v["sent_to"] == ["merge", "merge"],
        "incomplete verification",
    )
    require(
        sum(x["cost"] for x in rows) == result["peak_uncached_micro_cny"]
        and sum(x["input"] + x["output"] for x in rows) == result["tokens"],
        "billing drift",
    )
    cohorts = {
        "original": prefix,
        "historical": old["receipts"][49:89],
        "verified": [r for r in paid if r["phase"] == "candidate"],
    }
    answers = {
        name: {r["case"]: r["content"] for r in rr if r["case"]} for name, rr in cohorts.items()
    }
    require(
        all(len(rr) == 40 and set(rr) == set(cases) for rr in answers.values()), "missing rollout"
    )
    results = {}
    for name, rr in answers.items():
        results[name] = {}
        for partition in ("D", "V"):
            keys = [k for k in cases if k.startswith(partition)]

            def subset(a, keys=keys):
                return {k: a[k] for k in keys}

            results[name][partition] = assess(cases, subset(answers["original"]), subset(rr))
    for partition in ("D", "V"):
        keys = [k for k in cases if k.startswith(partition)]
        results.setdefault("vs_historical", {})[partition] = assess(
            cases,
            {k: answers["historical"][k] for k in keys},
            {k: answers["verified"][k] for k in keys},
        )
    proposals = {
        digest(s): f"{a['n']}.{i}"
        for a in prefix[40:]
        for i, s in enumerate(json.loads(a["content"])["patch"]["revise_suggestions"], 1)
    }
    development = {k: a for k, a in answers["original"].items() if k.startswith("D")}
    catalog = []
    for item in v["trials"]:
        ident = proposals[digest(item["proposal"])]
        record = {"source": ident, "status": item["status"], "title": item["proposal"].get("title")}
        if "answers" in item:
            stats = assess(cases, development, dict(zip(development, item["answers"], strict=True)))
            require(stats["correct"] == item["development"]["correct"], "grade drift")
            record.update(
                correct=stats["correct"],
                fixed=len(stats["fixed"]),
                regressed=len(stats["regressed"]),
                lost_fields=len(stats["lost_fields"]),
                quantity=stats["correct_by_field"]["合格"],
                overlap=stats["overlap"]["correct_quantity"],
                mixed=item.get("mixed_provisional", {}).get("correct"),
            )
        catalog.append(record)
    require(len(catalog) == len({r["source"] for r in catalog}) == 16, "proposal mismatch")
    require(
        results["verified"]["D"]["correct"] == v["merged"]["development"]["correct"], "merged drift"
    )
    return {
        "plan_sha": digest(trial.protocol()),
        "official_action": step["upstream_action"],
        "retained_id": result["retained"],
        "stop": result["stop"],
        "independent_acceptance": False,
        "replayed": len(prefix),
        "seconds": result["seconds"],
        "retries": len(result["retries"]),
        "requests": len(paid) + len(result["retries"]),
        "phases": dict(Counter(x["phase"] for x in paid)),
        "peak_micro": sum(r["cost"] for r in paid),
        "tokens": {f: sum(r[f] for r in paid) for f in ("input", "output", "cached")},
        "trial_results": catalog,
        "mixed_cases": meta["mixed_cases"],
        "rejections": meta["rejections"],
        "merged_mixed": v["merged"].get("mixed_provisional"),
        "results": results,
        "merged": step["merged_suggestions"],
        "selected": step["selected_suggestions"],
    }


def export():
    path = trial.ARCHIVE
    spec = json.loads((trial.OUT / "plan.json").read_text())
    require(spec == trial.protocol(), "plan mismatch")
    result = json.loads((trial.OUT / "training/search.json").read_text())
    summary = report(result)
    archive = json.dumps({"plan": spec, "result": result}, ensure_ascii=False)
    require(not trial.site.UNSAFE.search(archive), "sensitive archive")
    task, old, _ = trial.source()
    path.mkdir(exist_ok=False)
    write(path / "summary.json", summary)
    (path / "receipts.json.gz").write_bytes(gzip.compress(archive.encode(), mtime=0))
    with (path / "proposals.tsv").open("x", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(summary["trial_results"][0]), delimiter="\t")
        writer.writeheader()
        writer.writerows(summary["trial_results"])
    versions = {
        "original": task["seed"],
        "historical": old["versions"]["1"],
        "verified": result["versions"]["1"],
    }
    write(path / "versions.json", versions)
    (path / "first.diff").write_text(
        "".join(
            difflib.unified_diff(
                versions["historical"].splitlines(True),
                versions["verified"].splitlines(True),
                fromfile="historical",
                tofile="verified",
            )
        )
    )
    with (path / "fields.tsv").open("x", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter="\t")
        writer.writerow(
            ["case", "overlap", "original_errors", "historical_errors", "verified_errors"]
        )
        for k, c in task["cases"].items():
            writer.writerow(
                [
                    k,
                    printing(c["question"])[0][4],
                    *[",".join(summary["results"][v][k[0]]["missed"][k]) for v in versions],
                ]
            )
    print(summary["requests"], summary["peak_micro"], summary["official_action"])


if __name__ == "__main__":
    export()
