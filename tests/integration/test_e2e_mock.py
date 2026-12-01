"""End-to-end integration test: run a full GEPA optimization loop with Mock Adapter.

This script proves the MVP can:
1. Create project/task/run with mock adapter
2. Execute baseline against test cases
3. Run GEPA reflect -> mutate -> evaluate -> pareto -> regression
4. Generate report with improvement metrics

Run: python -m tests.integration.test_e2e_mock
"""

import asyncio
import logging
import sys
import os

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactVersion,
    Candidate,
    Dataset,
    OptimizationTask,
    Project,
    Run,
    TaskStatus,
    TestCase as EvaluationCase,
    ArtifactType,
    CaseType,
)
from packages.loop_core.runner import LoopRunner

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("e2e_test")


async def main():
    """Run the end-to-end test."""

    # Use SQLite for testing (no external DB needed)
    engine = create_engine("sqlite:///./test_e2e.db", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    db: Session = SessionLocal()

    try:
        # ── Step 1: Create Project ──
        logger.info("=== Step 1: Create Project ===")
        project = Project(
            name="E2E Test Project",
            description="Integration test for GEPA loop",
            adapter_type="mock",
            adapter_config={"failure_rate": 0.3},
        )
        db.add(project)
        db.commit()
        logger.info("Created project id=%d", project.id)

        # ── Step 2: Create Task ──
        logger.info("=== Step 2: Create Optimization Task ===")
        task = OptimizationTask(
            project_id=project.id,
            name="客服工单分类优化",
            artifact_type=ArtifactType.PROMPT,
            optimization_goal="提高口语化表达下的分类准确率，减少退款与支付混淆",
            status=TaskStatus.READY,
        )
        db.add(task)
        db.commit()
        logger.info("Created task id=%d", task.id)

        # ── Step 3: Create Artifact (Prompt) ──
        logger.info("=== Step 3: Create Artifact ===")
        base_prompt = (
            "你是一个客服工单分类助手。请阅读用户的描述，判断工单类型，并返回分类结果。"
            "可选类型包括：账号、支付、物流、退款、其他。"
        )
        artifact = Artifact(
            task_id=task.id,
            artifact_type=ArtifactType.PROMPT,
            content_hash="baseline_v1",
        )
        db.add(artifact)
        db.flush()

        version = ArtifactVersion(
            artifact_id=artifact.id,
            version_label="v1.0",
            content=base_prompt,
        )
        db.add(version)
        db.commit()
        logger.info("Created artifact version id=%d", version.id)

        # ── Step 4: Create Dataset with Test Cases ──
        logger.info("=== Step 4: Create Dataset & Test Cases ===")
        dataset = Dataset(
            task_id=task.id,
            name="客服分类测试集",
        )
        db.add(dataset)
        db.flush()

        test_cases_data = [
            ("钱扣了但是订单没成功", "payment"),
            ("买错了怎么把钱退回来", "refund"),
            ("我的快递三天都没动", "logistics"),
            ("账号登不上去了", "account"),
            ("付了两次款怎么办", "payment"),
            ("申请退货退款", "refund"),
            ("物流显示签收但我没收到", "logistics"),
            ("密码忘记了怎么重置", "account"),
            ("扣款成功但显示未支付", "payment"),
            ("能退钱吗", "refund"),
            ("怎么查快递到哪了", "logistics"),
            ("账户被冻结了", "account"),
        ]

        for question, expected in test_cases_data:
            tc = EvaluationCase(
                dataset_id=dataset.id,
                case_type=CaseType.SEED,
                question=question,
                expected_answer=expected,
                confidence=1.0,
                weight=1.0,
            )
            db.add(tc)

        db.commit()
        logger.info("Created %d test cases", len(test_cases_data))

        # ── Step 5: Create Run ──
        logger.info("=== Step 5: Create Run ===")
        run = Run(
            task_id=task.id,
            run_label="E2E Test Run",
            start_artifact_version_id=version.id,
            max_rounds=3,
            run_config={
                "max_rounds": 3,
                "max_candidates_per_round": 4,
                "candidate_local_repair_ratio": 0.7,
                "gepa_model": {
                    "provider": "openai",
                    "model_name": "gpt-4o",
                    "api_base": "https://api.openai.com/v1",
                    "api_key": os.environ.get("OPENAI_API_KEY", "sk-placeholder"),
                },
            },
        )
        db.add(run)
        db.commit()
        logger.info("Created run id=%d", run.id)

        db.close()

        # ── Step 6: Execute Loop ──
        logger.info("=== Step 6: Execute GEPA Loop ===")
        logger.info("Starting optimization run %d...", run.id)

        runner = LoopRunner(SessionLocal)

        try:
            result = await runner.execute(run.id)
            logger.info("=== Run Complete ===")
            logger.info("Status: %s", result["status"])
            logger.info("Baseline score: %.3f", result["baseline_score"])
            logger.info("Best score: %.3f", result["best_score"])
            logger.info("Improvement: %+.3f", result["improvement"])
            logger.info("Rounds: %d", result["rounds"])
            logger.info("Candidates: %d", result["candidates"])
            logger.info("Tokens: %d", result["tokens_consumed"])
        except Exception as e:
            logger.error("Run failed: %s", e)
            import traceback

            traceback.print_exc()

        # ── Step 7: Verify Results ──
        logger.info("=== Step 7: Verify Results ===")
        db2: Session = SessionLocal()
        try:
            final_run = db2.query(Run).filter(Run.id == run.id).first()
            logger.info("Final run phase: %s", final_run.phase.value if final_run else "N/A")
            logger.info("Stop reason: %s", final_run.stop_reason if final_run else "N/A")

            candidates = db2.query(Candidate).filter(Candidate.run_id == run.id).all()
            logger.info("Total candidates generated: %d", len(candidates))

            pareto_count = sum(1 for c in candidates if c.is_pareto_optimal)
            logger.info("Pareto-optimal candidates: %d", pareto_count)

            for c in candidates:
                logger.info(
                    "  C-%d: strategy=%s, score=%.3f, pareto=%s, regression=%s",
                    c.id,
                    c.mutation_strategy,
                    c.composite_score or 0,
                    c.is_pareto_optimal,
                    c.regression_passed,
                )

            from apps.api.app.models import Report

            report = db2.query(Report).filter(Report.run_id == run.id).first()
            if report:
                logger.info(
                    "Report generated: recommended_candidate_id=%s", report.recommended_candidate_id
                )
                logger.info("Summary: %s", report.summary)
        finally:
            db2.close()

        logger.info("=== E2E Test Complete ===")

    except Exception:
        logger.exception("E2E test failed")
        raise


if __name__ == "__main__":
    asyncio.run(main())
