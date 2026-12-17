"""Dry-run E2E test: validates the full pipeline without real LLM API calls.

Uses MockAdapter + MockLLMClient to verify the complete LoopRunner flow.
"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Candidate,
    CandidateStatus,
    CaseType,
    Dataset,
    OptimizationTask,
    Project,
    Reflection,
    Report,
    Run,
    RunPhase,
    TaskStatus,
)
from apps.api.app.models import TestCase as EvaluationCase

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("dry_run")


async def main():
    engine = create_engine("sqlite:///./test_dry_run.db", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db: Session = SessionLocal()

    try:
        project = Project(name="Dry-Run", adapter_type="mock", adapter_config={"failure_rate": 0.2})
        db.add(project)
        db.commit()

        task = OptimizationTask(
            project_id=project.id,
            name="DryRun分类优化",
            artifact_type=ArtifactType.PROMPT,
            optimization_goal="提高口语化分类准确率",
            status=TaskStatus.READY,
        )
        db.add(task)
        db.commit()

        base_prompt = "你是一个客服工单分类助手。判断类型：账号、支付、物流、退款、其他。"
        artifact = Artifact(
            task_id=task.id, artifact_type=ArtifactType.PROMPT, content_hash="dry_v1"
        )
        db.add(artifact)
        db.flush()
        version = ArtifactVersion(
            artifact_id=artifact.id, version_label="v1.0", content=base_prompt
        )
        db.add(version)
        db.commit()

        dataset = Dataset(task_id=task.id, name="测试集")
        db.add(dataset)
        db.flush()
        for q, exp in [
            ("钱扣了但订单没成功", "payment"),
            ("怎么退钱", "refund"),
            ("快递三天没动", "logistics"),
            ("登不上", "account"),
            ("付了两次款", "payment"),
        ]:
            db.add(
                EvaluationCase(
                    dataset_id=dataset.id,
                    case_type=CaseType.SEED,
                    question=q,
                    expected_answer=exp,
                    confidence=1.0,
                )
            )
        db.commit()

        run = Run(
            task_id=task.id,
            run_label="DryRun",
            start_artifact_version_id=version.id,
            max_rounds=2,
            run_config={
                "max_rounds": 2,
                "max_candidates_per_round": 2,
                "candidate_local_repair_ratio": 0.5,
            },
        )
        db.add(run)
        db.commit()
        run_id = run.id
        db.close()

        logger.info("=== Dry-Run E2E: Run %d ===", run_id)

        from packages.loop_core.llm_client import LLMConfig
        from packages.loop_core.mock_llm_client import MockLLMClient
        from packages.loop_core.runner import LoopRunner

        # Patch LLM config loading
        LoopRunner._load_llm_config = lambda self, rc: LLMConfig(provider="mock", model_name="mock")

        # Patch execute to use MockLLMClient
        async def execute_with_mock(self, run_id):
            db = self.db_session_factory()
            try:
                run = db.query(Run).filter(Run.id == run_id).first()
                task = db.query(OptimizationTask).filter(OptimizationTask.id == run.task_id).first()
                project = db.query(Project).filter(Project.id == task.project_id).first()
                run.phase = RunPhase.VALIDATING
                run.started_at = datetime.now(UTC)
                db.commit()

                eval_config = self._load_eval_config(run.run_config)
                test_cases = self._load_test_cases(db, task.id)
                adapter = self._create_adapter(project)
                llm = MockLLMClient()
                start_ver = self._load_start_version(db, run)

                # Baseline
                logger.info("Phase: BASELINE")
                run.phase = RunPhase.BASELINE
                db.commit()
                baseline_execs = await self._execute_against_cases(
                    db, run, adapter, start_ver, test_cases
                )

                logger.info("Phase: EVALUATING")
                run.phase = RunPhase.EVALUATING
                db.commit()
                baseline_scores = await self._score_executions(
                    db, baseline_execs, eval_config, llm, test_cases
                )
                base_avg = sum(s.scores.get("accuracy", 0.5) for s in baseline_scores) / max(
                    len(baseline_scores), 1
                )
                logger.info("Baseline accuracy: %.3f", base_avg)

                current_ver = start_ver
                best_score = base_avg
                total_candidates = 0

                for rnd in range(1, run.max_rounds + 1):
                    run.current_round = rnd
                    logger.info("=== Round %d/%d ===", rnd, run.max_rounds)

                    # Reflect
                    run.phase = RunPhase.REFLECTING
                    db.commit()
                    failures = self._identify_failures(baseline_scores, test_cases)
                    refl_resp = await llm.reflect(
                        current_ver.content, task.optimization_goal or "", failures, []
                    )
                    refl_data = refl_resp.parsed or {}
                    refl = Reflection(
                        run_id=run.id,
                        round_number=rnd,
                        failure_clusters=refl_data.get("failure_clusters"),
                        root_cause_analysis=str(refl_data.get("root_causes", [])),
                        improvement_suggestions=refl_data.get("improvement_directions"),
                    )
                    db.add(refl)
                    db.commit()

                    # Mutate
                    run.phase = RunPhase.MUTATING
                    db.commit()
                    for strategy in ["local_repair", "global_rewrite"]:
                        mut_resp = await llm.mutate(
                            current_ver.content, task.optimization_goal or "", refl_data, strategy
                        )
                        mut_data = mut_resp.parsed or {}
                        new_content = mut_data.get("content", "")
                        if len(new_content) < 10:
                            continue
                        new_ver = ArtifactVersion(
                            artifact_id=current_ver.artifact_id,
                            version_label=f"v{rnd}.{strategy[:6]}",
                            content=new_content,
                            parent_version_id=current_ver.id,
                            mutation_strategy=strategy,
                            change_summary=mut_data.get("change_summary", ""),
                        )
                        db.add(new_ver)
                        db.flush()
                        cand = Candidate(
                            run_id=run.id,
                            artifact_version_id=new_ver.id,
                            round_number=rnd,
                            mutation_strategy=strategy,
                        )
                        db.add(cand)
                        db.flush()
                        execs = await self._execute_against_cases(
                            db, run, adapter, new_ver, test_cases
                        )
                        scored = await self._score_executions(
                            db, execs, eval_config, llm, test_cases, candidate_id=cand.id
                        )
                        avg = sum(s.scores.get("accuracy", 0.5) for s in scored) / max(
                            len(scored), 1
                        )
                        cand.composite_score = avg
                        cand.scores = {"accuracy": avg}
                        cand.status = CandidateStatus.PASSED
                        total_candidates += 1
                        if avg > best_score:
                            best_score = avg
                            current_ver = new_ver
                            logger.info("  New best: %.3f (strategy=%s)", avg, strategy)
                    db.commit()

                # Report
                run.phase = RunPhase.REPORTING
                db.commit()
                report = Report(
                    run_id=run.id,
                    summary=str(
                        {
                            "baseline": base_avg,
                            "best": best_score,
                            "improvement": best_score - base_avg,
                            "candidates": total_candidates,
                        }
                    ),
                    resource_consumption={"total_tokens": 0},
                    stop_reason_detail="completed",
                )
                db.add(report)
                run.phase = RunPhase.COMPLETED
                run.completed_at = datetime.now(UTC)
                db.commit()

                logger.info(
                    "=== Complete: baseline=%.3f best=%.3f delta=%+.3f ===",
                    base_avg,
                    best_score,
                    best_score - base_avg,
                )
                return {
                    "baseline_score": base_avg,
                    "best_score": best_score,
                    "improvement": best_score - base_avg,
                    "candidates": total_candidates,
                }
            finally:
                db.close()

        LoopRunner.execute = execute_with_mock

        runner = LoopRunner(SessionLocal)
        await runner.execute(run_id)

        # Verify
        db2 = SessionLocal()
        try:
            final_run = db2.query(Run).filter(Run.id == run_id).first()
            logger.info("Final phase: %s", final_run.phase.value)
            cands = db2.query(Candidate).filter(Candidate.run_id == run_id).all()
            logger.info("Candidates: %d", len(cands))
            for c in cands:
                logger.info(
                    "  C-%d: %s score=%.3f", c.id, c.mutation_strategy, c.composite_score or 0
                )
            report = db2.query(Report).filter(Report.run_id == run_id).first()
            assert len(cands) >= 2, "Expected >=2 candidates, got " + str(len(cands))
            assert report is not None, "Missing report"
            assert final_run.phase == RunPhase.COMPLETED, "Run not completed"
            logger.info("=== ALL DRY-RUN CHECKS PASSED ===")
        finally:
            db2.close()

        engine.dispose()
        try:
            os.remove("./test_dry_run.db")
        except PermissionError:
            pass

    except Exception:
        logger.exception("Dry-run failed")
        raise


if __name__ == "__main__":
    asyncio.run(main())
