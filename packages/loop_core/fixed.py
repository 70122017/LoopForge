"""Evaluate frozen versions on identical inputs, without search or mutation."""

import json
from datetime import datetime

from apps.api.app.models import Candidate, CandidateStatus, Execution, Report, RunPhase, TaskStatus
from packages.evaluation.graders import LABELS


async def evaluate_fixed(
    runner, db, run, adapter, llm_client, start_version, cases, config, definitions, budget
):
    mode = run.run_config["run_mode"]
    grader = run.run_config["grader"]
    replay = run.run_config["execution_source"] == "replay"
    variants = [(start_version, None)]
    if mode == "compare":
        candidate = db.query(Candidate).filter_by(run_id=run.id, mutation_strategy="manual").one()
        variants.append((candidate.artifact_version, candidate))
    results = []
    target_tokens = 0
    for version, candidate in variants:
        run.phase = RunPhase.CANDIDATE_EVALUATION if candidate else RunPhase.BASELINE
        db.commit()
        await runner.progress_emitter.emit_phase(
            run.id, run.phase.value, f"评测 {version.version_label} · {len(cases)} 题"
        )
        if replay:
            executions = (
                db.query(Execution).filter_by(run_id=run.id, artifact_version_id=version.id).all()
            )
            if len(executions) != len(cases) or {e.test_case_id for e in executions} != {
                c.id for c in cases
            }:
                raise ValueError("回放记录与冻结题单不一致")
        else:
            executions = await runner._execute_against_cases(
                db,
                run,
                adapter,
                version,
                cases,
                label=version.version_label,
                budget=budget,
                require_usage=runner._requires_usage(config, run.run_config),
            )
            ok, error = runner._validate_skills_trace(db, run.task, executions)
            if not ok:
                raise ValueError(error)
        run.phase = RunPhase.EVALUATING
        db.commit()
        scores = await runner._score_executions(
            db,
            executions,
            config,
            llm_client,
            cases,
            candidate_id=candidate.id if candidate else 0,
            metric_definitions=definitions,
            budget=budget,
        )
        target_tokens += sum((e.input_tokens or 0) + (e.output_tokens or 0) for e in executions)
        errors = {e.id for e in executions if e.is_error}
        scored = [s.scores["accuracy"] for s in scores if s.execution_id not in errors]
        mean = sum(scored) / len(scored) if scored else None
        results.append(
            {
                "version": version.version_label,
                "planned": len(cases),
                "scored": len(scored),
                "passed": sum(score >= 0.5 for score in scored),
                "errors": len(errors),
                "mean": mean,
            }
        )
        if candidate:
            candidate.composite_score = mean
            candidate.scores = {"accuracy": mean}
            candidate.status = CandidateStatus.FILTERED if errors else CandidateStatus.PASSED
            candidate.passed_constraints = not errors
    # Fixed sets are descriptive comparisons. Never designate a release winner.
    summary = {
        "run_mode": mode,
        "evaluation_mode": "fixed",
        "grader": grader,
        "execution_source": run.run_config["execution_source"],
        "versions": results,
        "total_candidates": len(variants) - 1,
    }
    run.elapsed_seconds = budget.elapsed_seconds
    run.tokens_consumed = budget.state.tokens_used
    run.phase = RunPhase.COMPLETED
    run.task.status = TaskStatus.COMPLETED
    run.completed_at = datetime.now()
    run.stop_reason = "fixed_evaluation_complete"
    db.add(
        Report(
            run_id=run.id,
            summary=json.dumps(summary, ensure_ascii=False),
            stop_reason_detail=run.stop_reason,
            resource_consumption={
                "total_tokens": run.tokens_consumed,
                "target_model_tokens": None if replay else target_tokens,
                "optimizer_and_judge_tokens": max(0, run.tokens_consumed - target_tokens),
                "elapsed_seconds": run.elapsed_seconds,
            },
        )
    )
    db.commit()
    message = f"{LABELS[grader['kind']]}完成，共 {len(variants)} 版，每版 {len(cases)} 题"
    runner._log(db, run.id, message, "completed")
    await runner.progress_emitter.emit_phase(
        run.id,
        "completed",
        message,
        tokens_consumed=run.tokens_consumed,
        candidates_count=len(variants) - 1,
    )
    return {"run_id": run.id, "status": "completed", "rounds": 0, **summary}
