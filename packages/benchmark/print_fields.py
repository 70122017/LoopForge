"""Offline shadow rendering at both archived print steps. No live transport."""

import asyncio
import csv
import gzip
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import print_probe as first
from packages.benchmark import print_round2 as second
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require, write
from packages.optimizers.skillopt_probes import ProposalTrials

ARCHIVE = first.ARCHIVE.with_name("print-fields-01")


def _wrong(expected, answers):
    """Independent check on the five flat, typed fields in these frozen receipts."""
    result = {"whole": [], **{"/" + key: [] for key in expected[0]}}
    for i, (ref, text) in enumerate(zip(expected, answers, strict=True), 1):
        answer = json.loads(text)
        require(ref.keys() == answer.keys() and len(ref) == 5, "unexpected schema")
        if digest(answer) != digest(ref):
            result["whole"].append(f"D{i}")
        for k in ref:
            if digest(answer[k]) != digest(ref[k]):
                result["/" + k].append(f"D{i}")
    return result


def _audit_step(check, expected, before, candidate, previews):
    parent = _wrong(expected, before)
    trials = check["trials"]
    require(check["complete"] and all(t["status"] == "measured" for t in trials), "missing trials")
    summary = check.pop("field_evidence")
    errors = {}
    table = []
    for n, row in enumerate([*trials, check["merged"]], 1):
        single = n <= len(trials)
        wrong = _wrong(expected, row["answers"] if single else candidate)
        changes = row.pop("changes")["development"]
        if single:
            errors[n] = wrong
        require(set(changes["fields"]) == set(parent) - {"whole"}, "field names")
        for name, missed in parent.items():
            data = changes if name == "whole" else changes["fields"][name]
            require(
                data["fixed"] == [k for k in missed if k not in wrong[name]]
                and data["regressed"] == [k for k in wrong[name] if k not in missed],
                "paired change drift",
            )
        table.append(
            {
                "trial": n if single else "merged",
                "title": row["proposal"]["title"] if single else "历史合并稿",
                "changes": changes,
            }
        )
    for proof, ids in [(summary, list(errors)), *((p["summary"], p["ids"]) for p in previews)]:
        scope = proof["scope"]
        require(
            ids == [i for i, t in enumerate(trials, 1) if scope == "all" or scope in t["sources"]],
            "scope",
        )
        require(proof["distinct_tested_changes"] == len(ids) and ids, "coverage")
        left = {
            name: [k for k in missed if all(k in errors[i][name] for i in ids)]
            for name, missed in parent.items()
        }
        whole = left.pop("whole")
        require(
            proof["development"]["never_fixed"]
            == {"whole": whole, "fields": {k: v for k, v in left.items() if v}},
            "unresolved drift",
        )
    return {"summary": summary, "trials": table}


async def audit(tmp):
    data = json.loads(gzip.decompress((second.ARCHIVE / "receipts.json.gz").read_bytes()))
    require(data["plan"] == second.protocol(), "protocol drift")
    old = data["result"]
    prefix = second.original()["receipts"]
    receipts = prefix + old["receipts"]
    merges = [r["n"] for r in receipts if r["phase"] == "merge"]
    previews = []
    cases = first.source()[0]["cases"]
    dev = [f"D{i:02d}" for i in range(1, 25)]
    expected = [json.loads(cases[k]["expected_answer"]) for k in dev]

    class Preview(ProposalTrials):
        def merge_context(self, stage, system):
            updated = super().merge_context(stage, system)
            summary, table = map(json.loads, updated.split("\n")[-2:])
            require(
                stage == "merge"
                and not any(c["question"] in updated for k, c in cases.items() if k not in dev),
                "held-out data",
            )
            for item in table:
                source = self.record["trials"][item["trial"] - 1]
                require(
                    item["proposal"] == source["proposal"]
                    and all(
                        item[g]["changes"] == values for g, values in source["changes"].items()
                    ),
                    "render drift",
                )
            original = first.archived_context(self.record["trials"], system)
            previews.append(
                {
                    "request": merges[len(previews)],
                    "step": self.run.current_round,
                    "ids": [t["trial"] for t in table],
                    "summary": summary,
                    "old_bytes": len(original.encode()),
                    "new_bytes": len(updated.encode()),
                    "preview_sha256": digest(updated),
                }
            )
            # Only this original prompt may consume the matching historical reply.
            return original

    async def deny(*args, **kwargs):
        raise AssertionError("network disabled")

    with (
        patch.object(first, "ArchivedTrials", Preview),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", deny),
    ):
        result = await second.run(tmp / "offline", replay=old["receipts"])
    require(len(previews) == len(merges) == 5 and len(result["receipts"]) == 338, "replay length")

    def answers(rows):
        values = {r["case"]: r["content"] for r in rows if r["case"] in dev}
        return [values[k] for k in dev]

    before = answers(prefix[:40])
    steps = []
    for i, attempt in enumerate(result["trace"]["attempts"], 1):
        candidate = answers(r for r in receipts if r["step"] == i and r["phase"] == "candidate")
        steps.append(
            _audit_step(
                attempt["verification"],
                expected,
                before,
                candidate,
                [p for p in previews if p["step"] == i],
            )
        )
        before = candidate
    require(
        all(result[k] == old[k] for k in ("trace", "versions", "retained", "stop")),
        "old path drift",
    )
    return {
        "matched": len(receipts),
        "new_requests": 0,
        "shadow_only": True,
        "steps": steps,
        "previews": previews,
    }


def export(report, directory):
    directory.mkdir(parents=True, exist_ok=True)
    write(directory / "summary.json", report)
    with (directory / "fields.tsv").open("x", encoding="utf-8", newline="") as f:
        out = csv.writer(f, delimiter="\t", lineterminator="\n")
        out.writerow(["轮", "建议", "标题", "项目", "父稿错误数", "修复", "误伤", "仍错"])
        for n, step in enumerate(report["steps"], 1):
            baseline = step["summary"]["development"]
            for item in step["trials"]:
                delta = item["changes"]
                for name, diff in [("whole", delta), *delta["fields"].items()]:
                    missed = (baseline if name == "whole" else baseline["fields"][name])[
                        "parent_wrong"
                    ]
                    left = [k for k in missed if k not in diff["fixed"]]
                    out.writerow(
                        [
                            n,
                            item["trial"],
                            item["title"],
                            name,
                            len(missed),
                            ",".join(diff["fixed"]),
                            ",".join(diff["regressed"]),
                            ",".join(left),
                        ]
                    )


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as tmp:
        report = asyncio.run(audit(Path(tmp)))
    if (ARCHIVE / "summary.json").exists():
        require(report == json.loads((ARCHIVE / "summary.json").read_text()), "report drift")
    else:
        export(report, ARCHIVE)
