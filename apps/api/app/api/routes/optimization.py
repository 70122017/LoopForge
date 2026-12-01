# -*- coding: utf-8 -*-
"""一键创建并运行优化任务的 API 端点。

前端只需调用一次，即可完成：
项目 + 任务 + Prompt版本 + 数据集 + 用例 + Run 的创建，并后台启动 Loop。
"""

import asyncio
import logging
from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field, SecretStr

from apps.api.app.core.database import SessionLocal
from apps.api.app.models import (
    Project, OptimizationTask, TaskStatus, ArtifactType,
    Artifact, ArtifactVersion, Dataset, TestCase, CaseType,
    Run, RunPhase,
)
from packages.loop_core.runtime_secrets import (
    clear_run_secrets,
    make_run_secret_ref,
    register_secret,
)

router = APIRouter(prefix="/api/optimization", tags=["optimization"])
logger = logging.getLogger(__name__)


class TestCaseInput(BaseModel):
    question: str
    expected_answer: str


class LLMInput(BaseModel):
    provider: str = "openai"
    model_name: str = "gpt-4o"
    api_base: str = "https://api.openai.com/v1"
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))


def _persistable_model_config(
    model: LLMInput,
    *,
    api_key_ref: str,
    api_key_env: str,
) -> dict:
    """Build model configuration that is safe to persist and return via APIs."""

    config = {
        "provider": model.provider,
        "model_name": model.model_name,
        "api_base": model.api_base,
        "api_key_env": api_key_env,
    }
    if model.api_key.get_secret_value():
        config["api_key_ref"] = api_key_ref
    return config


class RunRequest(BaseModel):
    project_name: str = "演示项目"
    task_name: str = "演示优化任务"
    artifact_type: str = "prompt"
    optimization_goal: str = ""
    prompt_content: str = ""
    test_cases: List[TestCaseInput] = Field(default_factory=list)
    max_rounds: int = Field(default=3, ge=1)
    max_candidates_per_round: int = Field(default=4, ge=1)
    max_tokens: Optional[int] = Field(default=None, ge=1)
    max_seconds: Optional[int] = Field(default=None, ge=1)
    split_seed: int = 0
    optimizer_seed: Optional[int] = None
    target_seed: Optional[int] = None
    adapter_type: str = "llm_classifier"
    failure_rate: float = Field(default=0.3, ge=0.0, le=1.0)
    optimization_direction: str = "balanced"
    accuracy_weight: Optional[float] = None
    latency_weight: Optional[float] = None
    token_weight: Optional[float] = None
    llm: LLMInput = Field(default_factory=LLMInput)
    test_llm: LLMInput = Field(default_factory=LLMInput)


def _run_in_background(run_id: int, *, resume_from_checkpoint: bool = False):
    """在独立线程中执行 LoopRunner（每个 run 一个独立事件循环）。

    用独立线程 + 独立事件循环，避免同步 SQLAlchemy 阻塞 FastAPI 主事件循环，
    从而规避 LLM 异步请求无法被处理导致的死锁。
    """
    import threading
    from packages.loop_core.runner import LoopRunner
    from packages.loop_core.controller import RunController

    def _sync_run():
        async def _task():
            runner = LoopRunner(SessionLocal)
            controller = RunController(SessionLocal, run_id)
            try:
                return await runner.execute(
                    run_id,
                    controller=controller,
                    resume_from_checkpoint=resume_from_checkpoint,
                )
            except Exception as e:
                logger.exception("后台 Run %d 失败", run_id)
                db = SessionLocal()
                try:
                    run = db.query(Run).filter(Run.id == run_id).first()
                    if run:
                        run.phase = RunPhase.FAILED
                        run.stop_reason = (str(e) or type(e).__name__)[:200]
                        db.commit()
                finally:
                    db.close()

        try:
            asyncio.run(_task())
        finally:
            # A paused run can resume in the same API process using its opaque
            # request-scoped references. Completed/failed runs must forget the
            # credentials immediately. After a process restart, resume requires
            # the configured environment-backed secret instead.
            db = SessionLocal()
            try:
                run = db.query(Run).filter(Run.id == run_id).first()
                if run is None or run.phase != RunPhase.PAUSED:
                    clear_run_secrets(run_id)
            finally:
                db.close()

    t = threading.Thread(target=_sync_run, daemon=True)
    t.start()


class GenerateCasesRequest(BaseModel):
    test_cases: List[TestCaseInput]
    count: int = 6
    llm: LLMInput = Field(default_factory=LLMInput)


@router.post("/generate-cases")
async def generate_cases(body: GenerateCasesRequest):
    """用大模型根据种子用例生成变体。"""
    if not body.test_cases:
        return {"error": "请先提供至少一条种子用例"}
    from packages.loop_core.llm_client import LLMClient, LLMConfig

    client = LLMClient(LLMConfig(
        provider=body.llm.provider, model_name=body.llm.model_name,
        api_base=body.llm.api_base,
        api_key=body.llm.api_key.get_secret_value(),
        temperature=0.7,
    ))
    try:
        _seed_lines = [tc.question + " | " + tc.expected_answer for tc in body.test_cases]
        seeds = chr(10).join(_seed_lines)
        system_prompt = (
            "你是测试用例生成专家。根据种子用例生成更多变体，用于测试 AI 鲁棒性。"
            "变体类型：同义改写、口语化、省略说法、边界输入。"
            "铁律：每个生成的变体只能基于一条种子用例，只继承该种子单一、完整的答案标签。"
            "严禁把多个种子的答案合并，严禁在一个 expected_answer 里写多个标签（如 payment,refund）。"
            "只返回 JSON 对象，含 cases 数组，每项有 question 和 expected_answer 两个字段。"
        )
        user_prompt = ("种子用例：" + chr(10) + seeds + chr(10) + chr(10) +
                       "请生成 " + str(body.count) + " 个变体用例")
        resp = await client.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
            response_format={"type": "json_object"},
        )
        data = resp.parsed or {}
        _cases = data.get("cases", [])
        result = []
        for _c in _cases:
            if isinstance(_c, dict) and _c.get("question") and _c.get("expected_answer"):
                result.append({"question": _c["question"], "expected_answer": _c["expected_answer"]})
        return {"cases": result, "count": len(result)}
    finally:
        await client.close()


@router.post("/run")
async def run_optimization_now(body: RunRequest):
    """创建所有实体并后台启动优化。"""
    if body.artifact_type not in ("prompt", "skill"):
        return {"error": "artifact_type 必须是 prompt 或 skill"}
    if not body.prompt_content.strip():
        return {"error": "prompt_content 不能为空"}
    if not body.test_cases:
        return {"error": "至少需要一条测试用例"}

    # 用例数上限保护：避免候选评估阶段几百次 LLM 调用导致极慢或卡死
    MAX_CASES = 50
    if len(body.test_cases) > MAX_CASES:
        logger.warning("用例数 %d 超过上限 %d，自动截断到 %d", len(body.test_cases), MAX_CASES, MAX_CASES)
        body.test_cases = body.test_cases[:MAX_CASES]

    db = SessionLocal()
    registered_run_id = None
    background_started = False
    try:
        # 1. 项目
        project = Project(
            name=body.project_name, adapter_type=body.adapter_type,
            adapter_config={"failure_rate": body.failure_rate},
        )
        db.add(project)
        db.commit()
        db.refresh(project)

        # 2. 任务
        task = OptimizationTask(
            project_id=project.id, name=body.task_name,
            artifact_type=ArtifactType(body.artifact_type),
            optimization_goal=body.optimization_goal,
            status=TaskStatus.READY,
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        # 3. Prompt 版本
        artifact = Artifact(task_id=task.id, artifact_type=ArtifactType(body.artifact_type), content_hash="v1")
        db.add(artifact)
        db.flush()
        version = ArtifactVersion(artifact_id=artifact.id, version_label="v1.0", content=body.prompt_content)
        db.add(version)
        db.commit()
        db.refresh(version)

        # 4. 数据集 + 用例
        dataset = Dataset(task_id=task.id, name=body.task_name + "测试集")
        db.add(dataset)
        db.flush()
        for tc in body.test_cases:
            db.add(TestCase(
                dataset_id=dataset.id, case_type=CaseType.SEED,
                question=tc.question, expected_answer=tc.expected_answer, confidence=1.0,
            ))
        db.commit()

        # 5. Run
        run = Run(
            task_id=task.id, run_label="Web-Run",
            start_artifact_version_id=version.id, max_rounds=body.max_rounds,
            run_config={
                "max_rounds": body.max_rounds,
                "max_candidates_per_round": body.max_candidates_per_round,
                "max_tokens": body.max_tokens,
                "max_seconds": body.max_seconds,
                "seed": body.split_seed,
                "optimizer_seed": body.optimizer_seed,
                "target_seed": body.target_seed,
                "candidate_local_repair_ratio": 0.5,
                "optimization_direction": body.optimization_direction,
                "accuracy_weight": body.accuracy_weight,
                "latency_weight": body.latency_weight,
                "token_weight": body.token_weight,
            },
        )
        db.add(run)
        db.flush()
        registered_run_id = run.id
        optimizer_ref = make_run_secret_ref(run.id, "optimizer")
        target_ref = make_run_secret_ref(run.id, "target")
        run.run_config = {
            **run.run_config,
            "gepa_model": _persistable_model_config(
                body.llm,
                api_key_ref=optimizer_ref,
                api_key_env="LOOPFORGE_GEPA_MODEL_API_KEY",
            ),
            "test_model": _persistable_model_config(
                body.test_llm,
                api_key_ref=target_ref,
                api_key_env="LOOPFORGE_TEST_MODEL_API_KEY",
            ),
        }
        register_secret(optimizer_ref, body.llm.api_key.get_secret_value())
        register_secret(target_ref, body.test_llm.api_key.get_secret_value())
        db.commit()
        db.refresh(run)
        run_id = run.id

        # 6. 后台启动
        _run_in_background(run_id)
        background_started = True
        logger.info("已后台启动 Run %d", run_id)

        return {
            "run_id": run_id,
            "project_id": project.id,
            "task_id": task.id,
            "test_case_count": len(body.test_cases),
            "status": "started",
        }
    finally:
        if registered_run_id is not None and not background_started:
            clear_run_secrets(registered_run_id)
        db.close()
