"""Read-only comparison of recorded answers, Bundle.score, and the legacy scoring callback."""

import argparse
import asyncio
import csv
import gzip
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

from packages.benchmark import skillopt_candidates as study
from packages.benchmark.skill_diagnostic_review import group
from packages.evaluation.comparison import Candidate, Plan, fingerprint
from packages.evaluation.evidence import (
    Projection,
    Receipt,
    database_values,
    freeze_cases,
    partition_plan,
    score_batch,
)
from packages.evaluation.skill_bundle import Bundle, encode
from packages.loop_core.runner import LoopRunner
from scripts import skill_delivery, skill_report


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


async def callback(grader, cases, executions, candidate=1, *, run=None):
    """Real local callback. Only DB writes and progress logging are replaced."""
    db = NS(get=lambda *_: run, add=lambda *_: None, commit=lambda: None)
    return await LoopRunner._score_executions(
        NS(_log=lambda *_: None),
        db,
        executions,
        NS(metrics=[NS(name="accuracy")]),
        None,
        cases,
        candidate_id=candidate,
        metric_definitions={"accuracy": NS(id=1, config=grader.model_dump())},
    )


def fixture(root, business, tasks):
    cfg = {
        "version": 1,
        "business": business,
        "model": study.runner.site.MODEL,
        "repeats": 2,
        "grader": "json",
    }
    (root / "config.yaml").write_text(encode(cfg))
    (root / "SKILL.md").write_text("---\nname: replay\ndescription: offline\n---\nreplay")
    (root / "dataset.jsonl").write_text(
        "\n".join(
            encode(
                {
                    "id": k.lower(),
                    "family": v["panel"],
                    "prompt": v["question"],
                    "input": {},
                    "expected": json.loads(v["expected_answer"]),
                    "should_trigger": True,
                }
            )
            for k, v in tasks.items()
        )
    )
    bundle = Bundle(root)
    records = {}
    for i, (uid, item) in enumerate(bundle.items.items(), 1):
        question, reference = database_values(item)
        records[uid] = NS(id=i, question=question, expected_answer=reference, weight=1)
    return bundle, records


def load_text():
    p = study.plan()
    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt") as source:
        receipts = json.load(source)
    local = group(p, receipts)  # checks payload hashes, source, order, usage and native scoring
    lookup = {}
    with (study.ARCHIVE / "answers.tsv").open(encoding="utf-8-sig") as source:
        for r in csv.DictReader(source, delimiter="\t"):
            n, uid, arm = r["业务"], r["题号"], r["去重正文"]
            case = p["dev"][n][uid]
            require(
                (r["题面"], r["参考答案"], r["题组"])
                == (case["question"], case["expected_answer"], case["panel"]),
                "TSV case mismatch",
            )
            for rep, name in enumerate(("第一", "第二"), 1):
                key = (rep, n, uid, arm)
                require(key not in lookup, "duplicate TSV trial")
                lookup[key] = (r[name + "答"], int(r[name + "遍正确"]), r[name + "遍正确字段"])
    # The retained n value is 1 on every response. Use the verified order and payload digest.
    data = {}
    for index, (job, raw) in enumerate(zip(p["order"], receipts["rows"], strict=True), 1):
        rep, n, uid, arm, sha = job
        answer, passed, fields = lookup.pop((rep, n, uid, arm))
        require(answer == raw["content"], "TSV answer mismatch")
        data[n, uid.lower(), arm, rep] = (
            index,
            sha,
            answer,
            passed,
            fields,
            local[n, uid, arm][rep],
        )
    require(
        not lookup
        and len(data) == 1088
        and sorted(v[0] for v in data.values()) == list(range(1, 1089)),
        "incomplete receipts",
    )
    return p, data


async def texts(root):
    p, data = load_text()
    rows = []
    for n, skills in p["skills"].items():
        bundle, cases = fixture(root, n, p["dev"][n])
        bindings = freeze_cases(bundle, cases)
        base = replace(
            bundle.plan("imported"),
            comparisons=(),
            candidates=tuple(Candidate(k, {n: fingerprint(v)}) for k, v in skills.items()),
        )
        plan = partition_plan(base, bindings, "execution")
        received, batches = [], {}
        for k, contract in plan.expected():
            i, sha, answer, *_ = data[n, k.case, k.candidate, k.repeat]
            cid = cases[k.case].id
            received.append(Receipt(k, contract, cid, answer, trace=fingerprint([i, sha, answer])))
            batches.setdefault((k.candidate, k.repeat), []).append(
                NS(id=i, run_id=1, test_case_id=cid, answer=answer, is_error=False)
            )
        checked, projection = score_batch(bundle, plan, bindings, received)
        require(not checked.issues and projection == Projection(), "incomplete or exposed batch")
        old = {}
        for (arm, _), executions in batches.items():
            values = await callback(
                bundle.grader, list(cases.values()), executions, plan.ids.index(arm) + 1
            )
            require(
                not LoopRunner._identify_failures(None, values, list(cases.values()), executions),
                "diagnostic cases entered legacy reflection",
            )
            for ex, result in zip(executions, values, strict=True):
                require(
                    result.test_case_id == ex.test_case_id and result.execution_id == ex.id,
                    "wrong case",
                )
                old[ex.id] = result
        for k, score in checked.valid.items():
            i, sha, _, truth, fields, local = data.pop((n, k.case, k.candidate, k.repeat))
            legacy = old.pop(i)
            obs = legacy.accuracy_observation
            diffs = []
            if not (
                truth == local["ok"] == legacy.scores["accuracy"] == obs.passed == score.passed
            ):
                diffs.append("whole")
            if not (
                fields == ",".join(sorted(local["fields"])) == ",".join(sorted(score.correct))
                and (score.fields, score.extra) == (obs.fields, obs.extra)
            ):
                diffs.append("fields")
            if (score.status, score.reason) != (obs.status, obs.reason):
                diffs.append("reason")
            rows.append(
                {
                    "request": i,
                    "request_sha": sha,
                    "business": n,
                    "case": k.case.upper(),
                    "candidate": k.candidate,
                    "repeat": k.repeat,
                    "grader": "json.v1",
                    "site_grader_sha": score.grader_sha,
                    "legacy_grader_sha": obs.grader_sha,
                    "archived": truth,
                    "local": local["ok"],
                    "site": int(score.passed),
                    "legacy": int(obs.passed),
                    "archived_fields": fields,
                    "local_fields": ",".join(sorted(local["fields"])),
                    "site_fields": ",".join(sorted(score.correct)),
                    "legacy_fields": ",".join(sorted(obs.correct)),
                    "reason": score.reason,
                    "visibility": "diagnostic_only",
                    "diff": ",".join(diffs) or "none",
                }
            )
        require(not old, "orphan callback")
    require(not data, "orphan receipt")
    return sorted(rows, key=lambda r: r["request"])


def files():
    directory = study.ARCHIVE.parent
    original = directory / "evaluation-p0-01"
    receipts = (directory / "skill-execution-02/live/receipts.json").read_bytes()
    replies = json.loads((directory / "skill-delivery-01/replies.json").read_text())
    require(skill_report.sha(receipts) == replies["receipts_sha256"], "reply source mismatch")
    plan = Plan.from_dict(json.loads((original / "plan.json").read_text()))
    with TemporaryDirectory() as tmp:
        target = Path(tmp) / "delivery"
        skill_delivery.export(
            directory / "skill-execution-02/live/receipts.json", replies["replies"], target, plan
        )
        result = (target / "integrity.json").read_bytes()
        require(result == (original / "integrity.json").read_bytes(), "file evidence drift")
        observations = json.loads(result)["observations"]
    totals = {
        "valid": len(observations),
        "passed": sum(r["passed"] for r in observations),
        "correct_fields": sum(v == "correct" for r in observations for v in r["fields"].values()),
        "fields": sum(len(r["fields"]) for r in observations),
    }
    require(
        [totals[k] for k in ("valid", "passed", "correct_fields", "fields")] == [48, 35, 110, 156],
        "file replay mismatch",
    )
    return totals


def audit(out):
    with TemporaryDirectory() as tmp:
        rows = asyncio.run(texts(Path(tmp)))
    summary = {
        "text": {
            "trials": len(rows),
            "passed": sum(r["site"] for r in rows),
            "diffs": sum(r["diff"] != "none" for r in rows),
            "development_feedback": 0,
            "selection_scores": 0,
        },
        "file": files(),
        "file_integrity_byte_identical": True,
        "external_calls": 0,
    }
    out.mkdir(parents=True, exist_ok=False)
    with (out / "comparison.tsv").open("w", newline="") as target:
        writer = csv.DictWriter(
            target, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    require(not summary["text"]["diffs"], "text differences, inspect comparison.tsv")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    print(audit(parser.parse_args().output))
