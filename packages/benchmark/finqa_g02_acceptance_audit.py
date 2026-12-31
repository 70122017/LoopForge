"""Read-only verification of the one-shot G02 gate. Never print held-out content."""

import json

from apps.api.app.core.database import SessionLocal
from apps.api.app.models import Candidate, Execution, Report, Run, TestCase
from packages.benchmark import finqa_g02 as exp
from packages.benchmark import finqa_g02_acceptance as gate
from packages.benchmark.finqa_g02_audit import audit as search_audit
from packages.benchmark.finqa_g02_audit import require
from packages.benchmark.materials import digest, load
from packages.evaluation.graders import Grader
from packages.evaluation.splits import FrozenDatasetSplit
from packages.optimizers.acceptance import _paired_by_family


def rescore(answers, references):
    grader = Grader(**exp.GRADER)
    outcomes, expressions = {}, {}
    for i, (answer, expected) in enumerate(zip(answers, references, strict=True), 1):
        outcomes[i, 1] = bool(grader.grade(answer, expected)[0])
        diagnostic = exp.pilot.score(
            {"finish_reason": "stop", "message": {"content": answer}}, float(expected)
        )
        expressions[i, 1] = diagnostic["expression_passed"]
    return outcomes, {
        "correct": sum(outcomes.values()),
        "expression_correct": sum(v is True for v in expressions.values()),
        "expression_unavailable": sum(v is None for v in expressions.values()),
        "incorrect_answer_with_correct_expression": sum(
            not ok and expressions[k] is True for k, ok in outcomes.items()
        ),
    }


def read_run(db, arm, saved, cohort, questions, references):
    item = saved["arms"][arm]
    run = db.get(Run, item["run_id"])
    report = db.query(Report).filter_by(run_id=run.id).one()
    summary = json.loads(report.summary)
    cfg = run.run_config
    split = FrozenDatasetSplit.from_dict(cfg["dataset_split"])
    winner = db.get(Candidate, item["winner"])
    require(
        summary["locked_partition_role"] == "group_acceptance"
        and report.resource_consumption["cohort"] == cohort
        and cohort["arms"][arm] == run.id
        and winner.run_id == run.id
        and winner.artifact_version.content == item["frozen_prompt"]
        and run.start_artifact_version.content == exp.pilot.RULE
        and Grader(**cfg["grader"]) == Grader(**exp.GRADER),
        "run, candidate, grader or cohort mismatch",
    )
    ids = split.locked_test_ids
    cases = [db.get(TestCase, i) for i in ids]
    require(
        [case.question for case in cases] == questions
        and [case.expected_answer for case in cases] == references,
        "acceptance partition changed",
    )
    rows = (
        db.query(Execution)
        .filter(Execution.run_id == run.id, Execution.test_case_id.in_(ids))
        .order_by(Execution.id)
        .all()
    )
    versions = (run.start_artifact_version_id, winner.artifact_version_id)
    require(
        [(r.artifact_version_id, r.test_case_id) for r in rows]
        == [(version, i) for version in versions for i in ids]
        and all(not r.is_error and r.answer is not None for r in rows),
        "unexpected or missing execution",
    )
    passed = summary["locked_test_passed"]
    require(
        summary["recommendation"] == ("use_candidate" if passed else "keep_baseline")
        and report.recommended_candidate_id == (winner.id if passed else None),
        "inconsistent recommendation",
    )
    return (
        [r.answer for r in rows[: gate.SIZE]],
        [r.answer for r in rows[gate.SIZE :]],
        summary,
        (split.family_hashes[-gate.SIZE :], split.seed),
    )


def audit(directory=gate.OUT):
    saved = load(gate.ARCHIVE)
    require(
        digest(gate.ARCHIVE.read_bytes()) == gate.ARCHIVE_SHA and search_audit() == saved,
        "original search changed",
    )
    locked = exp.verified_selection()["locked_test"]
    questions = [exp.pilot.body(row)["messages"][1]["content"] for row in locked]
    references = [str(exp.reference(row)) for row in locked]
    prompts = {
        "A": exp.pilot.RULE,
        **{a: item["frozen_prompt"] for a, item in saved["arms"].items()},
    }
    schedule = gate.request_plan(locked, prompts)
    preview = load(directory / "preflight.json")
    require(
        len(schedule) == len(set(schedule)) == gate.MAX_CALLS
        and digest(schedule) == preview["schedule_sha256"]
        and preview["search_sha256"] == gate.ARCHIVE_SHA,
        "unexpected release plan",
    )
    result = load(directory / "result.json")
    cohort = result["cohort"]
    costs = gate.reconcile(directory, schedule, cohort)
    require(
        result["usage"] == costs
        and cohort["planned"] == gate.SIZE
        and not cohort["unchanged"]
        and cohort["baseline_source_run_id"] == cohort["arms"]["B"],
        "unexpected accounting or shared baseline",
    )
    scores, stats, summaries = {}, {}, {}
    with SessionLocal() as db:
        for arm in "BCD":
            baseline, answers, summary, grouping = read_run(
                db, arm, saved, cohort, questions, references
            )
            if arm == "B":
                shared = baseline
                families, seed = grouping
                scores["A"], stats["A"] = rescore(shared, references)
            require(
                baseline == shared and grouping == (families, seed), "different baseline or groups"
            )
            scores[arm], stats[arm] = rescore(answers, references)
            summaries[arm] = summary
    require(
        cohort["accuracy"] == {a: row["correct"] / gate.SIZE for a, row in stats.items()},
        "reported scores differ from local grading",
    )
    pairs = {
        f"{new}-{old}": _paired_by_family(
            scores[old], scores[new], list(scores[old]), families, seed
        )
        for new, old in ("BA", "CA", "DA", "DC")
    }
    require(pairs == cohort["pairs"] and len(set(families)) == 36, "paired comparison mismatch")
    for arm, summary in summaries.items():
        pair = pairs[arm + "-A"]
        passed = pair["fixed"] > 0 and not pair["regressed"] and pair["family_interval_pp"][0] > 0
        require(
            summary["locked_test_passed"] == passed
            and abs(summary["locked_test_baseline_score"] - cohort["accuracy"]["A"]) < 1e-8
            and abs(summary["locked_test_candidate_score"] - cohort["accuracy"][arm]) < 1e-8,
            "incorrect gate decision or score",
        )
        stats[arm].update(
            run_id=cohort["arms"][arm],
            winner=saved["arms"][arm]["winner"],
            recommendation=summary["recommendation"],
        )
    return {
        "experiment": "G02-acceptance-01",
        "date": "2026-12-21",
        "model": exp.pilot.MODEL,
        "scope": "Single optimizer seed, one answer per arm per case. No holdout reuse.",
        "planned_per_arm": gate.SIZE,
        "company_count": len(set(families)),
        "grader": exp.GRADER,
        "search_sha256": gate.ARCHIVE_SHA,
        "schedule_sha256": digest(schedule),
        "usage_sha256": digest((directory / "usage.jsonl").read_bytes()),
        "shared_baseline_run_id": cohort["baseline_source_run_id"],
        "arms": stats,
        "pairs": pairs,
        "usage": costs,
        "retries": cohort["acceptance_budget"]["retries_included"],
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
