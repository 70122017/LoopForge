"""Run management API routes."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from typing import Optional

from apps.api.app.core.database import get_db
from apps.api.app.models import Checkpoint, OptimizationTask, Run, RunPhase

router = APIRouter(prefix="/api/runs", tags=["runs"])


class CreateRunRequest(BaseModel):
    run_label: str
    start_artifact_version_id: Optional[int] = None
    max_rounds: int = Field(default=6, ge=1)
    max_tokens: Optional[int] = Field(default=None, ge=1)
    max_seconds: Optional[int] = Field(default=None, ge=1)
    split_seed: int = 0
    optimizer_seed: Optional[int] = None
    target_seed: Optional[int] = None


@router.post("/{task_id}/runs")
async def create_run(
    task_id: int,
    body: CreateRunRequest,
    db: Session = Depends(get_db),
):
    """Create a new optimization run for a task."""
    task = db.query(OptimizationTask).filter(OptimizationTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    run = Run(
        task_id=task_id,
        run_label=body.run_label,
        start_artifact_version_id=body.start_artifact_version_id,
        max_rounds=body.max_rounds,
        phase=RunPhase.CREATED,
        run_config={
            "max_rounds": body.max_rounds,
            "max_tokens": body.max_tokens,
            "max_seconds": body.max_seconds,
            "seed": body.split_seed,
            "optimizer_seed": body.optimizer_seed,
            "target_seed": body.target_seed,
        },
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return {
        "id": run.id,
        "run_label": run.run_label,
        "phase": run.phase.value,
        "max_rounds": run.max_rounds,
        "created_at": run.created_at.isoformat(),
    }


@router.post("/{run_id}/start")
async def start_run(run_id: int, db: Session = Depends(get_db)):
    """Start a run — executes the Loop in the background event loop."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.phase != RunPhase.CREATED:
        raise HTTPException(status_code=400, detail=f"Run is in phase {run.phase.value}, cannot start")

    run.phase = RunPhase.VALIDATING
    run.stop_reason = None
    db.commit()

    # Execute in the background event loop (no Celery/Redis needed)
    from apps.api.app.api.routes.optimization import _run_in_background
    _run_in_background(run_id)

    return {"status": "started", "run_id": run.id}


@router.post("/{run_id}/pause")
async def pause_run(run_id: int, db: Session = Depends(get_db)):
    """Request a cooperative pause using a durable, non-phase signal."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.phase == RunPhase.PAUSED:
        return {"status": "paused", "run_id": run.id}
    if run.phase in {RunPhase.CREATED, RunPhase.COMPLETED, RunPhase.FAILED}:
        raise HTTPException(
            status_code=400,
            detail=f"Run is in phase {run.phase.value}, cannot pause",
        )
    run.stop_reason = "pause_requested"
    db.commit()
    return {"status": "pause_requested", "run_id": run.id}


@router.post("/{run_id}/resume")
async def resume_run(run_id: int, db: Session = Depends(get_db)):
    """Resume a paused run from its latest complete Loop checkpoint."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.phase != RunPhase.PAUSED:
        raise HTTPException(status_code=400, detail="Run is not paused")

    checkpoint = (
        db.query(Checkpoint)
        .filter(Checkpoint.run_id == run_id)
        .order_by(Checkpoint.id.desc())
        .first()
    )
    if not checkpoint or (checkpoint.state or {}).get("resume_schema_version") != 1:
        raise HTTPException(
            status_code=409,
            detail="Run has no compatible resumable checkpoint",
        )

    run.phase = RunPhase.VALIDATING
    run.stop_reason = None
    run.completed_at = None
    db.commit()

    from apps.api.app.api.routes.optimization import _run_in_background

    _run_in_background(run_id, resume_from_checkpoint=True)
    return {
        "status": "resumed",
        "run_id": run.id,
        "checkpoint_id": checkpoint.id,
        "completed_round": (checkpoint.state or {}).get("completed_round", 0),
    }


@router.get("")
async def list_runs(db: Session = Depends(get_db)):
    """List all runs, newest first."""
    runs = db.query(Run).order_by(Run.id.desc()).limit(50).all()
    return [
        {
            "id": r.id,
            "task_id": r.task_id,
            "run_label": r.run_label,
            "task_name": r.task.name if r.task else None,
            "phase": r.phase.value,
            "current_round": r.current_round,
            "max_rounds": r.max_rounds,
            "tokens_consumed": r.tokens_consumed,
            "stop_reason": r.stop_reason,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in runs
    ]


@router.delete("/{run_id}")
async def delete_run(run_id: int, db: Session = Depends(get_db)):
    """Delete a run and all its associated data."""
    from apps.api.app.models import (
        RunLog, Report, Reflection, Candidate, Checkpoint, Execution, Trace,
        MetricResult,
    )
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    executions = db.query(Execution).filter(Execution.run_id == run_id).all()
    exec_ids = [e.id for e in executions]
    if exec_ids:
        db.query(MetricResult).filter(MetricResult.execution_id.in_(exec_ids)).delete(synchronize_session=False)
        db.query(Trace).filter(Trace.execution_id.in_(exec_ids)).delete(synchronize_session=False)
    db.query(Execution).filter(Execution.run_id == run_id).delete(synchronize_session=False)
    db.query(Reflection).filter(Reflection.run_id == run_id).delete(synchronize_session=False)
    db.query(Candidate).filter(Candidate.run_id == run_id).delete(synchronize_session=False)
    db.query(Checkpoint).filter(Checkpoint.run_id == run_id).delete(synchronize_session=False)
    db.query(RunLog).filter(RunLog.run_id == run_id).delete(synchronize_session=False)
    db.query(Report).filter(Report.run_id == run_id).delete(synchronize_session=False)
    db.delete(run)
    db.commit()
    return {"status": "deleted", "run_id": run_id}


@router.get("/{run_id}")
async def get_run(run_id: int, db: Session = Depends(get_db)):
    """Get run status and progress."""
    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {
        "id": run.id,
        "task_id": run.task_id,
        "run_label": run.run_label,
        "phase": run.phase.value,
        "current_round": run.current_round,
        "max_rounds": run.max_rounds,
        "tokens_consumed": run.tokens_consumed,
        "elapsed_seconds": run.elapsed_seconds,
        "stop_reason": run.stop_reason,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


@router.get("/{run_id}/candidates")
async def list_candidates(run_id: int, db: Session = Depends(get_db)):
    """List candidates for a run，含每条用例的执行耗时统计。"""
    from apps.api.app.models import Candidate, Execution
    candidates = (
        db.query(Candidate)
        .filter(Candidate.run_id == run_id)
        .order_by(Candidate.composite_score.desc())
        .all()
    )
    result = []
    for c in candidates:
        execs = db.query(Execution).filter(
            Execution.run_id == run_id,
            Execution.artifact_version_id == c.artifact_version_id,
        ).all()
        lats = [e.latency_ms for e in execs if e.latency_ms is not None]
        result.append({
            "id": c.id,
            "round_number": c.round_number,
            "mutation_strategy": c.mutation_strategy,
            "is_pareto_optimal": c.is_pareto_optimal,
            "composite_score": c.composite_score,
            "status": c.status.value,
            "passed_constraints": c.passed_constraints,
            "regression_passed": c.regression_passed,
            "scores": c.scores,
            "parent_candidate_id": c.parent_candidate_id,
            "version_label": c.artifact_version.version_label if c.artifact_version else None,
            "content": c.artifact_version.content if c.artifact_version else None,
            "change_summary": c.artifact_version.change_summary if c.artifact_version else None,
            "latency_avg_ms": round(sum(lats) / len(lats), 2) if lats else None,
            "latency_max_ms": round(max(lats), 2) if lats else None,
            "latency_min_ms": round(min(lats), 2) if lats else None,
            "execution_count": len(lats),
        })
    return result


@router.get("/{run_id}/logs")
async def get_run_logs(run_id: int, db: Session = Depends(get_db)):
    """Get the log entries for a run."""
    from apps.api.app.models import RunLog
    logs = (
        db.query(RunLog)
        .filter(RunLog.run_id == run_id)
        .order_by(RunLog.id.asc())
        .all()
    )
    return [
        {
            "id": log_entry.id,
            "phase": log_entry.phase,
            "message": log_entry.message,
            "created_at": (
                log_entry.created_at.isoformat() if log_entry.created_at else None
            ),
        }
        for log_entry in logs
    ]


@router.get("/{run_id}/config")
async def get_run_config(run_id: int, db: Session = Depends(get_db)):
    """返回可编辑的 run 配置，敏感凭据始终留空。"""
    from apps.api.app.models import ArtifactVersion, Dataset, TestCase, Project

    run = db.query(Run).filter(Run.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    task = db.query(OptimizationTask).filter(OptimizationTask.id == run.task_id).first()
    project = db.query(Project).filter(Project.id == task.project_id).first() if task else None

    # 起始 Prompt 内容
    prompt_content = ""
    if run.start_artifact_version_id:
        av = db.query(ArtifactVersion).filter(ArtifactVersion.id == run.start_artifact_version_id).first()
        if av:
            prompt_content = av.content
    elif task:
        from apps.api.app.models import Artifact
        art = db.query(Artifact).filter(Artifact.task_id == task.id).first()
        if art:
            av = (
                db.query(ArtifactVersion)
                .filter(ArtifactVersion.artifact_id == art.id)
                .order_by(ArtifactVersion.id.asc())
                .first()
            )
            if av:
                prompt_content = av.content

    # 测试用例
    test_cases = []
    if task:
        ds = db.query(Dataset).filter(Dataset.task_id == task.id).first()
        if ds:
            for tc in db.query(TestCase).filter(TestCase.dataset_id == ds.id).all():
                if tc.case_type.value in ("seed", "derived") and tc.expected_answer:
                    test_cases.append({"question": tc.question, "expected_answer": tc.expected_answer})

    rc = run.run_config or {}
    llm = rc.get("gepa_model", {})
    test_llm = rc.get("test_model", llm)
    return {
        "run_id": run.id,
        "task_name": task.name if task else "",
        "project_name": project.name if project else "",
        "artifact_type": task.artifact_type.value if task else "prompt",
        "optimization_goal": task.optimization_goal or "" if task else "",
        "prompt_content": prompt_content,
        "test_cases": test_cases,
        "max_rounds": run.max_rounds,
        "adapter_type": project.adapter_type if project else "llm_classifier",
        "accuracy_weight": rc.get("accuracy_weight"),
        "latency_weight": rc.get("latency_weight"),
        "token_weight": rc.get("token_weight"),
        "optimization_direction": rc.get("optimization_direction", "balanced"),
        "llm": {
            "provider": llm.get("provider", "openai"),
            "model_name": llm.get("model_name", ""),
            "api_base": llm.get("api_base", ""),
            "api_key": "",
            "has_api_key": bool(
                llm.get("api_key_ref")
                or llm.get("api_key_env")
                or llm.get("api_key")
            ),
        },
        "test_llm": {
            "provider": test_llm.get("provider", "openai"),
            "model_name": test_llm.get("model_name", ""),
            "api_base": test_llm.get("api_base", ""),
            "api_key": "",
            "has_api_key": bool(
                test_llm.get("api_key_ref")
                or test_llm.get("api_key_env")
                or test_llm.get("api_key")
            ),
        },
    }


@router.get("/{run_id}/report")
async def get_report(run_id: int, db: Session = Depends(get_db)):
    """Get the optimization report for a run (including recommended prompt content)."""
    from apps.api.app.models import Report, Candidate
    report = db.query(Report).filter(Report.run_id == run_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not yet generated")

    recommended_content = None
    recommended_label = None
    if report.recommended_candidate_id:
        cand = db.query(Candidate).filter(Candidate.id == report.recommended_candidate_id).first()
        if cand and cand.artifact_version:
            recommended_content = cand.artifact_version.content
            recommended_label = cand.artifact_version.version_label

    return {
        "id": report.id,
        "run_id": report.run_id,
        "recommended_candidate_id": report.recommended_candidate_id,
        "recommended_version_label": recommended_label,
        "recommended_content": recommended_content,
        "summary": report.summary,
        "metric_trends": report.metric_trends,
        "candidate_comparison": report.candidate_comparison,
        "resource_consumption": report.resource_consumption,
        "stop_reason_detail": report.stop_reason_detail,
    }
