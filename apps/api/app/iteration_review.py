"""Seal a completed workbench iteration and verify the same pair before human review."""

from fastapi import HTTPException
from sqlalchemy.exc import InvalidRequestError

from apps.api.app import access, evaluation_store, evaluation_text
from apps.api.app import models as m
from apps.api.app.evaluation_versions import SKILLS
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse
from packages.evaluation.splits import FrozenDatasetSplit, validate_frozen_split


def _snapshot(db, run, report):
    config = run.run_config
    split = config["dataset_split"]
    comparison = dict(report.candidate_comparison)
    comparison.pop("review_seal", None)
    summary = parse(report.summary)
    candidate_id = summary["validation_winner_id"]
    original = run.start_artifact_version
    winner = (
        db.query(m.Candidate).filter_by(run_id=run.id, id=candidate_id).one()
        if candidate_id is not None
        else None
    )
    candidate = winner.artifact_version if winner else None
    executions = (
        db.query(m.Execution)
        .filter_by(run_id=run.id)
        .filter(m.Execution.test_case_id.in_(split["locked_test_ids"]))
        .order_by(m.Execution.id)
        .all()
    )
    # Only the digest is stored. Bind the *actual* frozen winner, even if the
    # release report recommends retaining the original.
    evidence = [
        "iteration-review.v1",
        run.id,
        run.task_id,
        config["business_iteration"],
        split,
        original.id,
        original.content,
        [candidate.id, candidate.content] if candidate else None,
        report.recommended_candidate_id,
        summary,
        comparison,
        [(e.id, e.test_case_id, e.artifact_version_id, e.is_error, e.answer) for e in executions],
    ]
    # Historical seals did not include resource counters. A capped approval
    # must bind the same displayed spend as well as the original pair.
    if "max_micro_cny" in config["business_iteration"]:
        evidence.append(report.resource_consumption)
    # Normalize integer JSON keys the same way as the database.
    return fingerprint(parse(encode(evidence))), summary, candidate, executions


def seal_review(db, run, report):
    """Attach an integrity check during reporting, without changing the optimizer choice."""
    db.flush()
    report.candidate_comparison["review_seal"] = _snapshot(db, run, report)[0]


def verified(db, run, report):
    """One source and version check for public reports and private approval requests."""
    try:
        if run.phase != m.RunPhase.COMPLETED:
            raise ValueError("incomplete iteration")
        source_id = run.run_config["business_iteration"]["source_run_id"]
        source = evaluation_store.by_run(db, source_id)
        evidence, versions = _verify(db, run, source, report)
        return source, evidence, versions
    except (ValueError, KeyError, TypeError, AttributeError, InvalidRequestError):
        raise HTTPException(409, "无法核对原评测、入选版本或验收回执") from None


def _verify(db, run, job, report):
    ctx = job.snapshot["context"]
    origin = run.run_config["business_iteration"]
    variant = origin["variant"]
    if (
        run.task.project_id != job.project_id
        or origin["project_id"] != job.project_id
        or origin["source_run_id"] != job.run_id
        or origin["source_seal"] != job.seal
        or origin["source_result"] != job.result_sha
        or origin["target"] != ctx.get("target", "skill")
        or ctx["mode"] != "automatic"
        or origin.get("risk_rules", []) != ctx.get("risk_rules", [])
    ):
        raise ValueError("source changed")
    evaluation_store.read(db, job)
    seed = job.snapshot["spec"]["files"][SKILLS[variant]]
    original = run.start_artifact_version
    if "".join(evaluation_text.instruction(seed, origin["target"])) != original.content:
        raise ValueError("original changed")
    split = FrozenDatasetSplit.from_dict(run.run_config["dataset_split"])
    cases = db.query(m.TestCase).join(m.Dataset).filter(m.Dataset.task_id == run.task_id).all()
    validate_frozen_split(split, cases)
    seal, summary, candidate, rows = _snapshot(db, run, report)
    if seal != report.candidate_comparison["review_seal"]:
        raise ValueError("unverified report")
    risk = report.candidate_comparison["business_risk"]
    if (
        risk["candidate_id"] != summary["validation_winner_id"]
        or risk["candidate_version_id"] != (candidate.id if candidate else None)
        or risk["original_version_id"] != original.id
        or risk["critical_fields"] != origin["critical_fields"]
        or risk["rules"] != origin.get("risk_rules", [])
        or summary["dataset_hash"] != split.dataset_hash
        or summary["locked_test_case_count"] != len(split.locked_test_ids)
    ):
        raise ValueError("acceptance pair changed")
    if candidate is None:
        if risk["status"] != "unmeasured" or rows or report.recommended_candidate_id is not None:
            raise ValueError("acceptance without winner")
        return None, None
    access.check_version(db, run.task_id, candidate.id)
    keys = {(e.artifact_version_id, e.test_case_id) for e in rows}
    expected = {(v, k) for v in (original.id, candidate.id) for k in split.locked_test_ids}
    measured = (
        risk["status"] == "measured"
        and bool(expected)
        and risk["comparable"] == len(split.locked_test_ids)
        and [p["position"] for p in risk["pairs"]] == list(range(1, len(split.locked_test_ids) + 1))
        and expected == keys
        and len(rows) == 2 * len(split.locked_test_ids)
        and all(not e.is_error and e.answer is not None for e in rows)
        and not summary.get("locked_test_incomplete_reason")
        and type(summary["locked_test_passed"]) is bool
        and report.candidate_comparison["search"].get("training_complete") is not False
    )
    if not measured and risk["status"] == "measured":
        raise ValueError("incomplete acceptance")
    versions = [original.content, candidate.content]
    evidence = {
        "source_run_id": job.run_id,
        "source_variant": variant,
        "source_result": job.result_sha,
        "source_seal": job.seal,
        "candidate_id": summary["validation_winner_id"],
        "original_version_id": original.id,
        "candidate_version_id": candidate.id,
        "version_sha": [fingerprint(v) for v in versions],
        "engine": summary["optimizer_engine"],
        "validation_scores": [summary["baseline_score"], summary["validation_winner_score"]],
        "recommendation": summary["recommendation"],
        "acceptance_complete": measured,
        "acceptance_passed": summary.get("locked_test_passed") if measured else None,
        "acceptance_scores": [
            summary["locked_test_baseline_score"],
            summary["locked_test_candidate_score"],
        ]
        if measured
        else None,
        "risk": risk,
        "seal": seal,
    }
    return evidence, versions
