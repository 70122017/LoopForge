"""一键创建并运行优化任务的 API 端点。

前端只需调用一次，即可完成：
项目 + 任务 + Prompt版本 + 数据集 + 用例 + Run 的创建，并后台启动 Loop。
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr

from apps.api.app.core.database import SessionLocal
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Candidate,
    CaseType,
    Dataset,
    Execution,
    OptimizationTask,
    Project,
    Run,
    RunPhase,
    TaskStatus,
    TestCase,
)
from packages.evaluation.graders import Grader
from packages.evaluation.iteration_grading import StrictJsonGrader
from packages.evaluation.splits import (
    create_frozen_split,
    explicit_split,
    optimization_question_key,
    validate_partition_inputs,
)
from packages.loop_core.runtime_secrets import (
    clear_run_secrets,
    make_run_secret_ref,
    register_secret,
)
from packages.optimizers import (
    GEPA_VERSION,
    SKILLOPT_VERSION,
    OptimizerPlan,
    check_skillopt,
    load_gepa,
)

router = APIRouter(prefix="/api/optimization", tags=["optimization"])
logger = logging.getLogger(__name__)


class TestCaseInput(BaseModel):
    question: str
    expected_answer: str
    partition: Literal["train", "validation", "locked_test"] | None = None
    family_id: str | None = Field(default=None, max_length=128)
    baseline_answer: str | None = None
    candidate_answer: str | None = None


class LLMInput(BaseModel):
    provider: str = "openai"
    model_name: str = "gpt-4o"
    api_base: str = "https://api.openai.com/v1"
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    output_limit: int | None = Field(default=None, ge=1, le=1024)
    json_output: bool = False
    thinking_disabled: bool = False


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
    for key in ("output_limit", "json_output", "thinking_disabled"):
        if getattr(model, key):
            config[key] = getattr(model, key)
    return config


class RunRequest(BaseModel):
    project_name: str = "演示项目"
    task_name: str = "演示优化任务"
    artifact_type: str = "prompt"
    optimization_goal: str = ""
    prompt_content: str = ""
    run_mode: Literal["evaluate", "compare", "optimize"] = "optimize"
    grader: Grader | StrictJsonGrader | None = None
    candidate_content: str | None = None
    test_cases: list[TestCaseInput] = Field(default_factory=list)
    max_rounds: int = Field(default=3, ge=1)
    max_candidates_per_round: int = Field(default=4, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_seconds: int | None = Field(default=None, ge=1)
    split_seed: int = 0
    optimizer_seed: int | None = None
    optimizer: OptimizerPlan | None = None
    target_seed: int | None = None
    adapter_type: str = "llm_classifier"
    failure_rate: float = Field(default=0.3, ge=0.0, le=1.0)
    optimization_direction: str = "balanced"
    accuracy_weight: float | None = None
    latency_weight: float | None = None
    token_weight: float | None = None
    llm: LLMInput = Field(default_factory=LLMInput)
    test_llm: LLMInput = Field(default_factory=LLMInput)


def _run_in_background(run_id: int, *, resume_from_checkpoint: bool = False):
    """在独立线程中执行 LoopRunner（每个 run 一个独立事件循环）。

    用独立线程 + 独立事件循环，避免同步 SQLAlchemy 阻塞 FastAPI 主事件循环，
    从而规避 LLM 异步请求无法被处理导致的死锁。
    """
    import threading

    from packages.loop_core.controller import RunController
    from packages.loop_core.runner import LoopRunner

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
                    # Keep the runner's specific stop reason and failure stage.
                    if run and not (run.phase == RunPhase.FAILED and run.stop_reason):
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
    test_cases: list[TestCaseInput]
    count: int = 6
    llm: LLMInput = Field(default_factory=LLMInput)


@router.post("/generate-cases")
async def generate_cases(body: GenerateCasesRequest):
    """用大模型根据种子用例生成变体。"""
    if not body.test_cases:
        return {"error": "请先提供至少一条种子用例"}
    if any(case.partition is not None or case.family_id is not None for case in body.test_cases):
        return {"error": "分区题单不可用于生成变体"}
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


def _validate_plan(body: RunRequest) -> str | None:
    if body.optimizer:
        try:
            body.optimizer.validate_task(
                body.run_mode, body.artifact_type, body.adapter_type, body.grader, len(body.test_cases)
            )
        except ValueError as exc:
            return str(exc)
    explicit = any(c.partition is not None or c.family_id is not None for c in body.test_cases)
    if body.optimizer and body.optimizer.training_review:
        if not explicit:
            return "开发题复核仅支持明确分区"
        try:
            body.optimizer.training_review.eligible([c for c in body.test_cases if c.partition == "train"])
        except ValueError as exc:
            return str(exc)
    skillopt = body.optimizer and body.optimizer.engine == "skillopt"
    dynamic = skillopt and body.optimizer.train_batch_size is not None
    if skillopt and any(text not in body.prompt_content for text in body.optimizer.protected_text):
        return "受保护的片段必须逐字出现在原稿中，请核对后再提交"
    if explicit:
        # A family manifest fixes the data split. Only a deliberate research
        # request can defer acceptance to the historical four-arm comparison.
        if not body.optimizer:
            return "明确分区需指定优化器"
        cohort = body.optimizer.defer_locked
        if cohort and not body.optimizer.acceptance_budget:
            return "分组延后验收需指定独立验收预算"
        # A dynamic job may include a 64-item development pool plus separate
        # validation and locked splits. Keep the existing limits for other jobs.
        limit = 128 if dynamic else 96
        if len(body.test_cases) > limit:
            return f"明确分区每次最多 {limit} 条用例，未截断题单。"
        if cohort and (not body.optimizer.max_target_calls or not body.optimizer.max_optimizer_calls):
            return "分组对照需要设置搜索作答和改写请求上限"
        if {c.partition for c in body.test_cases} != {"train", "validation", "locked_test"}:
            return "每题都要指定 partition，且开发、验证、锁定验收三个分区不能为空"
        if dynamic and sum(c.partition == "train" for c in body.test_cases) > (
            body.max_rounds * body.optimizer.train_batch_size
        ):
            return "最大轮数不足以覆盖全部开发题，请增加轮数或训练批大小"
        try:
            validate_partition_inputs((c.question, c.partition) for c in body.test_cases)
        except ValueError as exc:
            return str(exc)
        families = {}
        for row in body.test_cases:
            family = (row.family_id or "").strip().casefold()
            if not family or families.setdefault(family, row.partition) != row.partition:
                return "每题需要非空 family_id，同一题族不能跨分区"
        locked = sum(c.partition == "locked_test" for c in body.test_cases)
        if cohort and body.optimizer.acceptance_budget.max_target_calls < locked * 4:
            return "验收预算至少需要覆盖四组完整作答"
    else:
        limit = 96 if dynamic else 50
        if len(body.test_cases) > limit:
            return f"每次最多 {limit} 条用例，请拆分后提交。未截断题单。"
    if body.adapter_type not in {"mock", "mock_skill", "llm_classifier", "replay"}:
        return "不支持该执行方式"
    if body.run_mode == "compare":
        if not body.candidate_content or not body.candidate_content.strip():
            return "版本对比需要第二版内容"
        if body.candidate_content.strip() == body.prompt_content.strip():
            return "两个版本内容相同，请填写改版内容"
    elif body.candidate_content is not None:
        return "仅版本对比模式接受第二版内容"
    if body.run_mode != "optimize" and body.grader is None:
        return "请选择评测方式"
    replay = body.adapter_type == "replay"
    if replay and (body.run_mode == "optimize" or body.grader.kind == "judge"):
        return "本地回放仅支持固定版本和本地评分"
    if body.grader and body.grader.kind == "tool" and (
        body.artifact_type != "skill" or body.adapter_type not in {"mock_skill", "replay"}
    ):
        return "工具核对需要 Skill 和已记录的工具轨迹或模拟工具"
    if body.adapter_type == "mock_skill" and body.artifact_type != "skill":
        return "模拟工具仅用于 Skill"
    if body.artifact_type == "skill" and body.adapter_type == "mock":
        return "请选择 Skill 指令、轨迹回放或模拟工具"
    seen = set()
    for index, case in enumerate(body.test_cases, 1):
        if not case.question.strip() or not case.expected_answer.strip():
            return f"第 {index} 题缺少题目或参考答案"
        key = optimization_question_key(case.question) if explicit else case.question.strip()
        if body.run_mode == "optimize" and key in seen:
            return f"第 {index} 题与前面题目重复，请去重以避免跨分组泄漏"
        seen.add(key)
        if body.grader:
            try:
                body.grader.reference(case.expected_answer)
            except (ValueError, RecursionError) as exc:
                return f"第 {index} 题参考答案不符合评分规则，{exc}"
        if replay:
            if case.baseline_answer is None or (body.run_mode == "compare" and case.candidate_answer is None):
                return f"请提供第 {index} 题的回放输出"
        elif case.baseline_answer is not None or case.candidate_answer is not None:
            return "已有输出仅可在本地回放模式使用"
    return None


@router.get("/optimizers")
async def optimizer_capabilities():
    """Let the form check support before sending a paid job to an older server."""
    from packages.optimizers.skillopt_runtime import source_bytes

    capabilities = {"explicit_family_v1": True, "training_review_v1": True,
                    "single_partitioned_run": True, "skill_body_only": True}
    try:
        check_skillopt()
        source_bytes()
        capabilities["skillopt"] = SKILLOPT_VERSION
        capabilities["skillopt_review_v1"] = True
        capabilities["skillopt_official_defaults"] = True
    except ValueError as exc:
        capabilities["skillopt_error"] = str(exc)
    try:
        load_gepa()
    except ValueError as exc:
        return {**capabilities, "gepa_error": str(exc)}
    return {**capabilities, "gepa": GEPA_VERSION, "selection": ["pareto", "current_best"]}


@router.post("/reflection-demo")
async def reflection_demo():
    """No task input, model credentials, persistent jobs or network access."""
    from packages.benchmark.g03_offline import compare

    try:
        load_gepa()
    except ValueError as exc:
        return {"error": str(exc)}
    return await compare()


@router.post("/search-value-demo")
async def search_value_demo():
    """Run both fixed G04 scenarios. No credentials or form input accepted."""
    from packages.benchmark.g04_offline import compare

    try:
        load_gepa()
    except ValueError as exc:
        return {"error": str(exc)}
    return await compare()


@router.post("/run")
async def run_optimization_now(body: RunRequest):
    """创建所有实体并后台启动优化。"""
    return create_search_run(body, _run_in_background)


def create_search_run(body: RunRequest, start, *, isolated_sessions=None, business=None):
    """Persist the same validated job for the web worker or a supervised local runner."""
    if body.artifact_type not in ("prompt", "skill"):
        return {"error": "artifact_type 必须是 prompt 或 skill"}
    if not body.prompt_content.strip():
        return {"error": "prompt_content 不能为空"}
    if not body.test_cases:
        return {"error": "至少需要一条测试用例"}

    error = _validate_plan(body)
    if error:
        return {"error": error}
    header = ""
    if (body.artifact_type == "skill" and body.optimizer
            and body.optimizer.skillopt_profile == "official_defaults"):
        from packages.evaluation.skill_document import split_skill_document

        try:
            header, _ = split_skill_document(body.prompt_content)
        except ValueError as exc:
            return {"error": str(exc)}
    replay = body.adapter_type == "replay"
    instruction_skill = body.artifact_type == "skill" and body.adapter_type in {"llm_classifier", "replay"}

    db = (isolated_sessions or SessionLocal)()
    registered_run_id = None
    background_started = False
    try:
        # 1. 项目
        if business is None:
            project = Project(
                name=body.project_name, adapter_type=body.adapter_type,
                adapter_config={"failure_rate": body.failure_rate, "full_output": body.grader is not None},
            )
            db.add(project)
            db.flush()
        else:
            # Set only by the server after checking the completed evaluation and
            # the requester's project permissions, never from a RunRequest field.
            project = db.get(Project, business["project_id"])

        # 2. 任务
        review = body.optimizer.training_review if body.optimizer else None
        task = OptimizationTask(
            project_id=project.id, name=body.task_name,
            artifact_type=ArtifactType(body.artifact_type),
            optimization_goal=body.optimization_goal,
            status=TaskStatus.READY,
            config_snapshot={
                **({"skill_mode": "instructions"} if instruction_skill else {}),
                **({"explicit_partitions": True, "defer_locked": body.optimizer.defer_locked}
                   if body.test_cases[0].partition else {}),
                **({"training_review_fingerprint": review.fingerprint} if review else {}),
            },
        )
        db.add(task)
        db.flush()

        # 3. Prompt 版本
        artifact = Artifact(task_id=task.id, artifact_type=ArtifactType(body.artifact_type), content_hash="v1")
        db.add(artifact)
        db.flush()
        version = ArtifactVersion(artifact_id=artifact.id, version_label="v1.0", content=body.prompt_content)
        db.add(version)
        db.flush()

        # 4. 数据集 + 用例
        dataset = Dataset(task_id=task.id, name=body.task_name + "测试集")
        db.add(dataset)
        db.flush()
        records = [
            TestCase(dataset_id=dataset.id, case_type=CaseType.SEED,
                     question=tc.question, expected_answer=tc.expected_answer, confidence=1.0)
            for tc in body.test_cases
        ]
        db.add_all(records)
        db.flush()

        frozen = {}
        if business is not None:
            frozen["business_iteration"] = {
                **business,
                "case_ids": {
                    str(record.id): uid
                    for record, uid in zip(records, business["case_ids"], strict=True)
                },
            }
        seed = body.optimizer_seed
        rounds = body.max_rounds
        optimizer = body.optimizer.model_dump() if body.optimizer else {}
        if optimizer.get("skillopt_profile") is None:
            optimizer.pop("skillopt_profile", None)
        if body.run_mode == "optimize":
            # Freeze and check the actual DB IDs before scheduling any model work.
            try:
                split = (explicit_split(records, body.test_cases, seed=body.split_seed)
                         if body.test_cases[0].partition
                         else create_frozen_split(records, seed=body.split_seed))
            except ValueError as exc:
                return {"error": str(exc)}
            frozen["dataset_split"] = split.to_dict()
        if optimizer.get("skillopt_profile") == "official_defaults":
            from packages.optimizers.skillopt_business import steps_for
            from packages.optimizers.skillopt_runtime import defaults

            required = steps_for(len(split.train_ids))
            if "max_rounds" in body.model_fields_set and rounds < required:
                return {"error": f"SkillOpt 官方训练需 {required} 个普通步，超过最大轮次 {rounds}。请提高上限或留空。"}
            rounds = required
            if seed is None:
                seed = defaults()["seed"]

        # 5. Run
        run = Run(
            task_id=task.id, run_label="Web-Run",
            start_artifact_version_id=version.id, max_rounds=rounds,
            run_config={
                **frozen,
                **({"skill_header_length": len(header)} if header else {}),
                "run_mode": body.run_mode,
                **({"optimizer": optimizer} if optimizer else {}),
                "execution_source": body.adapter_type,
                **({"grader": body.grader.model_dump()} if body.grader else {}),
                "max_rounds": rounds,
                "max_candidates_per_round": body.max_candidates_per_round,
                "max_tokens": body.max_tokens,
                "max_seconds": body.max_seconds,
                "seed": body.split_seed,
                "optimizer_seed": seed,
                "target_seed": body.target_seed,
                "candidate_local_repair_ratio": 0.5,
                "optimization_direction": body.optimization_direction,
                "accuracy_weight": body.accuracy_weight,
                "latency_weight": body.latency_weight,
                "token_weight": body.token_weight,
            },
        )
        if business and ("amount_plan" in business or "max_optimizer_tokens" in business):
            from apps.api.app.iteration_amount import budget_fingerprint

            task.config_snapshot = {
                **task.config_snapshot,
                **({"amount_plan": business["amount_plan"]} if "amount_plan" in business else {}),
                "amount_guard": budget_fingerprint(run.run_config),
            }
        db.add(run)
        db.flush()
        variants = [(version, "baseline_answer")]
        if body.run_mode == "compare":
            second = ArtifactVersion(
                artifact_id=artifact.id, version_label="v2.0", content=body.candidate_content,
                parent_version_id=version.id, mutation_strategy="manual",
            )
            db.add(second)
            db.flush()
            db.add(Candidate(
                run_id=run.id, artifact_version_id=second.id, round_number=0,
                mutation_strategy="manual",
            ))
            variants.append((second, "candidate_answer"))
        if replay:
            for variant, field in variants:
                db.add_all([
                    Execution(run_id=run.id, artifact_version_id=variant.id, test_case_id=record.id,
                              answer=getattr(item, field))
                    for item, record in zip(body.test_cases, records, strict=True)
                ])
        registered_run_id = run.id
        optimizer_ref = make_run_secret_ref(run.id, "optimizer")
        target_ref = make_run_secret_ref(run.id, "target")
        if business is not None:
            # Each request uses the original workbench transport and live ACL.
            # Do not look up or fall back to the legacy optimizer environment.
            api = business["api"]
            if api.get("scope") == "temporary":
                from apps.api.app import personal_models

                personal_models.bind(
                    db, business["owner"], personal_models.Personal.model_validate(api), run
                )
            info = {"model_name": api["model"], "api_base": api["endpoint"].removesuffix("/chat/completions")}
            run.run_config = {**run.run_config, "test_model": info, "gepa_model": info}
        elif not replay:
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
            if isolated_sessions is None:
                register_secret(optimizer_ref, body.llm.api_key.get_secret_value())
                register_secret(target_ref, body.test_llm.api_key.get_secret_value())
        db.commit()
        db.refresh(run)
        run_id = run.id

        # 6. 后台启动
        try:
            start(run_id)
        except (RuntimeError, OSError) as exc:
            if not business:
                raise
            from apps.api.app.iteration_inputs import settle_holdout

            db.refresh(run)
            if run.phase == RunPhase.CREATED:
                # Submission committed before Thread.start(). Nothing was sent.
                run.phase = RunPhase.FAILED
                task.status = TaskStatus.FAILED
                run.stop_reason = "worker_start_failed"
                settle_holdout(db, run, set())
                db.commit()
            raise HTTPException(503, "自动迭代未能启动，请检查运行状态") from exc
        background_started = True
        logger.info("已提交 Run %d", run_id)

        return {
            "run_id": run_id,
            "project_id": project.id,
            "task_id": task.id,
            "test_case_count": len(body.test_cases),
            "status": "started",
        }
    finally:
        if isolated_sessions is None and registered_run_id is not None and not background_started:
            clear_run_secrets(registered_run_id)
        db.close()
