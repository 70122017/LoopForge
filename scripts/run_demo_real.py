# -*- coding: utf-8 -*-
"""使用真实 LLM 运行反思式优化演示（客服工单分类场景）。"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Candidate,
    CaseType,
    Dataset,
    OptimizationTask,
    Project,
    Report,
    Run,
    TaskStatus,
    TestCase,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("real")

def _load_model_config() -> dict[str, str]:
    key_env = "LOOPFORGE_GEPA_MODEL_API_KEY"
    if not os.environ.get(key_env, "").strip():
        raise RuntimeError(
            f"Missing model credential: set {key_env} before running this demo"
        )
    api_base = os.environ.get("LOOPFORGE_GEPA_MODEL_API_BASE", "").strip()
    model_name = os.environ.get("LOOPFORGE_GEPA_MODEL_NAME", "").strip()
    if not api_base or not model_name:
        raise RuntimeError(
            "Set LOOPFORGE_GEPA_MODEL_API_BASE and LOOPFORGE_GEPA_MODEL_NAME "
            "for the endpoint that issued the demo credential"
        )
    return {
        "provider": "openai",
        "model_name": model_name,
        "api_base": api_base,
        "api_key_env": key_env,
    }


async def main():
    model_config = _load_model_config()

    engine = create_engine(
        "sqlite:///./loopforge.db",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()

    try:
        # 1. 项目（客服分类，mock adapter，30% 失败率）
        project = Project(
            name="客服工单分类系统",
            adapter_type="mock",
            adapter_config={"failure_rate": 0.3},
        )
        db.add(project)
        db.commit()
        logger.info("项目 #%d: %s", project.id, project.name)

        # 2. 任务
        task = OptimizationTask(
            project_id=project.id,
            name="客服工单分类优化",
            artifact_type=ArtifactType.PROMPT,
            status=TaskStatus.READY,
            optimization_goal="提高口语化表达和模糊描述下的分类准确率，减少退款与支付的混淆，输出稳定 JSON",
        )
        db.add(task)
        db.commit()
        logger.info("任务 #%d: %s", task.id, task.name)

        # 3. 起始 Prompt（故意简单，有优化空间）
        base_prompt = (
            "你是一个客服工单分类助手。判断工单类型，返回分类结果。"
            "类型：账号、支付、物流、退款、其他。请以JSON格式返回。"
        )
        artifact = Artifact(
            task_id=task.id,
            artifact_type=ArtifactType.PROMPT,
            content_hash="v1",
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
        logger.info("起始版本 v1.0")

        # 4. 测试用例（含口语化、易混淆）
        dataset = Dataset(task_id=task.id, name="客服分类测试集")
        db.add(dataset)
        db.flush()
        cases = [
            ("钱扣了但是订单没成功", "payment"),
            ("买错了怎么把钱退回来", "refund"),
            ("我的快递三天都没动", "logistics"),
            ("账号登不上去了", "account"),
            ("付了两次款怎么办", "payment"),
            ("申请退货退款", "refund"),
            ("物流显示签收但我没收到", "logistics"),
            ("密码忘记了怎么重置", "account"),
            ("扣款成功但页面显示未支付", "payment"),
            ("能退钱吗", "refund"),
            ("怎么查快递到哪了", "logistics"),
            ("账户被冻结了", "account"),
        ]
        for q, exp in cases:
            db.add(
                TestCase(
                    dataset_id=dataset.id,
                    case_type=CaseType.SEED,
                    question=q,
                    expected_answer=exp,
                    confidence=1.0,
                )
            )
        db.commit()
        logger.info("测试用例 %d 条", len(cases))

        # 5. Run（配置真实 LLM）
        run = Run(
            task_id=task.id,
            run_label="Real-Run-1",
            start_artifact_version_id=version.id,
            max_rounds=3,
            run_config={
                "max_rounds": 3,
                "max_candidates_per_round": 4,
                "candidate_local_repair_ratio": 0.5,
                "gepa_model": model_config,
            },
        )
        db.add(run)
        db.commit()
        run_id = run.id
        logger.info("Run #%d（真实 LLM）", run_id)

        # 6. 用真实的 LoopRunner 跑
        from packages.loop_core.runner import LoopRunner

        runner = LoopRunner(SessionLocal)
        result = await runner.execute(run_id)

        logger.info("========== 结果 ==========")
        logger.info(
            "基线: %.3f -> 最佳: %.3f (提升 %+.3f)",
            result.get("baseline_score", 0),
            result.get("best_score", 0),
            result.get("improvement", 0),
        )
        logger.info(
            "轮次: %s, 候选: %s, Token: %s",
            result.get("rounds"),
            result.get("candidates"),
            result.get("tokens_consumed"),
        )

        # 汇总候选
        cands = (
            db.query(Candidate)
            .filter(Candidate.run_id == run_id)
            .order_by(Candidate.composite_score.desc())
            .all()
        )
        logger.info("候选版本 %d 个:", len(cands))
        for c in cands[:6]:
            logger.info(
                "  C-%d: %s 分数=%.3f pareto=%s",
                c.id,
                c.mutation_strategy,
                c.composite_score or 0,
                c.is_pareto_optimal,
            )

        report = db.query(Report).filter(Report.run_id == run_id).first()
        if report:
            logger.info("报告已生成，推荐候选 C-%s", report.recommended_candidate_id)

    finally:
        db.close()
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
