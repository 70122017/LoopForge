"""V4 review records for a completed two-version run. No deployment or model call."""

import os
import secrets
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy.exc import IntegrityError

from apps.api.app import access, business_review, evaluation_text
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from apps.api.app.api.dependencies import DbSession
from apps.api.app.api.routes.evaluation_jobs import body, json_body
from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.dimensions import Assessment, assess, subject_id
from packages.evaluation.skill_bundle import Strict, parse

router = APIRouter(tags=["evaluation approvals"])


class Review(Strict):
    token: str = ""
    binding: str | None = None
    revision: int | None = Field(None, ge=0)
    decision: Literal["keep", "adopt", "hold"] | None = None
    reason: str = Field("", max_length=2000)


def authorize(token, project_id):
    try:
        accounts = parse(os.getenv("LOOPFORGE_EVAL_REVIEWERS", "{}"))
        matches = [
            name
            for name, account in accounts.items()
            if secrets.compare_digest(account["token"].encode(), token.encode())
        ]
        if len(matches) == 1 and token not in online.credentials():
            name = matches[0]
            projects = accounts[name]["projects"]
            if (
                isinstance(projects, list)
                and any(type(p) is int and p == project_id for p in projects)
                and name.strip()
                and len(name) <= 128
                and name != token
            ):
                return name
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    raise HTTPException(403, "无该项目审批权限，请核对审批口令与项目范围")


def reviewed_archive(db, run_id, action):
    job = store.by_run(db, run_id)
    actor = db.info["actor"]
    actor.check(job.project_id if job else None, access.REVIEW)
    reviewer = actor.name
    if (access.requires_token() or action.token) and (
        not action.token or authorize(action.token, job.project_id) != reviewer
    ):
        raise HTTPException(403, "请使用与当前账号匹配的审批口令")
    try:
        archive = store.read(db, job)
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, "报告未完成或回执校验失败，不能审批") from None
    if archive.report.source == "workbook":
        # File hashes identify artifacts. They are not a text answer and reference.
        raise HTTPException(422, "工作簿请直接核对交付文件，不适用文本复核或换稿审批")
    return job, archive, reviewer


def decision_history(db, job, archive):
    report = archive.report
    metrics = archive.compare("V1", "V2").metrics
    binding = fingerprint(
        [job.project_id, job.run_id, job.seal, job.result_sha, report.skill_sha, metrics]
    )
    history = (
        db.query(m.EvaluationDecision)
        .filter_by(plan_id=job.id)
        .order_by(m.EvaluationDecision.revision)
        .all()
    )
    if any(r.binding != binding or r.revision != i for i, r in enumerate(history, 1)):
        raise HTTPException(409, "现有审批记录和当前报告不一致")
    return metrics, binding, history


def review(db, run_id, action):
    job, archive, reviewer = reviewed_archive(db, run_id, action)
    report = archive.report
    if report.variants != ("V1", "V2"):
        raise HTTPException(422, "仅支持双版本 Skill 报告")
    metrics, binding, history = decision_history(db, job, archive)
    comparison = business_review.details(job, archive)
    if action.decision:
        if action.binding != binding or action.revision != len(history):
            raise HTTPException(409, "审批版本已变化，请重新读取并核对")
        reason = action.reason.strip()
        if not reason or (action.token and action.token in reason):
            raise HTTPException(422, "请填写审批理由，勿包含口令")
        entry = m.EvaluationDecision(
            plan_id=job.id,
            revision=len(history) + 1,
            binding=binding,
            decision=action.decision,
            reason=reason,
            reviewer=reviewer,
        )
        db.add(entry)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "已有新审批，请重新读取") from None
        history.append(entry)
    return {
        "reviewer": reviewer,
        "project_id": job.project_id,
        "run_id": run_id,
        "source": report.source,
        "binding": binding,
        "seal": report.seal,
        "skill_sha": report.skill_sha,
        "metrics": metrics,
        "comparison": comparison,
        "versions": [
            job.snapshot["spec"]["files"][k].removeprefix(
                evaluation_text.HEADERS.get(job.snapshot["context"].get("target"), "")
            )
            for k in ("SKILL.md", "SKILL.v2.md")
        ],
        "history": [
            {
                "revision": r.revision,
                "decision": r.decision,
                "reviewer": r.reviewer,
                "reason": r.reason,
                "at": r.created_at.isoformat(timespec="seconds"),
            }
            for r in history
        ],
    }


@router.post("/api/evaluations/reviews/{run_id}", openapi_extra=json_body(Review))
async def evaluate_decision(run_id: int, request: Request, db: DbSession):
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(review, db, run_id, await body(request, Review))


class Verdict(Strict):
    subject_sha: str = Field(pattern=r"^[0-9a-f]{64}$")
    rubric: str = Field(max_length=500, pattern=r"\S")
    passed: bool
    reason: str = Field(max_length=2000, pattern=r"\S")


class AssessmentAction(Strict):
    token: str = ""
    trial_id: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    verdict: Verdict | None = None


def ratings(db, job, archive, pending=None):
    """Join only after store.read has verified the plan, trial IDs and result seal."""
    trials = archive.trials
    contracts = {
        TrialKey(t.business, t.partition, t.case_id, t.repeat, t.variant): t.contract
        for t in db.query(m.EvaluationTrial).filter_by(plan_id=job.id)
    }
    bindings, mapped, subjects = {}, {}, {}
    for tid, trial in trials.items():
        site = fingerprint([job.id, job.result_sha, tid])
        # The site renders a missing file as an empty string. Its recorded answer is absent.
        absent = (trial.delivery or {}).get("status") == "missing_file"
        answer = None if absent else trial.answer
        offline = subject_id(contracts[trial.key], trial.trace, answer, trial.final_reply)
        if offline in subjects or site in mapped:
            raise HTTPException(409, "题次证据重复")
        bindings[tid] = site
        mapped[site] = offline
        subjects[offline] = {
            "grade": {"key": {"candidate": trial.variant}, "passed": trial.passed},
            "assessments": [],
        }
    rows = (
        db.query(m.TrialAssessment, m.SiteUser.username)
        .outerjoin(m.SiteUser, m.SiteUser.id == m.TrialAssessment.reviewer_id)
        .filter(m.TrialAssessment.plan_id == job.id)
        .order_by(
            m.TrialAssessment.subject_sha,
            m.TrialAssessment.reviewer_id,
            m.TrialAssessment.rubric_sha,
        )
        .all()
    )
    votes = []
    try:
        for row, name in rows:
            vote = Assessment.model_validate(row.assessment)
            if (
                row.subject_sha != vote.subject_sha
                or vote.kind != "human"
                or vote.reviewer != name
                or vote.score != float(vote.is_correct)
                or row.rubric_sha != fingerprint(vote.rubric)
            ):
                raise ValueError("invalid assessment")
            votes.append(vote)
        if pending:
            votes.append(pending)
        summary = assess(
            subjects, [{**v.model_dump(), "subject_sha": mapped[v.subject_sha]} for v in votes]
        )["human"]
    except (ValueError, KeyError):
        raise HTTPException(409, "评语与报告不匹配，或已按此标准复核过该题次") from None
    return bindings, mapped, subjects, rows, summary


def snapshot(db, archive, *, detailed=False):
    run = archive.report.run_id
    if not run.isdecimal():
        return {"schema": "reviews.v1", "status": "not_included"}
    job = store.by_run(db, int(run))
    bindings, mapped, _, rows, summary = ratings(db, job, archive)
    history = []
    if archive.report.variants == ("V1", "V2"):
        _, _, history = decision_history(db, job, archive)
    elif db.query(m.EvaluationDecision).filter_by(plan_id=job.id).first():
        raise HTTPException(409, "审批记录与报告版本不符")
    ids = {site: tid for tid, site in bindings.items()}
    details = {
        "ratings": [
            {
                "trial_id": ids[r.subject_sha],
                "offline_subject_sha": mapped[r.subject_sha],
                "assessment": r.assessment,
                "at": r.created_at.isoformat(),
            }
            for r, _ in rows
        ],
        "decisions": [
            {
                "revision": d.revision,
                "decision": d.decision,
                "reason": d.reason,
                "binding": d.binding,
                "reviewer": d.reviewer,
                "at": d.created_at.isoformat(),
            }
            for d in history
        ],
    }
    times = [r.created_at for r, _ in rows] + [d.created_at for d in history]
    summary.pop("by_reviewer")
    result = {
        "schema": "reviews.v1",
        "status": "included",
        "run_id": run,
        "result_sha": job.result_sha,
        "version": len(times),
        "updated_at": max(times).isoformat() if times else None,
        "snapshot_sha": fingerprint([job.id, job.result_sha, details]),
        "human": summary,
        "approval": {
            "revision": len(history),
            "decision": history[-1].decision if history else None,
        },
    }
    return {**result, **details} if detailed else result


class SnapshotAction(Strict):
    token: str = ""


@router.post("/api/evaluations/reviews/{run_id}/export", openapi_extra=json_body(SnapshotAction))
async def export_reviews(run_id: int, request: Request, db: DbSession):
    from starlette.concurrency import run_in_threadpool

    def load(action):
        _, archive, _ = reviewed_archive(db, run_id, action)
        return snapshot(db, archive, detailed=True)

    return await run_in_threadpool(load, await body(request, SnapshotAction))


def assess_trial(db, run_id, action):
    job, archive, reviewer = reviewed_archive(db, run_id, action)
    trials = archive.trials
    tid = action.trial_id or next(iter(trials))
    if tid not in trials:
        raise HTTPException(404, "该题次不属于当前报告")
    rating = None
    vote = action.verdict
    if vote:
        if vote.subject_sha != fingerprint([job.id, job.result_sha, tid]) or not action.trial_id:
            raise HTTPException(409, "题次已变化，请重新读取")
        if action.token and (action.token in vote.rubric or action.token in vote.reason):
            raise HTTPException(422, "请勿在评语中填写审批口令")
        rating = Assessment(
            subject_sha=vote.subject_sha,
            kind="human",
            reviewer=reviewer,
            rubric=vote.rubric.strip(),
            is_correct=vote.passed,
            score=float(vote.passed),
            reasoning=vote.reason.strip(),
        )
    bindings, mapped, subjects, _, summary = ratings(db, job, archive, rating)
    if vote:
        db.add(
            m.TrialAssessment(
                plan_id=job.id,
                subject_sha=vote.subject_sha,
                reviewer_id=db.info["actor"].id,
                rubric_sha=fingerprint(rating.rubric),
                assessment=rating.model_dump(),
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "已按此标准复核过该题次") from None
    selected = trials[tid]
    spec = job.snapshot["spec"]
    ref = next(
        v["expected"]
        for v in map(parse, spec["files"]["dataset.jsonl"].splitlines())
        if v["id"] == selected.key.case
    )
    return {
        "summary": summary,
        "subject_sha": bindings[tid],
        "trial_id": tid,
        "options": [
            {
                "id": k,
                "case": t.key.case,
                "repeat": t.key.repeat,
                "variant": t.variant,
                "reviews": len(subjects[mapped[bindings[k]]]["assessments"]),
            }
            for k, t in trials.items()
        ],
        "prompt": selected.prompt,
        "input": selected.input,
        "answer": selected.answer,
        "passed": selected.passed,
        "reference": ref,
        "ratings": [
            {**v, "subject_sha": bindings[tid]}
            for v in subjects[mapped[bindings[tid]]]["assessments"]
        ],
    }


@router.post("/api/evaluations/assessments/{run_id}", openapi_extra=json_body(AssessmentAction))
async def evaluate_trial(run_id: int, request: Request, db: DbSession):
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(assess_trial, db, run_id, await body(request, AssessmentAction))
