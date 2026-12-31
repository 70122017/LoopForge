"""Local appraisal of the new branch, keeping billed and replayed inputs separate."""

import asyncio
import csv
import difflib
import gzip
import json
import logging
import tempfile
from collections import Counter
from pathlib import Path

from packages.benchmark import print_field_merge as run
from packages.benchmark import print_round2_review as prior
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write


def audit(spec, result):
    rows = result["receipts"]
    require(spec == {**run.protocol(), "boundary": rows[0]["request_sha256"]}, "wrong protocol")
    old = run.history()
    require(
        result["merges"] == [801, 802, 803]
        and rows[0]["request_sha256"] != old["receipts"][run.REUSED]["request_sha256"],
        "wrong branch",
    )
    check = result["trace"]["attempts"][1]["verification"]
    frozen = old["trace"]["attempts"][1]["verification"]
    require(
        len(check["trials"]) == 11
        and [{k: v for k, v in t.items() if k != "changes"} for t in check["trials"]]
        == frozen["trials"]
        and check["parent_mixed_answers"] == frozen["parent_mixed_answers"],
        "changed trials",
    )
    # Recover the full accounting span used by the existing second-step audit.
    combined = {**result, "receipts": old["receipts"][: run.REUSED] + rows}
    summary = prior.audit(combined)
    previous = prior.audit(old)
    cost = sum(r["cost"] for r in rows)
    count = len(rows) + len(result["retries"])
    require(
        count <= run.LIMIT
        and cost <= run.CAP
        and all(r["before"] > run.PREFIX for r in result["retries"]),
        "budget drift",
    )
    summary.update(
        plan_sha=digest(spec),
        requests=count,
        peak_micro=cost,
        replayed=run.PREFIX,
        tokens={k: sum(r[k] for r in rows) for k in ("input", "output", "cached")},
        phases=dict(Counter(r["phase"] for r in rows)),
        previous=previous["candidate_vs_first"],
        previous_follow_up=previous["follow_up"],
    )
    if "candidate_vs_first" in summary:
        cases = run.first.source()[0]["cases"]

        def draft(items):
            return prior.cohort([r for r in items if r["phase"] == "candidate"], cases)

        summary["new_vs_previous"] = prior.compare(cases, draft(old["receipts"]), draft(rows))
        require(len([r for r in rows if r["case"] == "M4"]) == 1, "mixed count")
    return summary


def verify(spec, result):
    with tempfile.TemporaryDirectory() as tmp:
        replay = asyncio.run(run.offline(Path(tmp) / "review", spec, result["receipts"]))
    require(
        all(replay[k] == result[k] for k in ("trace", "versions", "retained", "stop", "merges"))
        and len(replay["receipts"]) == len(result["receipts"]),
        "offline replay drift",
    )
    return audit(spec, result)


def export():
    spec = load(run.OUT / "plan.json")
    result = load(run.OUT / "training/search.json")
    summary = verify(spec, result)
    raw = json.dumps({"plan": spec, "result": result}, ensure_ascii=False)
    require(not run.first.site.UNSAFE.search(raw), "unsafe content")
    folder = run.ARCHIVE
    folder.mkdir(exist_ok=False)
    write(folder / "summary.json", summary)
    (folder / "receipts.json.gz").write_bytes(gzip.compress(raw.encode(), mtime=0))
    versions = result["versions"]
    (folder / "retained.md").write_text(versions[str(result["retained"])])
    if "candidate_vs_first" in summary:
        (folder / "second.diff").write_text(
            "".join(
                difflib.unified_diff(
                    versions["1"].splitlines(True),
                    versions["2"].splitlines(True),
                    fromfile="first",
                    tofile="field-merge",
                )
            )
        )
        with (folder / "fields.tsv").open("x", encoding="utf-8", newline="") as f:
            out = csv.writer(f, delimiter="\t", lineterminator="\n")
            out.writerow(
                [
                    "case",
                    "original_errors",
                    "first_errors",
                    "previous_candidate_errors",
                    "new_candidate_errors",
                    "retained_errors",
                ]
            )
            seed = {r["case"]: r["content"] for r in run.second.original()["receipts"][:40]}
            for key, case in run.first.source()[0]["cases"].items():
                missed = run.first.site.GRADER.wrong_fields(seed[key], case["expected_answer"])
                out.writerow(
                    [
                        key,
                        ",".join(missed),
                        *[
                            ",".join(summary[stage][key[0]]["missed"][key])
                            for stage in (
                                "first",
                                "previous",
                                "candidate_vs_first",
                                "retained_vs_first",
                            )
                        ],
                    ]
                )
    print(summary["requests"], summary["peak_micro"], summary["decision"])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    export()
