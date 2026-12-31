"""Loop Runner: executes a complete optimization run end-to-end.

Wires together: DB, Adapter, reflective optimizer, LLM Client, Evaluator.
This is the main execution engine that the Celery task calls.
"""

import asyncio
import difflib
import inspect
import json
import logging
import math
import os
from collections.abc import Callable
from datetime import datetime
from threading import Lock

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api.app.models import (
    Artifact,
    ArtifactVersion,
    Candidate,
    CandidateStatus,
    CaseType,
    Checkpoint,
    Dataset,
    Execution,
    MetricDefinition,
    MetricDirection,
    MetricResult,
    OptimizationTask,
    Project,
    Reflection,
    Report,
    Run,
    RunPhase,
    TaskStatus,
    TestCase,
    Trace,
)
from packages.adapters.errors import ADAPTER_REQUEST_ERRORS
from packages.adapters.protocol import AdapterRequest, AdapterResponse
from packages.evaluation.business_risk import paired_risk
from packages.evaluation.comparison import EvaluationResult, TrialKey, fingerprint
from packages.evaluation.iteration_grading import load_grader
from packages.evaluation.iteration_grading import observation as score_observation
from packages.evaluation.judge import RegressionChecker
from packages.evaluation.metrics import (
    EvaluationConfig,
    MetricCalculator,
    ScoredExecution,
)
from packages.evaluation.metrics import MetricDirection as EvalMetricDirection
from packages.evaluation.splits import (
    FrozenDatasetSplit,
    cases_for_ids,
    compute_dataset_hash,
    create_frozen_split,
    validate_frozen_split,
)
from packages.gepa_optimizer.pareto import CandidateScore, ParetoSelector
from packages.loop_core.budget import (
    BudgetConfig,
    BudgetTracker,
    ResourceBudgetExhausted,
    paired_acceptance_calls,
)
from packages.loop_core.controller import RunController
from packages.loop_core.fixed import evaluate_fixed
from packages.loop_core.llm_client import LLMClient, LLMConfig, LLMUsageError
from packages.loop_core.progress import emitter
from packages.loop_core.runtime_secrets import resolve_model_api_key
from packages.loop_core.state_machine import StopReason
from packages.optimizers import GEPA_VERSION, SKILLOPT_VERSION, OptimizerPlan
from packages.optimizers.acceptance import frozen_identity
from packages.optimizers.official_gepa import BATCH_PROTOCOL
from packages.optimizers.skillopt_bridge import run_skillopt
from packages.optimizers.skillopt_probes import fingerprint as question_fingerprint
from packages.optimizers.skillopt_review import field_checks
from packages.optimizers.skillopt_site_report import locked_panel, site_assessment
from packages.optimizers.web import assessed_attempts, run_official

logger = logging.getLogger(__name__)


def _case_partition(run, case_id):
    """Never infer that a case may be reflected on from the presence of an answer."""
    if run is not None and run.phase == RunPhase.REPORTING:
        return "locked_test"
    config = getattr(run, "run_config", None) or {}
    split = config.get("dataset_split") or {}
    if config.get("run_mode") in {"evaluate", "compare"} or split.get("mode") == "fixed":
        return "execution"
    if case_id in split.get("locked_test_ids", ()):
        return "locked_test"
    if split.get("mode") != "demo" and case_id in split.get("validation_ids", ()):
        return "validation"
    return "development" if case_id in split.get("train_ids", ()) else "execution"


class LoopRunner:
    """Executes the project's GEPA-inspired reflective optimization baseline.

    Coordinates:
    1. Loading run configuration from DB
    2. Instantiating the adapter for the target AI application
    3. Running the reflective optimization loop round by round
    4. Persisting all results, candidates, and reports
    """

    ERROR_COST_PENALTY = 1_000_000_000.0

    def __init__(
        self,
        db_session_factory,
        *,
        adapter_factory: Callable | None = None,
        llm_client_factory: Callable | None = None,
        budget_factory: Callable | None = None,
        progress_emitter=emitter,
    ):
        self.db_session_factory = db_session_factory
        self.adapter_factory = adapter_factory
        self.llm_client_factory = llm_client_factory
        self.budget_factory = budget_factory or BudgetTracker
        self.progress_emitter = progress_emitter

    async def execute(
        self,
        run_id: int,
        controller: RunController | None = None,
        *,
        resume_from_checkpoint: bool = False,
    ) -> dict:
        """Execute a full optimization run.

        If a controller is provided, supports cooperative pause and checkpoint
        capture. ``resume_from_checkpoint`` restores the last completed safe
        boundary without re-running the baseline or completed rounds.
        Returns summary dict with status, recommended version, and metrics.
        """
        db: Session = self.db_session_factory()
        adapter = None
        llm_client = None
        budget = None
        spending = None
        locked_questions: dict[str, str] = {}
        dispatched: set[str] = set()
        dispatch_lock = Lock()
        closed = False

        def record_dispatch(question):
            # Cancelling an asyncio.to_thread await cannot stop the transport.
            # Either mark the dispatch before settlement or prevent the send.
            with dispatch_lock:
                if closed:
                    raise RuntimeError("迭代已结束")
                if locked_questions:
                    dispatched.add(locked_questions[question])

        def settle(run):
            nonlocal closed
            if (run.run_config or {}).get("business_iteration"):
                from apps.api.app.iteration_inputs import settle_holdout

                with dispatch_lock:
                    closed = True
                settle_holdout(db, run, dispatched)

        try:
            run = db.query(Run).filter(Run.id == run_id).first()
            if not run:
                raise ValueError(f"Run {run_id} not found")

            task = db.query(OptimizationTask).filter(OptimizationTask.id == run.task_id).first()
            project = db.query(Project).filter(Project.id == task.project_id).first()
            business = run.run_config.get("business_iteration")
            amount_guard = (task.config_snapshot or {}).get("amount_guard")
            if amount_guard or (business or {}).get("max_micro_cny") is not None:
                from apps.api.app.iteration_amount import Spending, budget_fingerprint

                if amount_guard != budget_fingerprint(run.run_config):
                    raise ValueError("迭代预算与已确认的模型计划不一致")
                if business.get("max_micro_cny") is not None:
                    spending = Spending(business)
            if business and "api" in business:
                if business["project_id"] != project.id:
                    raise ValueError("迭代来源项目不匹配")
                # Existing workspaces may contain offline, Agent and text tasks.
                # A run-scoped target must not change any other task's adapter.
                project = Project(
                    id=project.id, name=project.name, adapter_type="llm_classifier",
                    adapter_config={"full_output": True},
                )

            logger.info("Starting run %s: %s (type=%s)", run_id, task.name, task.artifact_type.value)

            if resume_from_checkpoint and controller is None:
                raise ValueError("checkpoint resume requires a RunController")

            # Update run state
            run.phase = RunPhase.VALIDATING
            if run.run_config.get("run_mode"):
                task.status = TaskStatus.RUNNING
            if not resume_from_checkpoint or run.started_at is None:
                run.started_at = datetime.now()
            run.completed_at = None
            db.commit()

            # Load evaluation config from run snapshot
            eval_config = self._load_eval_config(run.run_config, task.artifact_type.value)
            valid_config, config_error = eval_config.validate()
            if not valid_config:
                raise ValueError(f"Invalid evaluation config: {config_error}")
            self._validate_supported_metrics(eval_config)

            # Load test cases
            test_cases = self._load_test_cases(db, task.id)
            if not test_cases:
                raise ValueError("No test cases found for task")
            invalid_weight_ids = [
                case.id
                for case in test_cases
                if not math.isfinite(float(case.weight)) or float(case.weight) <= 0
            ]
            if invalid_weight_ids:
                raise ValueError(
                    f"Test case weights must be finite and greater than zero: {invalid_weight_ids}"
                )
            fixed = run.run_config.get("run_mode") in {"evaluate", "compare"}
            replay = project.adapter_type == "replay"
            grader = load_grader(run.run_config["grader"]) if run.run_config.get("grader") else None
            plan = None
            if run.run_config.get("optimizer") is not None:
                options = dict(run.run_config["optimizer"])
                if options.get("engine") == "skillopt":
                    # Existing stored jobs predate the explicit protocol marker.
                    options.setdefault("skillopt_profile", "legacy")
                plan = OptimizerPlan.model_validate(options)
                plan.validate_task(
                    run.run_config.get("run_mode"), task.artifact_type.value, project.adapter_type,
                    grader, len(test_cases),
                )
            engine = plan.engine if plan else "legacy"
            skillopt = engine == "skillopt"
            official = engine in {"gepa", "skillopt"}
            engine_version = SKILLOPT_VERSION if skillopt else GEPA_VERSION
            if official and resume_from_checkpoint:
                raise ValueError("官方优化器暂不支持从旧版检查点恢复")
            if fixed and not grader:
                raise ValueError("固定版本评测需要预先指定评分方式")
            if replay and (not fixed or grader.kind == "judge"):
                raise ValueError("本地回放禁止模型调用")
            if grader:
                for case in test_cases:
                    grader.reference(case.expected_answer or "")
            split = self._load_or_create_dataset_split(db, run, test_cases)
            snapshot = task.config_snapshot or {}
            if snapshot.get("explicit_partitions"):
                # Before single-run manifests, only SkillOpt could use immediate
                # acceptance with this split. Never open an old study by accident.
                deferred_on_creation = snapshot.get("defer_locked", not skillopt)
                if (split.strategy != "explicit_family_v1" or not plan
                        or plan.defer_locked != deferred_on_creation
                        or (deferred_on_creation and not plan.acceptance_budget)):
                    raise ValueError("原始分区、验收方式或统一验收预算与任务不一致")
            if fixed != (split.mode == "fixed"):
                raise ValueError("任务模式与冻结题单不一致")
            if plan and (split.mode != "separated" or any(c.weight != 1 for c in test_cases)):
                raise ValueError("优化器对照需要等权且独立划分的题目")
            train_cases = cases_for_ids(test_cases, split.train_ids)
            review = plan.training_review if plan else None
            if (task.config_snapshot or {}).get("training_review_fingerprint") != (
                review.fingerprint if review else None
            ):
                raise ValueError("开发题复核配置与创建任务时不一致")
            if review:
                if split.strategy != "explicit_family_v1":
                    raise ValueError("开发题复核仅支持明确分区")
                # The original split stays intact for audit and cohort matching. Both
                # search engines receive only reviewed cases, including on resume.
                train_cases = review.eligible(train_cases)
            validation_cases = cases_for_ids(test_cases, split.validation_ids)
            locked_test_cases = cases_for_ids(test_cases, split.locked_test_ids)
            optimization_cases = self._unique_cases(train_cases + validation_cases)
            configured_critical_ids = {
                int(value) for value in run.run_config.get("critical_case_ids", [])
            }
            unknown_critical_ids = configured_critical_ids - {
                case.id for case in test_cases
            }
            if unknown_critical_ids:
                raise ValueError(
                    f"critical_case_ids reference unknown cases: {sorted(unknown_critical_ids)}"
                )
            critical_case_min_score = float(
                run.run_config.get("critical_case_min_score", 0.5)
            )
            if not math.isfinite(critical_case_min_score) or not (
                0.0 <= critical_case_min_score <= 1.0
            ):
                raise ValueError("critical_case_min_score must be between 0 and 1")
            logger.info("Loaded %d test cases", len(test_cases))
            self._log(
                db,
                run_id,
                f"校验完成：{len(train_cases)} 条训练 / {len(validation_cases)} 条验证 / {len(locked_test_cases)} 条锁定验收（{split.mode}模式）",
                "validating",
            )

            def _llm_log(msg: str) -> None:
                if run.phase != RunPhase.REPORTING:
                    self._log(db, run_id, msg, "llm")

            # Replay reads only the saved outputs. Local fixed graders never create a judge.
            transport = {"on_dispatch": record_dispatch} if business else {}
            if spending is not None:
                transport["spending"] = spending
            if not replay:
                target_config = self._load_test_llm_config(run.run_config, **transport)
                adapter = self._create_adapter(project, target_config, log=_llm_log)
                capability_ok, capability_error = self._ensure_skills_capability(adapter, task)
                if not capability_ok:
                    raise ValueError(capability_error)
                capability_ok, capability_error = self._ensure_metric_capabilities(
                    adapter, eval_config, run.run_config
                )
                if not capability_ok:
                    raise ValueError(capability_error)
            if not fixed or grader.kind == "judge":
                llm_config = self._load_llm_config(run.run_config, **transport)
                if self.llm_client_factory:
                    llm_client = self.llm_client_factory(llm_config, _llm_log)
                else:
                    llm_client = LLMClient(llm_config, log=_llm_log)

            # Load starting artifact version
            start_version = self._load_start_version(db, run)
            if not start_version:
                raise ValueError("No starting artifact version found")

            metric_definitions = self._ensure_metric_definitions(db, run, eval_config)

            # Budget tracker
            budget = self.budget_factory(BudgetConfig(
                max_rounds=run.max_rounds,
                max_tokens=run.run_config.get("max_tokens"),
                max_seconds=run.run_config.get("max_seconds"),
                max_candidates_per_round=run.run_config.get("max_candidates_per_round", 8),
                max_target_calls=plan.max_target_calls if plan else None,
                max_optimizer_calls=plan.max_optimizer_calls if plan else None,
            ))
            reserve = (business or {}).get("acceptance_target_calls")
            if reserve is not None:
                if reserve != paired_acceptance_calls(len(locked_test_cases)):
                    raise ValueError("验收预留次数与冻结题单不一致")
                budget.reserve_targets(reserve)
            require_usage = self._requires_usage(eval_config, run.run_config)
            if isinstance(llm_client, LLMClient):
                llm_client.before_retry = lambda tag: budget.record_call(tag, retry=True)
                llm_client.require_usage = require_usage
                llm_client.remaining_tokens = budget.remaining_tokens
            if isinstance(getattr(adapter, "llm", None), LLMClient):
                adapter.llm.before_retry = lambda tag: budget.record_call("target", retry=True)
                adapter.llm.require_usage = require_usage
                adapter.llm.remaining_tokens = budget.remaining_tokens
            if fixed:
                return await evaluate_fixed(
                    self, db, run, adapter, llm_client, start_version, validation_cases,
                    eval_config, metric_definitions, budget,
                )

            regression_threshold = float(
                run.run_config.get("regression_threshold", 0.95)
            )
            regression_metric_tolerances = {
                metric.name: metric.regression_tolerance
                for metric in eval_config.metrics
                if metric.regression_tolerance is not None
            }
            regression_metric_tolerances.update(
                run.run_config.get("regression_metric_tolerances", {})
            )
            regression_absolute_tolerances = run.run_config.get(
                "regression_absolute_tolerances", {}
            )
            regression_metric_names = self._regression_metric_names(
                eval_config,
                run.run_config,
                regression_metric_tolerances,
                regression_absolute_tolerances,
            )
            minimum_improvement = float(
                run.run_config.get("minimum_improvement", 1e-6)
            )
            if not math.isfinite(minimum_improvement) or minimum_improvement < 0:
                raise ValueError("minimum_improvement must be finite and non-negative")
            max_rounds_without_improvement = int(
                run.run_config.get("max_rounds_without_improvement", 3)
            )
            if max_rounds_without_improvement <= 0:
                raise ValueError("max_rounds_without_improvement must be greater than zero")
            optimizer_trace = {}
            if official:
                search = run_skillopt if skillopt else run_official
                label = f"SkillOpt {engine_version}" if skillopt else f"GEPA {engine_version} · {plan.selection}"
                self._log(db, run_id, f"官方 {label}", "optimizer")
                outcome = await search(
                    self,
                    db,
                    run,
                    plan,
                    adapter,
                    llm_client,
                    start_version,
                    train_cases,
                    validation_cases,
                    eval_config,
                    metric_definitions,
                    budget,
                    **(
                        {"reserved_fingerprints": {question_fingerprint(c.question) for c in locked_test_cases}}
                        if skillopt and plan.mixed_case_count else {}
                    ),
                    regression={
                        "regression_threshold": regression_threshold,
                        "metric_tolerances": regression_metric_tolerances,
                        "absolute_tolerances": regression_absolute_tolerances,
                    },
                    minimum_improvement=minimum_improvement,
                    require_usage=require_usage,
                )
                baseline_validation_scores = outcome.baseline
                metric_references = MetricCalculator.freeze_references(outcome.baseline, eval_config.metrics)
                MetricCalculator.compute_utilities(outcome.baseline, eval_config.metrics, metric_references)
                baseline_score = MetricCalculator.compute_composite(
                    outcome.baseline, eval_config.metrics
                )[0]
                all_candidates = outcome.candidates
                best_candidate = outcome.selected
                best_score = best_candidate.composite_score if best_candidate else baseline_score
                optimizer_trace = outcome.trace
                run.run_config = {
                    **run.run_config, "metric_references": metric_references, "evaluation_mode": split.mode,
                }
                start_round = run.max_rounds + 1  # Upstream owns the loop. Share the outer gate and report.
            elif resume_from_checkpoint:
                checkpoint = controller.load_latest_checkpoint()
                if checkpoint is None:
                    raise ValueError("No checkpoint is available for this run")
                state = checkpoint.get("state") or {}
                if state.get("resume_schema_version") != 1:
                    raise ValueError("Checkpoint does not contain resumable Loop state")

                metric_references = dict(run.run_config.get("metric_references") or {})
                baseline_executions, baseline_scores = self._load_persisted_scores(
                    db=db,
                    run=run,
                    artifact_version=start_version,
                    test_cases=optimization_cases,
                    candidate_id=0,
                    eval_config=eval_config,
                    metric_definitions=metric_definitions,
                    metric_references=metric_references,
                )
                baseline_validation_scores = self._scores_for_cases(
                    baseline_scores, validation_cases
                )
                baseline_score = MetricCalculator.compute_composite(
                    baseline_validation_scores, eval_config.metrics
                ).get(0, 0.0)

                current_candidate_id = state.get("current_candidate_id")
                current_candidate = (
                    db.query(Candidate).filter(Candidate.id == current_candidate_id).first()
                    if current_candidate_id is not None
                    else None
                )
                current_version = (
                    current_candidate.artifact_version
                    if current_candidate is not None
                    else start_version
                )
                current_score = float(state.get("current_score", baseline_score))
                if current_candidate is not None:
                    current_executions, current_scores = self._load_persisted_scores(
                        db=db,
                        run=run,
                        artifact_version=current_version,
                        test_cases=optimization_cases,
                        candidate_id=current_candidate.id,
                        eval_config=eval_config,
                        metric_definitions=metric_definitions,
                        metric_references=metric_references,
                    )
                else:
                    current_executions, current_scores = baseline_executions, baseline_scores

                best_candidate_id = state.get("best_candidate_id")
                best_candidate = (
                    db.query(Candidate).filter(Candidate.id == best_candidate_id).first()
                    if best_candidate_id is not None
                    else None
                )
                best_score = float(state.get("best_score", baseline_score))
                rounds_without_improvement = int(
                    state.get("rounds_without_improvement", 0)
                )
                completed_round = int(state.get("completed_round", 0))
                all_candidates = (
                    db.query(Candidate)
                    .filter(
                        Candidate.run_id == run.id,
                        Candidate.round_number <= completed_round,
                    )
                    .order_by(Candidate.id)
                    .all()
                )
                budget.restore(state.get("budget") or {})
                scored_for_failures = self._scores_for_cases(current_scores, train_cases)
                executions_for_failures = self._executions_for_cases(
                    current_executions, train_cases
                )
                start_round = completed_round + 1
                run.stop_reason = None
                self._log(
                    db,
                    run_id,
                    f"已从检查点恢复：从第 {start_round} 轮继续",
                    "resumed",
                )
            else:
                # ── Phase 1: Baseline ──
                run.phase = RunPhase.BASELINE
                db.commit()
                logger.info("Phase: BASELINE")
                self._log(
                    db,
                    run_id,
                    f"开始基线执行（训练+验证共 {len(optimization_cases)} 条用例）",
                    "baseline",
                )

                baseline_executions = await self._execute_against_cases(
                    db,
                    run,
                    adapter,
                    start_version,
                    optimization_cases,
                    label="基线执行",
                    budget=budget,
                    require_usage=require_usage,
                )

                traces_ok, trace_error = self._validate_skills_trace(
                    db, task, baseline_executions
                )
                if not traces_ok:
                    raise ValueError(trace_error)

                # ── Phase 2: Evaluate baseline ──
                run.phase = RunPhase.EVALUATING
                db.commit()
                logger.info("Phase: EVALUATING baseline")

                baseline_scores = await self._score_executions(
                    db,
                    baseline_executions,
                    eval_config,
                    llm_client,
                    optimization_cases,
                    metric_definitions=metric_definitions,
                    budget=budget,
                )
                metric_references = MetricCalculator.freeze_references(
                    baseline_scores, eval_config.metrics
                )
                MetricCalculator.compute_utilities(
                    baseline_scores, eval_config.metrics, metric_references
                )
                run.run_config = {
                    **(run.run_config or {}),
                    "metric_references": metric_references,
                    "evaluation_mode": split.mode,
                }
                db.commit()
                baseline_validation_scores = self._scores_for_cases(
                    baseline_scores, validation_cases
                )
                baseline_score = MetricCalculator.compute_composite(
                    baseline_validation_scores, eval_config.metrics
                ).get(0, 0.0)
                logger.info("Baseline composite score: %.3f", baseline_score)
                self._log(
                    db,
                    run_id,
                    f"基线评估完成，综合分 {baseline_score:.3f}",
                    "baseline",
                )
                await self.progress_emitter.emit_phase(
                    run_id,
                    "baseline_complete",
                    "Baseline evaluation complete",
                    best_score=baseline_score,
                    tokens_consumed=llm_client.total_usage.total_tokens,
                )

                current_version = start_version
                current_candidate = None
                current_score = baseline_score
                current_scores = baseline_scores
                best_score = baseline_score
                best_candidate = None
                rounds_without_improvement = 0
                all_candidates = []
                scored_for_failures = self._scores_for_cases(baseline_scores, train_cases)
                executions_for_failures = self._executions_for_cases(
                    baseline_executions, train_cases
                )
                start_round = 1

            # ── Legacy search only ──
            for round_num in range(start_round, run.max_rounds + 1):
                if budget.is_exhausted():
                    logger.info("Budget exhausted at round %d", round_num)
                    run.stop_reason = f"budget_exhausted:{budget.reason}"
                    break

                if plan:
                    count = len(self._pick_mutation_strategies(run.run_config))
                    limit = budget.batch_limit(count * len(optimization_cases), 1 + count)
                    if limit:
                        run.stop_reason = f"budget_exhausted:{limit}"
                        break
                run.current_round = round_num
                logger.info("=== Round %d / %d ===", round_num, run.max_rounds)
                self._log(db, run_id, f"开始第 {round_num} 轮（共 {run.max_rounds} 轮）", "round_start")

                # Reset per-round candidate counter
                budget.start_round()

                # Check for pause
                pause_state = self._build_checkpoint_state(
                    completed_round=round_num - 1,
                    current_candidate=current_candidate,
                    current_version=current_version,
                    current_score=current_score,
                    best_candidate=best_candidate,
                    best_score=best_score,
                    rounds_without_improvement=rounds_without_improvement,
                    budget=budget,
                )
                if self._check_pause(
                    controller,
                    round_num,
                    RunPhase.FAILURE_ANALYSIS.value,
                    pause_state,
                ):
                    run.stop_reason = "user_paused"
                    run.phase = RunPhase.PAUSED
                    if run.run_config.get("run_mode"):
                        task.status = TaskStatus.PAUSED
                    run.tokens_consumed = budget.state.tokens_used
                    run.elapsed_seconds = budget.elapsed_seconds
                    db.commit()
                    self._log(
                        db,
                        run_id,
                        "已在安全边界暂停；当前版本不会将暂停运行误标为完成",
                        "paused",
                    )
                    return {
                        "run_id": run_id,
                        "status": "paused",
                        "rounds": max(0, round_num - 1),
                        "candidates": len(all_candidates),
                        "tokens_consumed": budget.state.tokens_used,
                        "resume_supported": True,
                    }

                await self.progress_emitter.emit_phase(run_id, "round_start",
                    f"Starting round {round_num}/{run.max_rounds}",
                    round_num=round_num, max_rounds=run.max_rounds,
                    tokens_consumed=llm_client.total_usage.total_tokens)

                # ── Failure Analysis ──
                run.phase = RunPhase.FAILURE_ANALYSIS
                db.commit()
                failures = self._identify_failures(
                    scored_for_failures, train_cases, executions_for_failures,
                    quality_threshold=(run.run_config or {}).get("reflection_quality_threshold", 0.5),
                )
                self._log(db, run_id, f"失败分析：识别出 {len(failures)} 个失败案例", "failure_analysis")

                # ── Reflect ──
                run.phase = RunPhase.REFLECTING
                db.commit()
                logger.info("Phase: REFLECTING")
                self._log(db, run_id, f"反思式优化中：分析 {len(failures)} 个失败案例...", "reflecting")

                if failures:
                    budget.record_call("reflect")
                reflection_resp = await llm_client.reflect(
                    current_version.content,
                    task.optimization_goal or "",
                    failures,
                    [{"name": m.name, "weight": m.weight} for m in eval_config.metrics],
                )
                budget.record_tokens(reflection_resp.usage.total_tokens)
                reflection_data = reflection_resp.parsed or {}

                # Save reflection
                refl = Reflection(
                    run_id=run.id,
                    round_number=round_num,
                    parent_candidate_id=current_candidate.id if current_candidate else None,
                    failure_clusters=reflection_data.get("failure_clusters"),
                    root_cause_analysis=json.dumps(reflection_data.get("root_causes", [])),
                    improvement_suggestions=reflection_data.get("improvement_directions"),
                )
                db.add(refl)
                db.commit()
                _fc = reflection_data.get("failure_clusters", [])
                _n_clusters = len(_fc) if isinstance(_fc, (list, dict)) else 0
                _root_causes = reflection_data.get("root_causes", [])
                if not isinstance(_root_causes, list):
                    _root_causes = [_root_causes] if _root_causes else []
                _cause_summary = ""
                if _root_causes:
                    _parts = []
                    for _rc in _root_causes[:2]:
                        if isinstance(_rc, dict):
                            _parts.append(str(_rc.get("cause", ""))[:40])
                        else:
                            _parts.append(str(_rc)[:40])
                    _cause_summary = "；根因：" + "、".join(_parts)
                self._log(db, run_id, f"反思完成：{_n_clusters} 个失败模式{_cause_summary}", "reflecting")
                await self.progress_emitter.emit_phase(run_id, "reflection_complete",
                    "Reflection complete, {} failure clusters".format(
                        len(reflection_data.get("failure_clusters", []))),
                    round_num=round_num, max_rounds=run.max_rounds)

                if reflection_data.get("skip_mutation") is True:
                    run.stop_reason = "no_supported_prompt_change"
                    self._log(db, run_id, "本轮训练样本没有证据充分的指令改动，结束候选生成。", "reflecting")
                    break

                # ── Mutate ──
                run.phase = RunPhase.MUTATING
                db.commit()
                logger.info("Phase: MUTATING")
                self._log(db, run_id, "开始生成候选版本（局部修复 / 整体重写）", "mutating")

                candidates_this_round = []
                strategies = self._pick_mutation_strategies(run.run_config)

                for strategy in strategies:
                    if not budget.can_generate_candidate():
                        break

                    budget.record_call("mutate")
                    mutate_resp = await llm_client.mutate(
                        current_version.content,
                        task.optimization_goal or "",
                        reflection_data,
                        strategy,
                        task.artifact_type.value,
                    )
                    budget.record_tokens(mutate_resp.usage.total_tokens)
                    mutate_data = mutate_resp.parsed or {}

                    new_content = mutate_data.get("content", "")
                    if not new_content or len(new_content) < 10:
                        # diff 式：应用 changes 片段生成新内容
                        _changes = mutate_data.get("changes", [])
                        if isinstance(_changes, list) and _changes:
                            _nc = current_version.content
                            _applied = 0
                            for _ch in _changes:
                                if isinstance(_ch, dict):
                                    _find = _ch.get("find", "")
                                    _repl = _ch.get("replace", "")
                                    if _find and _find in _nc:
                                        _nc = _nc.replace(_find, _repl, 1)
                                        _applied += 1
                            if _applied > 0 and _nc != current_version.content:
                                new_content = _nc
                    if (
                        not new_content
                        or len(new_content) < 10
                        or new_content == current_version.content
                    ):
                        logger.warning("Mutator returned empty/short content for strategy %s", strategy)
                        continue

                    # Create artifact version
                    new_version = ArtifactVersion(
                        artifact_id=current_version.artifact_id,
                        version_label=f"v{run.id}.{round_num}.{len(candidates_this_round) + 1}",
                        content=new_content,
                        parent_version_id=current_version.id,
                        mutation_strategy=strategy,
                        change_summary=mutate_data.get("change_summary", ""),
                    )
                    db.add(new_version)
                    db.flush()

                    # Create candidate
                    candidate = Candidate(
                        run_id=run.id,
                        artifact_version_id=new_version.id,
                        parent_candidate_id=current_candidate.id if current_candidate else None,
                        round_number=round_num,
                        mutation_strategy=strategy,
                    )
                    db.add(candidate)
                    db.flush()
                    self._log(db, run_id, f"生成候选 C-{candidate.id}（{strategy} 策略）", "mutating")

                    candidates_this_round.append(candidate)
                    budget.record_candidate()

                db.commit()
                logger.info("Generated %d candidates", len(candidates_this_round))
                self._log(db, run_id, f"生成 {len(candidates_this_round)} 个候选版本", "mutating")
                await self.progress_emitter.emit_phase(run_id, "mutation_complete",
                    f"Generated {len(candidates_this_round)} candidates",
                    round_num=round_num, max_rounds=run.max_rounds,
                    candidates_count=len(candidates_this_round))

                if not candidates_this_round:
                    logger.warning("No candidates generated in round %d", round_num)
                    rounds_without_improvement += 1
                    budget.record_round()
                    if rounds_without_improvement >= max_rounds_without_improvement:
                        run.stop_reason = StopReason.NO_IMPROVEMENT
                        break
                    continue

                # ── Evaluate Candidates ──
                run.phase = RunPhase.CANDIDATE_EVALUATION
                db.commit()
                logger.info("Phase: CANDIDATE_EVALUATION")
                self._log(db, run_id, f"开始评估 {len(candidates_this_round)} 个候选（每条用例约 1 次 LLM 评判）", "candidate_evaluation")

                for candidate in candidates_this_round:
                    candidate.status = CandidateStatus.EVALUATING
                db.commit()

                candidate_scores_list = []
                candidate_results = {}
                candidate_budget_error = None
                for candidate in candidates_this_round:
                    try:
                        candidate_score, candidate_result = await self._evaluate_candidate(
                            db=db,
                            run=run,
                            task=task,
                            adapter=adapter,
                            llm_client=llm_client,
                            candidate=candidate,
                            optimization_cases=optimization_cases,
                            validation_cases=validation_cases,
                            eval_config=eval_config,
                            metric_definitions=metric_definitions,
                            metric_references=metric_references,
                            budget=budget,
                            require_usage=require_usage,
                        )
                    except ResourceBudgetExhausted as exc:
                        db.rollback()
                        candidate_budget_error = exc
                        break
                    candidate_scores_list.append(candidate_score)
                    candidate_results[candidate.id] = candidate_result

                if candidate_budget_error is not None:
                    reason = candidate_budget_error.reason
                    for candidate in candidates_this_round:
                        candidate.status = CandidateStatus.ELIMINATED
                        candidate.passed_constraints = False
                        candidate.regression_passed = False
                        candidate.is_pareto_optimal = False
                        candidate.scores = {
                            **(candidate.scores or {}),
                            "_budget_exhausted": reason,
                        }
                    run.stop_reason = f"budget_exhausted:{reason}"
                    all_candidates.extend(candidates_this_round)
                    budget.record_round()
                    db.commit()
                    self._log(
                        db,
                        run_id,
                        f"资源预算已耗尽（{reason}），本轮候选不参与选拔",
                        "candidate_evaluation",
                    )
                    break

                db.commit()

                await self.progress_emitter.emit_phase(run_id, "evaluation_complete",
                    "Candidate evaluation complete",
                    round_num=round_num, max_rounds=run.max_rounds)

                # ── Pareto Selection ──
                run.phase = RunPhase.PARETO_SELECTION
                db.commit()
                logger.info("Phase: PARETO_SELECTION")

                selector = ParetoSelector()
                # CandidateScore contains comparable utilities, so every
                # Pareto dimension is now higher-is-better.
                directions = {m.name: "higher_better" for m in eval_config.metrics}
                pareto = selector.select_pareto_front(candidate_scores_list, directions)

                for cs in candidate_scores_list:
                    is_pareto = any(p.candidate_id == cs.candidate_id for p in pareto)
                    candidate = db.query(Candidate).filter(Candidate.id == cs.candidate_id).first()
                    if candidate:
                        candidate.is_pareto_optimal = is_pareto
                db.commit()
                pareto_best = max((cs.composite_score for cs in pareto), default=0.0)
                self._log(db, run_id, f"Pareto 筛选完成：{len(pareto)} 个候选在前沿，本轮前沿最佳 {pareto_best:.3f}", "pareto_selection")
                await self.progress_emitter.emit_phase(run_id, "pareto_complete",
                    f"Pareto selection complete, {len(pareto)} on frontier",
                    round_num=round_num, max_rounds=run.max_rounds,
                    best_score=pareto_best)

                # ── Regression ──
                run.phase = RunPhase.REGRESSION
                db.commit()
                logger.info("Phase: REGRESSION")

                baseline_case_scores = self._raw_scores_by_case(
                    baseline_validation_scores if plan else baseline_scores, regression_metric_names
                )
                metric_directions = {
                    metric.name: metric.direction
                    for metric in eval_config.metrics
                    if metric.name in regression_metric_names
                }
                for candidate in candidates_this_round:
                    if not candidate.passed_constraints:
                        candidate.regression_passed = False
                        continue
                    candidate_scores = candidate_results[candidate.id]["scored"]
                    if plan:
                        candidate_scores = self._scores_for_cases(candidate_scores, validation_cases)
                    candidate_case_scores = self._raw_scores_by_case(candidate_scores, regression_metric_names)
                    passed, violations = RegressionChecker.check_regression(
                        baseline_case_scores,
                        candidate_case_scores,
                        regression_threshold=regression_threshold,
                        metric_directions=metric_directions,
                        metric_tolerances=regression_metric_tolerances,
                        absolute_tolerances=regression_absolute_tolerances,
                    )
                    candidate.regression_passed = passed
                    candidate.scores = {
                        **(candidate.scores or {}),
                        "_regression_violations": violations,
                    }
                    if not passed:
                        candidate.status = CandidateStatus.ELIMINATED
                db.commit()
                _n_reg_passed = sum(1 for c in candidates_this_round if c.regression_passed)
                self._log(db, run_id, f"回归验证：{_n_reg_passed} / {len(candidates_this_round)} 个候选通过", "regression")

                # Only a constraint- and regression-safe candidate can become
                # the next parent or the final recommendation.
                eligible = [
                    candidate
                    for candidate in candidates_this_round
                    if candidate.passed_constraints
                    and candidate.regression_passed
                    and candidate.status != CandidateStatus.ELIMINATED
                ]
                # Persist the Pareto frontier among candidates that are safe
                # after regression.  A preliminary frontier can contain a
                # candidate that is later eliminated, which is misleading in
                # reports and the UI.
                eligible_ids = {candidate.id for candidate in eligible}
                safe_pareto = selector.select_pareto_front(
                    [
                        score
                        for score in candidate_scores_list
                        if score.candidate_id in eligible_ids
                    ],
                    directions,
                )
                safe_pareto_ids = {score.candidate_id for score in safe_pareto}
                for candidate in candidates_this_round:
                    candidate.is_pareto_optimal = candidate.id in safe_pareto_ids
                db.commit()
                safe_pareto_candidates = [
                    candidate
                    for candidate in eligible
                    if candidate.id in safe_pareto_ids
                ]
                selected = max(
                    safe_pareto_candidates,
                    key=lambda candidate: candidate.composite_score or 0.0,
                    default=None,
                )
                round_best = selected.composite_score if selected else current_score
                improved = bool(
                    selected
                    and selected.composite_score is not None
                    and selected.composite_score > current_score + minimum_improvement
                )
                if improved:
                    current_candidate = selected
                    current_version = selected.artifact_version
                    current_score = float(selected.composite_score)
                    current_scores = candidate_results[selected.id]["scored"]
                    scored_for_failures = self._scores_for_cases(current_scores, train_cases)
                    executions_for_failures = self._executions_for_cases(
                        candidate_results[selected.id]["executions"], train_cases
                    )
                    rounds_without_improvement = 0
                    if current_score > best_score + minimum_improvement:
                        best_score = current_score
                        best_candidate = selected
                else:
                    rounds_without_improvement += 1

                self._log(
                    db,
                    run_id,
                    "第 {} 轮完成，本轮可用最佳 {:.3f}，全局最佳 {:.3f}{}".format(
                        round_num,
                        round_best,
                        best_score,
                        "，已更新父版本" if improved else "，保留当前父版本",
                    ),
                    "round_end",
                )

                all_candidates.extend(candidates_this_round)
                budget.record_round()

                # Check stop conditions
                if rounds_without_improvement >= max_rounds_without_improvement:
                    run.stop_reason = StopReason.NO_IMPROVEMENT
                    logger.info(
                        "Stopping: no improvement for %d rounds",
                        max_rounds_without_improvement,
                    )
                    break

                # Save checkpoint (controller or legacy)
                checkpoint_state = self._build_checkpoint_state(
                    completed_round=round_num,
                    current_candidate=current_candidate,
                    current_version=current_version,
                    current_score=current_score,
                    best_candidate=best_candidate,
                    best_score=best_score,
                    rounds_without_improvement=rounds_without_improvement,
                    budget=budget,
                )
                if controller:
                    controller.save_checkpoint(
                        round_num,
                        run.phase.value if run.phase else "unknown",
                        checkpoint_state,
                    )
                else:
                    self._save_checkpoint(db, run, round_num, checkpoint_state)

            if run.stop_reason is None:
                if budget.reason:
                    run.stop_reason = f"budget_exhausted:{budget.reason}"
                elif run.current_round >= run.max_rounds:
                    run.stop_reason = StopReason.MAX_ROUNDS

            # ── Generate Report ──
            run.phase = RunPhase.REPORTING
            db.commit()
            logger.info("Phase: REPORTING")

            # The locked partition is evaluated exactly once as a final
            # acceptance/release gate after validation selection.  It is never
            # exposed to the reflector or mutator, but because it can force a
            # fallback to baseline it is not claimed as a pure reporting-only
            # academic test set.
            locked_baseline_score = None
            locked_candidate_score = None
            locked_test_passed = None
            locked_test_incomplete_reason = None
            locked_test_constraint_violations = []
            locked_test_regression_violations = []
            deferred = bool(plan and plan.defer_locked)
            frozen_id = best_candidate.id if best_candidate else None
            frozen_version_id = best_candidate.artifact_version_id if best_candidate else None
            locked_result = None

            def usage_known(client):
                return deferred or not isinstance(client, LLMClient) or client.total_usage.reported

            site_skillopt = skillopt and optimizer_trace.get("profile") == "official_defaults"
            if site_skillopt:
                # Freeze training charges before either version sees a locked question.
                training_cost = {
                    "calls": dict(budget.state.calls),
                    "retries_included": budget.state.retries,
                    "total_tokens": budget.state.tokens_used
                    if usage_known(llm_client) and usage_known(getattr(adapter, "llm", None))
                    else None,
                }
            if skillopt and optimizer_trace.get("training_complete") is False:
                best_candidate = None
            if deferred:
                # The frozen winner is for later comparison only, never a recommendation.
                run.run_config = {**run.run_config, "cohort_batch_protocol": BATCH_PROTOCOL}
                run.run_config = {
                    **run.run_config,
                    "frozen_search": frozen_identity(run, split, test_cases, start_version, best_candidate),
                }
                best_candidate = None
            if reserve is not None:
                budget.reserve_targets(0)
            if locked_test_cases and not deferred and (not official or best_candidate is not None):
                try:
                    count = len(locked_test_cases)
                    budget.require_batch(paired_acceptance_calls(count) if best_candidate else count)
                    if spending is not None:
                        offset = run.run_config.get("skill_header_length", 0)
                        spending.begin_acceptance(locked_test_cases, (
                            start_version.content[offset:], best_candidate.artifact_version.content[offset:],
                        ))
                    if business and "input_hashes" in business:
                        locked_questions.update(
                            (row.question, business["case_ids"][str(row.id)])
                            for row in locked_test_cases
                        )
                    locked_result = await self._evaluate_locked_test(
                        db=db,
                        run=run,
                        adapter=adapter,
                        llm_client=llm_client,
                        start_version=start_version,
                        best_candidate=best_candidate,
                        locked_test_cases=locked_test_cases,
                        eval_config=eval_config,
                        metric_definitions=metric_definitions,
                        metric_references=metric_references,
                        budget=budget,
                        regression_threshold=regression_threshold,
                        regression_metric_tolerances=regression_metric_tolerances,
                        regression_absolute_tolerances=regression_absolute_tolerances,
                        regression_metric_names=regression_metric_names,
                        require_usage=require_usage,
                    )
                except ResourceBudgetExhausted as exc:
                    db.rollback()
                    run.stop_reason = f"budget_exhausted:{exc.reason}"
                    # Preserve the upstream winner as evidence. An interrupted
                    # comparison supplies neither a verdict nor a regression.
                    locked_test_incomplete_reason = run.stop_reason
                    best_candidate = None
                    self._log(
                        db,
                        run_id,
                        f"锁定验收因资源预算耗尽（{exc.reason}）未完成，不推荐新候选",
                        "reporting",
                    )
                else:
                    locked_baseline_score = locked_result["baseline_score"]
                    locked_candidate_score = locked_result["candidate_score"]
                    locked_test_passed = locked_result["passed"]
                    if "site_panels" in locked_result and not all(locked_result["site_panels"]):
                        # Keep the gate decision, but do not display a failed execution
                        # as an observed wrong answer in a paired comparison.
                        locked_test_incomplete_reason = "incomplete_acceptance"
                    locked_test_constraint_violations = locked_result[
                        "constraint_violations"
                    ]
                    locked_test_regression_violations = locked_result[
                        "regression_violations"
                    ]
                    if best_candidate is not None and not locked_test_passed:
                        self._log(
                            db,
                            run_id,
                            f"锁定验收未通过：候选 {locked_candidate_score:.3f} / 基线 {locked_baseline_score:.3f}，"
                            "最终建议保留基线",
                            "reporting",
                        )
                        best_candidate = None

            single_gepa = engine == "gepa" and not deferred
            if single_gepa and best_candidate and not optimizer_trace["upstream_validation_risk_passed"]:
                self._log(
                    db, run_id, "GEPA 验证最佳稿未通过原站的验证风险检查，保留原稿。", "reporting",
                )
                best_candidate = None
            if grader and best_candidate and (
                not locked_test_cases or project.adapter_type in {"mock", "mock_skill"}
            ):
                # Demo evidence can illustrate the search, but cannot justify adoption.
                best_candidate = None
            target_tokens = sum(
                (execution.input_tokens or 0) + (execution.output_tokens or 0)
                for execution in db.query(Execution).filter(Execution.run_id == run.id).all()
            )
            # The budget is restored across pause/resume and therefore remains
            # the authoritative cumulative total.  A fresh LLM client only
            # knows about calls made after resume.
            total_tokens = budget.state.tokens_used
            optimizer_tokens = max(0, total_tokens - target_tokens)
            run.tokens_consumed = total_tokens
            run.elapsed_seconds = budget.elapsed_seconds
            # Optional usage can be unavailable even on a successful response.
            # Keep known charges on the non-nullable run counter. Never present
            # an affected subtotal or the overall sum as a measured amount.
            # Deferred GEPA cohorts have separate shared accounting at release.
            target_known = usage_known(getattr(adapter, "llm", None))
            optimizer_known = usage_known(llm_client)
            usage_complete = target_known and optimizer_known
            usage_status = {} if usage_complete else {"usage_complete": False, "known_tokens": total_tokens}
            metered = {}
            if usage_complete and business and "api" in business:
                from apps.api.app.iteration_model import measured_usage

                metered = measured_usage(
                    business["api"], (getattr(adapter, "llm", None), llm_client), total_tokens
                )
            sent = {}
            if spending is not None:
                # Keep attempted calls in the resource budget. A reservation
                # refused locally is not a request to the model service.
                # Match the per-request rounding used by the initial evaluation.
                usage_status["amount"] = spending.snapshot()
                sent = {key: usage_status["amount"][key] for key in ("target_calls", "optimizer_calls")}
                if metered:
                    metered["estimated_micro_cny"] = usage_status["amount"]["spent_micro_cny"]
            token_label = "总 Token" if usage_complete else "用量不完整，已知 Token"
            self._log(db, run_id, f"生成优化报告：{len(all_candidates)} 个候选，{token_label} {total_tokens}", "reporting")

            recommended_score = best_score if best_candidate else baseline_score
            recommendation = "use_candidate" if best_candidate else "keep_baseline"
            if deferred:
                recommendation = "pending_acceptance"
            baseline_metric_summary = self._average_scores(
                baseline_validation_scores,
                eval_config.metrics,
                utility=False,
            )
            round_metric_trends = []
            for round_number in sorted({item.round_number for item in all_candidates}):
                round_candidates = [
                    item for item in all_candidates if item.round_number == round_number
                ]
                round_best_candidate = max(
                    round_candidates,
                    key=lambda item: (
                        item.composite_score
                        if item.composite_score is not None
                        else float("-inf")
                    ),
                    default=None,
                )
                round_metric_trends.append(
                    {
                        "round": round_number,
                        "best_composite_score": (
                            round_best_candidate.composite_score
                            if round_best_candidate is not None
                            else None
                        ),
                        "best_raw_metrics": (
                            (round_best_candidate.scores or {}).get("_raw", {})
                            if round_best_candidate is not None
                            else {}
                        ),
                        "candidate_count": len(round_candidates),
                    }
                )
            candidate_comparison = {
                "search": optimizer_trace,
                "candidates": [
                    {
                        "candidate_id": candidate.id,
                        "round": candidate.round_number,
                        "strategy": candidate.mutation_strategy,
                        "parent_candidate_id": candidate.parent_candidate_id,
                        "rejection_reason": (candidate.scores or {}).get("_rejection_reason"),
                        "diff": "\n".join(difflib.unified_diff(
                            (candidate.artifact_version.parent_version or start_version).content.split("\n"),
                            candidate.artifact_version.content.split("\n"),
                            fromfile="parent", tofile="candidate", lineterm="",
                        )),
                        "composite_score": candidate.composite_score,
                        "raw_metrics": (candidate.scores or {}).get("_raw", {}),
                        "pareto_optimal": candidate.is_pareto_optimal,
                        "passed_constraints": candidate.passed_constraints,
                        "regression_passed": candidate.regression_passed,
                        "constraint_violations": (candidate.scores or {}).get(
                            "_constraint_violations", []
                        ),
                        "regression_violations": (candidate.scores or {}).get(
                            "_regression_violations", []
                        ),
                    }
                    for candidate in all_candidates
                ]
            }
            if site_skillopt:
                candidate_comparison["assessment"] = site_assessment(
                    optimizer_trace, locked_result, len(locked_test_cases),
                    training_cost, frozen_id, recommendation,
                )
            elif single_gepa and business:
                candidate_comparison["search"] = {
                    **optimizer_trace,
                    "attempts": assessed_attempts(
                        optimizer_trace,
                        start_version,
                        all_candidates,
                        locked_result,
                        len(locked_test_cases),
                    ),
                }
            if business:
                candidate_comparison["business_risk"] = {
                    "original_version_id": start_version.id,
                    "candidate_version_id": frozen_version_id,
                    "candidate_id": frozen_id,
                    "rules": business.get("risk_rules", []),
                    "critical_fields": business["critical_fields"],
                    "status": "unmeasured",
                    **(locked_result or {}).get("business_risk", {}),
                }
            report = Report(
                run_id=run.id,
                recommended_candidate_id=best_candidate.id if best_candidate else None,
                summary=json.dumps({
                    "run_mode": "optimize",
                    "grader": run.run_config.get("grader"),
                    "execution_source": project.adapter_type,
                    "baseline_score": baseline_score,
                    "best_score": None if deferred else recommended_score,
                    "improvement": None if deferred else recommended_score - baseline_score,
                    "total_rounds": run.current_round,
                    "total_candidates": len(all_candidates),
                    "recommendation": recommendation,
                    "evaluation_mode": split.mode,
                    "dataset_hash": split.dataset_hash,
                    "split_seed": split.seed,
                    "reproducibility_scope": (
                        "dataset split is deterministic; model output reproducibility "
                        "depends on provider seed support and model configuration"
                    ),
                    "train_case_count": len(split.train_ids),
                    **({"training_review": review.model_dump(),
                        "eligible_train_case_count": len(train_cases)} if review else {}),
                    "validation_case_count": len(validation_cases),
                    "locked_test_case_count": len(locked_test_cases),
                    "optimizer_engine": engine,
                    "optimizer_version": engine_version if official else "LoopRunner",
                    "optimizer_selection": "validation_gate" if skillopt else plan.selection if official else "round_best",
                    **({"reflection_mode": plan.reflection} if engine == "gepa" else {}),
                    "optimizer_seed": (run.run_config.get("optimizer_seed") or 0) if official
                                      else run.run_config.get("optimizer_seed"),
                    "validation_winner_id": frozen_id,
                    "validation_winner_score": best_score,
                    **({"validation_risk_passed": optimizer_trace["upstream_validation_risk_passed"]}
                       if single_gepa else {}),
                    "locked_partition_role": "deferred" if deferred else "one_shot_acceptance_gate",
                    "locked_test_baseline_score": locked_baseline_score,
                    "locked_test_candidate_score": locked_candidate_score,
                    "locked_test_passed": locked_test_passed,
                    "locked_test_incomplete_reason": locked_test_incomplete_reason,
                    "locked_test_constraint_violations": locked_test_constraint_violations,
                    "locked_test_regression_violations": locked_test_regression_violations,
                }, ensure_ascii=False),
                metric_trends={
                    "baseline": baseline_metric_summary,
                    "rounds": round_metric_trends,
                },
                candidate_comparison=candidate_comparison,
                resource_consumption={
                    "target_calls": budget.state.calls.get("target", 0),
                    "optimizer_calls": sum(budget.state.calls.values()) - budget.state.calls.get("target", 0),
                    "retries_included": budget.state.retries,
                    **sent,
                    **usage_status,
                    **metered,
                    "total_tokens": total_tokens if usage_complete else None,
                    "target_model_tokens": target_tokens if target_known else None,
                    "optimizer_and_judge_tokens": optimizer_tokens if optimizer_known else None,
                    "total_candidates": len(all_candidates),
                    "elapsed_seconds": budget.elapsed_seconds,
                    "budget": {**budget.snapshot(), **usage_status},
                },
                stop_reason_detail=run.stop_reason or "completed",
            )
            if business and "source_result" in business:
                from apps.api.app.iteration_review import seal_review

                seal_review(db, run, report)
            db.add(report)

            run.phase = RunPhase.COMPLETED
            settle(run)
            if run.run_config.get("run_mode"):
                task.status = TaskStatus.COMPLETED
            run.completed_at = datetime.now()
            db.commit()

            logger.info("Run %d completed. Baseline: %.3f -> Best: %.3f",
                        run_id, baseline_score, recommended_score)
            self._log(db, run_id, f"优化完成：基线 {baseline_score:.3f} -> 推荐 {recommended_score:.3f}（提升 {recommended_score - baseline_score:+.3f}）", "completed")
            await self.progress_emitter.emit_phase(run_id, "completed",
                "Optimization complete",
                best_score=recommended_score, tokens_consumed=total_tokens,
                candidates_count=len(all_candidates))

            return {
                "run_id": run_id,
                "status": "completed",
                "baseline_score": baseline_score,
                "best_score": recommended_score,
                "improvement": recommended_score - baseline_score,
                "rounds": run.current_round,
                "candidates": len(all_candidates),
                "tokens_consumed": total_tokens,
                "recommended_candidate_id": best_candidate.id if best_candidate else None,
                "evaluation_mode": split.mode,
            }

        except (Exception, asyncio.CancelledError) as e:
            if isinstance(e, asyncio.CancelledError) and (
                not business or run.phase == RunPhase.COMPLETED
            ):
                raise
            if isinstance(e, ResourceBudgetExhausted):
                logger.exception("Run %d exhausted its resource budget", run_id)
                stage = "fixed_incomplete" if run.run_config.get("run_mode") in {"evaluate", "compare"} else "baseline_incomplete"
                if not fixed and run.current_round:
                    stage = "search_incomplete"
                reason = f"budget_exhausted:{e.reason}:{stage}"
            else:
                logger.exception("Run %d failed", run_id)
                reason = (str(e) or type(e).__name__)[:200]
            try:
                db.rollback()
                run = db.query(Run).filter(Run.id == run_id).first()
                if run:
                    run.phase = RunPhase.FAILED
                    settle(run)
                    if run.run_config.get("run_mode") and run.task:
                        run.task.status = (
                            TaskStatus.CANCELLED if isinstance(e, asyncio.CancelledError)
                            else TaskStatus.FAILED
                        )
                    run.stop_reason = reason
                    if budget is not None:
                        run.tokens_consumed = budget.state.tokens_used
                        run.elapsed_seconds = budget.elapsed_seconds
                        failed_budget = budget.snapshot()
                        if spending is not None:
                            failed_budget["amount"] = spending.snapshot()
                        if isinstance(e, LLMUsageError):
                            # The recorded amount is only the known lower bound.
                            failed_budget["usage_complete"] = False
                        run.run_config = {**run.run_config, "failed_budget": failed_budget}
                    db.commit()
            except SQLAlchemyError as db_error:
                logger.error("Could not record failure for run %d (%s)", run_id, type(db_error).__name__)
            raise
        finally:
            if llm_client is not None:
                await self._close_resource(llm_client)
            if adapter is not None:
                await self._close_resource(adapter)
            db.close()

    # ── Private helpers ──

    def _load_eval_config(
        self, run_config: dict, artifact_type: str | None = None
    ) -> EvaluationConfig:
        """Load evaluation config from run snapshot or use defaults."""
        if run_config.get("grader"):
            from packages.evaluation.metrics import MetricConfig
            return EvaluationConfig(metrics=[
                MetricConfig("accuracy", EvalMetricDirection.HIGHER_BETTER, 1.0)
            ])
        metrics_data = run_config.get("metrics")
        if metrics_data:
            from packages.evaluation.metrics import MetricConfig
            return EvaluationConfig(
                metrics=[
                    MetricConfig(
                        name=m["name"],
                        direction=EvalMetricDirection(m["direction"]),
                        weight=m.get("weight", 1.0),
                        is_hard_constraint=m.get("is_hard_constraint", False),
                        threshold=m.get("threshold"),
                        regression_tolerance=m.get("regression_tolerance"),
                    )
                    for m in metrics_data
                ]
            )
        if artifact_type == "skill":
            return EvaluationConfig.default_skill_config()

        direction = run_config.get("optimization_direction", "balanced")
        aw = run_config.get("accuracy_weight")
        lw = run_config.get("latency_weight")
        tw = run_config.get("token_weight")
        if aw is not None and lw is not None and tw is not None:
            from packages.evaluation.metrics import MetricConfig
            return EvaluationConfig(
                metrics=[
                    MetricConfig("accuracy", EvalMetricDirection.HIGHER_BETTER, aw / 100.0, description="准确性"),
                    MetricConfig("latency", EvalMetricDirection.LOWER_BETTER, lw / 100.0, description="时延"),
                    MetricConfig("token_efficiency", EvalMetricDirection.LOWER_BETTER, tw / 100.0, description="Token"),
                ],
                normalize=True,
            )
        return EvaluationConfig.preset(direction)

    @staticmethod
    def _validate_supported_metrics(eval_config: EvaluationConfig) -> None:
        supported = {
            "accuracy",
            "answer_correctness",
            "latency",
            "token_efficiency",
            "tool_selection_accuracy",
            "parameter_accuracy",
        }
        unknown = sorted({metric.name for metric in eval_config.metrics} - supported)
        if unknown:
            raise ValueError("Unsupported evaluation metrics: {}".format(", ".join(unknown)))

    @staticmethod
    def _requires_usage(eval_config: EvaluationConfig, run_config: dict) -> bool:
        return bool(run_config.get("max_tokens")) or any(
            metric.name == "token_efficiency" for metric in eval_config.metrics
        )

    @classmethod
    def _ensure_metric_capabilities(
        cls,
        adapter,
        eval_config: EvaluationConfig,
        run_config: dict,
    ) -> tuple[bool, str]:
        capabilities = adapter.capabilities
        if cls._requires_usage(eval_config, run_config) and not capabilities.get(
            "usage", False
        ):
            return (
                False,
                "Adapter must provide token usage when token_efficiency or max_tokens is configured",
            )
        if any(metric.name == "latency" for metric in eval_config.metrics) and not capabilities.get(
            "latency", False
        ):
            return False, "Adapter must provide latency for the configured latency metric"
        return True, ""

    @staticmethod
    def _regression_metric_names(
        eval_config: EvaluationConfig,
        run_config: dict,
        relative_tolerances: dict,
        absolute_tolerances: dict,
    ) -> set[str]:
        """Select metrics guarded as regressions rather than soft objectives."""

        configured_names = {metric.name for metric in eval_config.metrics}
        explicit_metrics = run_config.get("regression_metrics")
        if explicit_metrics is None:
            quality_metrics = {
                "accuracy",
                "answer_correctness",
                "tool_selection_accuracy",
                "parameter_accuracy",
            }
            guarded = configured_names & quality_metrics
        else:
            guarded = {str(name) for name in explicit_metrics}
        guarded.update(
            metric.name
            for metric in eval_config.metrics
            if metric.is_hard_constraint
        )
        guarded.update(str(name) for name in relative_tolerances)
        guarded.update(str(name) for name in absolute_tolerances)
        unknown = guarded - configured_names
        if unknown:
            raise ValueError(
                "Regression settings reference unknown metrics: {}".format(
                    ", ".join(sorted(unknown))
                )
            )
        return guarded

    def _load_test_cases(self, db: Session, task_id: int) -> list:
        """Load high-confidence test cases for the task."""
        datasets = db.query(Dataset).filter(Dataset.task_id == task_id).all()
        cases = []
        for ds in datasets:
            for tc in ds.test_cases:
                if tc.case_type in (CaseType.SEED, CaseType.DERIVED) and tc.confidence >= 0.7:
                    cases.append(tc)
        return cases

    def _load_or_create_dataset_split(
        self,
        db: Session,
        run: Run,
        test_cases: list[TestCase],
    ) -> FrozenDatasetSplit:
        """Load a frozen split or create and persist one for this run."""

        run_config = dict(run.run_config or {})
        persisted = run_config.get("dataset_split")
        if persisted:
            split = FrozenDatasetSplit.from_dict(persisted)
            validate_frozen_split(split, test_cases)
            return split

        split_seed = int(run_config.get("seed", run_config.get("split_seed", 0)) or 0)
        if run_config.get("run_mode") in {"evaluate", "compare"}:
            split = FrozenDatasetSplit(
                train_ids=(), validation_ids=tuple(c.id for c in test_cases), locked_test_ids=(),
                seed=split_seed, dataset_hash=compute_dataset_hash(test_cases), mode="fixed",
            )
        else:
            split = create_frozen_split(test_cases, seed=split_seed)
        run_config["seed"] = split_seed
        run_config["dataset_split"] = split.to_dict()
        run.run_config = run_config
        db.commit()
        return split

    @staticmethod
    def _unique_cases(test_cases: list[TestCase]) -> list[TestCase]:
        by_id = {case.id: case for case in test_cases}
        return [by_id[case_id] for case_id in sorted(by_id)]

    @staticmethod
    def _scores_for_cases(scored: list[ScoredExecution], test_cases: list[TestCase]):
        ids = {case.id for case in test_cases}
        return [score for score in scored if score.test_case_id in ids]

    @staticmethod
    def _executions_for_cases(executions: list[Execution], test_cases: list[TestCase]):
        ids = {case.id for case in test_cases}
        return [execution for execution in executions if execution.test_case_id in ids]

    @staticmethod
    def _average_scores(
        scored: list[ScoredExecution],
        metrics,
        *,
        utility: bool,
    ) -> dict[str, float]:
        if not scored:
            raise ValueError("Cannot aggregate an empty score set")
        result = {}
        total_weight = sum(item.case_weight for item in scored)
        if total_weight <= 0:
            raise ValueError("Case weights must sum to a positive value")
        for metric in metrics:
            source_name = "utility_scores" if utility else "scores"
            result[metric.name] = sum(
                getattr(item, source_name)[metric.name] * item.case_weight
                for item in scored
            ) / total_weight
        return result

    @staticmethod
    def _raw_scores_by_case(
        scored: list[ScoredExecution],
        metric_names: set[str] | None = None,
    ) -> dict[int, dict[str, float]]:
        return {
            score.test_case_id: {
                name: value
                for name, value in score.scores.items()
                if metric_names is None or name in metric_names
            }
            for score in scored
        }

    @staticmethod
    def _evaluate_constraints(
        scored: list[ScoredExecution],
        eval_config: EvaluationConfig,
        run_config: dict,
        *,
        critical_scored: list[ScoredExecution] | None = None,
    ) -> tuple[bool, list[str]]:
        """Evaluate aggregate metric thresholds and configured critical cases."""

        violations: list[str] = []
        if not scored:
            return False, ["candidate has no scored executions"]

        for metric in eval_config.metrics:
            if not metric.is_hard_constraint or metric.threshold is None:
                continue
            total_weight = sum(item.case_weight for item in scored)
            average = sum(
                item.scores[metric.name] * item.case_weight for item in scored
            ) / total_weight
            if metric.direction == EvalMetricDirection.HIGHER_BETTER:
                passed = average >= metric.threshold
                relation = ">="
            else:
                passed = average <= metric.threshold
                relation = "<="
            if not passed:
                violations.append(
                    f"metric '{metric.name}' average {average:.4f} must be {relation} {metric.threshold:.4f}"
                )

        critical_case_ids = {int(value) for value in run_config.get("critical_case_ids", [])}
        critical_threshold = float(run_config.get("critical_case_min_score", 0.5))
        for item in critical_scored if critical_scored is not None else scored:
            if item.test_case_id not in critical_case_ids:
                continue
            quality_values = [
                item.scores[name]
                for name in (
                    "accuracy",
                    "answer_correctness",
                    "tool_selection_accuracy",
                    "parameter_accuracy",
                )
                if name in item.scores
            ]
            quality = min(quality_values) if quality_values else None
            if quality is None or quality < critical_threshold:
                violations.append(
                    f"critical case {item.test_case_id} quality {quality or 0.0:.4f} below {critical_threshold:.4f}"
                )
        return not violations, violations

    @staticmethod
    def _ensure_metric_definitions(
        db: Session,
        run: Run,
        eval_config: EvaluationConfig,
    ) -> dict[str, MetricDefinition]:
        existing = {
            definition.name: definition
            for definition in db.query(MetricDefinition).filter(
                MetricDefinition.run_id == run.id
            ).all()
        }
        for metric in eval_config.metrics:
            if metric.name in existing:
                continue
            definition = MetricDefinition(
                run_id=run.id,
                name=metric.name,
                direction=MetricDirection(metric.direction.value),
                weight=metric.weight,
                is_hard_constraint=metric.is_hard_constraint,
                threshold=metric.threshold,
                config=run.run_config.get("grader") if metric.name == "accuracy" else None,
            )
            db.add(definition)
            db.flush()
            existing[metric.name] = definition
        db.commit()
        return existing

    def _create_adapter(self, project, llm_config: LLMConfig | None = None, log=None):
        """Create the appropriate adapter for the project."""
        if self.adapter_factory:
            return self.adapter_factory(project, llm_config, log)
        if project.adapter_type == "llm_classifier":
            from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
            _cfg = llm_config or LLMConfig()
            return LLMClassifierAdapter(_cfg, log=log, full_output=(project.adapter_config or {}).get("full_output", False))
        if project.adapter_type == "mock_skill":
            from packages.adapters.mock_skill_adapter import MockSkillAdapter
            return MockSkillAdapter(
                failure_rate=project.adapter_config.get("failure_rate", 0.3),
                field_mapping_error_rate=project.adapter_config.get("field_mapping_error_rate", 0.4),
            )
        if project.adapter_type == "mock":
            from packages.adapters.mock_adapter import MockAdapter
            return MockAdapter(failure_rate=project.adapter_config.get("failure_rate", 0.3))
        else:
            from packages.adapters.http_adapter import HttpAdapter, HttpAdapterConfig
            ac = project.adapter_config
            auth_value = ""
            auth_value_env = ac.get("auth_value_env")
            if auth_value_env:
                auth_value_env = str(auth_value_env)
                if not auth_value_env.startswith("LOOPFORGE_TARGET_"):
                    raise ValueError(
                        "HTTP adapter auth_value_env must start with LOOPFORGE_TARGET_"
                    )
                auth_value = os.environ.get(auth_value_env, "")
            config = HttpAdapterConfig(
                url=ac.get("url", ""),
                method=ac.get("method", "POST"),
                headers=ac.get("headers"),
                auth_header=ac.get("auth_header"),
                auth_value=auth_value,
                request_template=ac.get("request_template"),
                response_answer_path=ac.get("response_answer_path", "answer"),
                response_trace_path=ac.get("response_trace_path"),
                response_usage_path=ac.get("response_usage_path"),
                timeout_seconds=ac.get("timeout_seconds", 60),
            )
            return HttpAdapter(config)

    def _load_llm_config(self, run_config: dict, **transport) -> LLMConfig:
        """反思/改写 + 评判模型配置（保留 gepa_model 键以兼容旧数据）。"""
        if "api" in run_config.get("business_iteration", {}):
            from apps.api.app.iteration_model import workbench_model

            return workbench_model(
                self.db_session_factory, run_config["business_iteration"], **transport
            )
        llm = run_config.get("gepa_model", {})
        return LLMConfig(
            provider=llm.get("provider", "openai"),
            model_name=llm.get("model_name", "gpt-4o"),
            api_base=llm.get("api_base", "https://api.openai.com/v1"),
            api_key=resolve_model_api_key(
                llm,
                default_env="LOOPFORGE_GEPA_MODEL_API_KEY",
            ),
            temperature=llm.get("temperature", 0.7),
            max_tokens=llm.get("max_tokens", 4096),
            seed=llm.get("seed", run_config.get("optimizer_seed")),
            thinking_disabled=llm.get("thinking_disabled", False),
        )

    def _load_test_llm_config(self, run_config: dict, **transport) -> LLMConfig:
        """被测模型（跑 Prompt 的分类器）配置；未单独配置时回退到优化模型。"""
        if "api" in run_config.get("business_iteration", {}):
            from apps.api.app.iteration_model import workbench_model

            return workbench_model(
                self.db_session_factory, run_config["business_iteration"],
                target=True, **transport,
            )
        llm = run_config.get("test_model") or run_config.get("gepa_model", {})
        default_env = (
            "LOOPFORGE_TEST_MODEL_API_KEY"
            if run_config.get("test_model")
            else "LOOPFORGE_GEPA_MODEL_API_KEY"
        )
        return LLMConfig(
            provider=llm.get("provider", "openai"),
            model_name=llm.get("model_name", "gpt-4o"),
            api_base=llm.get("api_base", "https://api.openai.com/v1"),
            api_key=resolve_model_api_key(llm, default_env=default_env),
            temperature=llm.get("temperature", 0.7),
            max_tokens=llm.get("output_limit", llm.get("max_tokens", 4096)),
            seed=llm.get("seed", run_config.get("target_seed")),
            json_output=llm.get("json_output", False),
            thinking_disabled=llm.get("thinking_disabled", False),
        )

    def _load_start_version(self, db: Session, run: Run) -> ArtifactVersion | None:
        """Load the starting artifact version for this run."""
        if run.start_artifact_version_id:
            return db.query(ArtifactVersion).filter(
                ArtifactVersion.id == run.start_artifact_version_id
            ).first()
        # Fallback: load the latest version for the task
        artifacts = db.query(Artifact).filter(
            Artifact.task_id == run.task_id
        ).all()
        if artifacts:
            for a in artifacts:
                versions = sorted(a.versions, key=lambda v: v.id, reverse=True)
                if versions:
                    return versions[0]
        return None

    async def _evaluate_candidate(
        self,
        *,
        db: Session,
        run: Run,
        task: OptimizationTask,
        adapter,
        llm_client,
        candidate: Candidate,
        optimization_cases: list[TestCase],
        validation_cases: list[TestCase],
        eval_config: EvaluationConfig,
        metric_definitions: dict[str, MetricDefinition],
        metric_references: dict[str, float],
        budget: BudgetTracker,
        require_usage: bool,
    ) -> tuple[CandidateScore, dict]:
        """Fully evaluate one candidate or raise before the next over-budget call."""

        executions = await self._execute_against_cases(
            db,
            run,
            adapter,
            candidate.artifact_version,
            optimization_cases,
            label=f"候选C-{candidate.id} 执行",
            budget=budget,
            require_usage=require_usage,
        )
        traces_ok, trace_error = self._validate_skills_trace(db, task, executions)
        if not traces_ok:
            raise ValueError(trace_error)
        scored = await self._score_executions(
            db,
            executions,
            eval_config,
            llm_client,
            optimization_cases,
            candidate_id=candidate.id,
            metric_definitions=metric_definitions,
            budget=budget,
        )
        MetricCalculator.compute_utilities(
            scored, eval_config.metrics, metric_references
        )
        validation_scored = self._scores_for_cases(scored, validation_cases)
        composite = MetricCalculator.compute_composite(
            validation_scored, eval_config.metrics
        )
        score_val = composite.get(candidate.id, 0.0)
        passed_constraints, constraint_violations = self._evaluate_constraints(
            validation_scored,
            eval_config,
            run.run_config,
            critical_scored=scored,
        )
        execution_errors = [
            "test case {} execution failed: {}".format(
                execution.test_case_id,
                execution.error_message or "unknown adapter error",
            )
            for execution in executions
            if execution.is_error
        ]
        if execution_errors:
            passed_constraints = False
            constraint_violations.extend(execution_errors)
        average_utility = self._average_scores(
            validation_scored, eval_config.metrics, utility=True
        )
        average_raw = self._average_scores(
            validation_scored, eval_config.metrics, utility=False
        )
        candidate.composite_score = score_val
        candidate.scores = {
            **average_utility,
            "_raw": average_raw,
            "_constraint_violations": constraint_violations,
        }
        candidate.passed_constraints = passed_constraints
        candidate.status = (
            CandidateStatus.PASSED
            if passed_constraints
            else CandidateStatus.FILTERED
        )
        self._log(
            db,
            run.id,
            f"候选 C-{candidate.id} 评估：综合分 {score_val:.3f}",
            "candidate_evaluation",
        )

        return (
            CandidateScore(
                candidate_id=candidate.id,
                scores=average_utility,
                composite_score=score_val,
                passed_constraints=passed_constraints,
                constraint_violations=constraint_violations,
            ),
            {"executions": executions, "scored": scored},
        )

    async def _evaluate_locked_test(
        self,
        *,
        db: Session,
        run: Run,
        adapter,
        llm_client,
        start_version: ArtifactVersion,
        best_candidate: Candidate | None,
        locked_test_cases: list[TestCase],
        eval_config: EvaluationConfig,
        metric_definitions: dict[str, MetricDefinition],
        metric_references: dict[str, float],
        budget: BudgetTracker,
        regression_threshold: float,
        regression_metric_tolerances: dict[str, float],
        regression_absolute_tolerances: dict[str, float],
        regression_metric_names: set[str],
        require_usage: bool,
        shared_baseline: list[Execution] | None = None,
    ) -> dict:
        """Evaluate the baseline and selected candidate on the held-out partition."""

        if shared_baseline is None:
            baseline_executions = await self._execute_against_cases(
                db, run, adapter, start_version, locked_test_cases,
                label="锁定验收·基线", budget=budget, require_usage=require_usage,
            )
        else:
            # The cohort has already verified identical ordered questions and keys.
            # Replay A for local review without charging its usage to C and D again.
            baseline_executions = [
                Execution(
                    run_id=run.id, artifact_version_id=start_version.id, test_case_id=case.id,
                    answer=source.answer, is_error=source.is_error, error_message=source.error_message,
                )
                for source, case in zip(shared_baseline, locked_test_cases, strict=True)
            ]
            db.add_all(baseline_executions)
            db.flush()
        baseline_scored = await self._score_executions(
            db,
            baseline_executions,
            eval_config,
            llm_client,
            locked_test_cases,
            metric_definitions=metric_definitions,
            budget=budget,
        )
        MetricCalculator.compute_utilities(
            baseline_scored, eval_config.metrics, metric_references
        )
        baseline_score = MetricCalculator.compute_composite(
            baseline_scored, eval_config.metrics
        ).get(0, 0.0)
        result = {
            "baseline_score": baseline_score,
            "baseline_executions": baseline_executions,
            "baseline_outcomes": self._locked_outcomes(baseline_executions, baseline_scored),
            "candidate_score": None,
            "passed": None,
            "constraint_violations": [],
            "regression_violations": [],
        }
        if best_candidate is None:
            return result

        candidate_executions = await self._execute_against_cases(
            db,
            run,
            adapter,
            best_candidate.artifact_version,
            locked_test_cases,
            label="锁定验收·推荐候选",
            budget=budget,
            require_usage=require_usage,
        )
        candidate_scored = await self._score_executions(
            db,
            candidate_executions,
            eval_config,
            llm_client,
            locked_test_cases,
            candidate_id=best_candidate.id,
            metric_definitions=metric_definitions,
            budget=budget,
        )
        MetricCalculator.compute_utilities(
            candidate_scored, eval_config.metrics, metric_references
        )
        candidate_score = MetricCalculator.compute_composite(
            candidate_scored, eval_config.metrics
        ).get(best_candidate.id, 0.0)
        constraints_passed, constraint_violations = self._evaluate_constraints(
            candidate_scored, eval_config, run.run_config
        )
        execution_errors = [
            "locked test case {} execution failed: {}".format(
                execution.test_case_id,
                execution.error_message or "unknown adapter error",
            )
            for execution in candidate_executions
            if execution.is_error
        ]
        if execution_errors:
            constraints_passed = False
            constraint_violations.extend(execution_errors)
        regression_passed, regression_violations = RegressionChecker.check_regression(
            self._raw_scores_by_case(baseline_scored, regression_metric_names),
            self._raw_scores_by_case(candidate_scored, regression_metric_names),
            regression_threshold=regression_threshold,
            metric_directions={
                metric.name: metric.direction
                for metric in eval_config.metrics
                if metric.name in regression_metric_names
            },
            metric_tolerances=regression_metric_tolerances,
            absolute_tolerances=regression_absolute_tolerances,
        )
        composite_passed = candidate_score + 1e-9 >= baseline_score
        if run.run_config.get("grader"):
            if any(e.is_error for e in baseline_executions):
                constraint_violations.append("锁定验收的基线执行不完整")
                constraints_passed = False
            # Apply the same business checks to single-run delivery, after the
            # upstream winner is frozen. Keep deferred cohort scoring unchanged.
            optimizer = run.run_config.get("optimizer") or {}
            if optimizer.get("engine") == "skillopt" or (
                optimizer.get("engine") == "gepa" and not optimizer.get("defer_locked")
            ):
                grader = load_grader(run.run_config["grader"])
                original = field_checks(grader, locked_test_cases, baseline_executions)
                candidate = field_checks(grader, locked_test_cases, candidate_executions)
                if optimizer.get("skillopt_profile") == "official_defaults" or (
                    optimizer.get("engine") == "gepa" and run.run_config.get("business_iteration")
                ):
                    result["site_panels"] = (
                        locked_panel(
                            run.id, grader, locked_test_cases, baseline_executions,
                            baseline_scored, original, 0, start_version,
                            header_length=run.run_config.get("skill_header_length", 0),
                        ),
                        locked_panel(
                            run.id, grader, locked_test_cases, candidate_executions,
                            candidate_scored, candidate, best_candidate.id,
                            best_candidate.artifact_version,
                            header_length=run.run_config.get("skill_header_length", 0),
                        ),
                    )
                    business = run.run_config.get("business_iteration")
                    if business and all(result["site_panels"]) and (
                        result["site_panels"][0][0] != result["site_panels"][1][0]
                    ):
                        result["business_risk"] = paired_risk(business, (
                            (case.expected_answer, old.answer, new.answer,
                             a.accuracy_observation, b.accuracy_observation,
                             original[case.id] - candidate[case.id])
                            for case, old, new, a, b in zip(
                                locked_test_cases, baseline_executions, candidate_executions,
                                baseline_scored, candidate_scored, strict=True,
                            )
                        ))
                losses = sum(bool(checks - candidate[i]) for i, checks in original.items())
                if losses:
                    regression_passed = False
                    regression_violations.append(f"锁定验收有 {losses} 题丢失原本正确的字段或格式")
            if candidate_score <= baseline_score + 1e-9:
                composite_passed = False
                regression_violations.append("锁定验收未取得净提升")
        result.update(
            {
                "candidate_score": candidate_score,
                "candidate_outcomes": self._locked_outcomes(candidate_executions, candidate_scored),
                "passed": constraints_passed
                and regression_passed
                and composite_passed,
                "constraint_violations": constraint_violations,
                "regression_violations": regression_violations,
            }
        )
        return result

    @staticmethod
    def _locked_outcomes(executions, scored):
        return [
            None if row.is_error or row.answer is None else item.scores.get("accuracy", 0) >= 0.5
            for row, item in zip(executions, scored, strict=True)
        ]

    async def _execute_against_cases(
        self,
        db,
        run,
        adapter,
        version,
        test_cases,
        label="执行用例",
        budget: BudgetTracker | None = None,
        require_usage: bool = False,
    ):
        """Execute an artifact version against all test cases."""
        executions = []
        _total = len(test_cases)
        content = version.content
        offset = (run.run_config or {}).get("skill_header_length", 0)
        if offset:
            if content[:offset] != run.start_artifact_version.content[:offset]:
                raise ValueError("Skill 候选与原稿的文件头不一致")
            content = content[offset:]
        if budget:
            budget.require_batch(targets=_total)
        for _idx, tc in enumerate(test_cases):
            if budget:
                budget.record_call("target")
            req = AdapterRequest(
                run_id=str(run.id),
                case_id=str(tc.id),
                artifact_type=run.task.artifact_type.value if run.task else "prompt",
                artifact_content=content,
                input={"question": tc.question},
            )
            try:
                resp = await adapter.execute(req)
            except ADAPTER_REQUEST_ERRORS as exc:
                # Persist the failure category only. Adapter errors can contain request credentials.
                logger.error("Adapter error for case %d: %s", tc.id, type(exc).__name__)
                resp = AdapterResponse(error=f"{type(exc).__name__}: adapter execution failed")

            latency_ms = float(resp.latency_ms)
            if not math.isfinite(latency_ms) or latency_ms < 0:
                raise ValueError(
                    f"Adapter returned invalid latency for test case {tc.id}"
                )
            if resp.usage is not None:
                usage_values = {
                    "input_tokens": resp.usage.input_tokens,
                    "output_tokens": resp.usage.output_tokens,
                }
                invalid_usage = [
                    name
                    for name, value in usage_values.items()
                    if isinstance(value, bool)
                    or not isinstance(value, int)
                    or value < 0
                ]
                if invalid_usage:
                    raise ValueError(
                        "Adapter returned invalid token usage ({}) for test case {}".format(
                            ", ".join(invalid_usage), tc.id
                        )
                    )
            if require_usage and not resp.is_error and (
                resp.usage is None or resp.usage.input_tokens + resp.usage.output_tokens == 0
            ):
                raise ValueError(f"Adapter did not return token usage for test case {tc.id}")

            execution = Execution(
                run_id=run.id,
                artifact_version_id=version.id,
                test_case_id=tc.id,
                answer=resp.answer,
                latency_ms=latency_ms,
                input_tokens=resp.usage.input_tokens if resp.usage else 0,
                output_tokens=resp.usage.output_tokens if resp.usage else 0,
                error_message=resp.error,
                is_error=resp.is_error if hasattr(resp, "is_error") else bool(resp.error),
            )
            db.add(execution)
            db.flush()
            if budget is not None and resp.usage:
                budget.record_tokens(
                    (resp.usage.input_tokens or 0) + (resp.usage.output_tokens or 0)
                )

            if resp.trace:
                trace = Trace(
                    execution_id=execution.id,
                    intent=resp.trace.intent,
                    tool_calls=resp.trace.tool_calls,
                    field_mappings=resp.trace.field_mappings,
                    steps=resp.trace.steps,
                )
                db.add(trace)

            executions.append(execution)
            _q = (tc.question or "").replace("\n", " ")[:40]
            _res = ""
            if resp is not None:
                _int = getattr(getattr(resp, "trace", None), "intent", None)
                if _int:
                    _res = str(_int)[:40]
                elif getattr(resp, "error", ""):
                    _res = "错误:" + str(resp.error)[:40]
                else:
                    _res = (str(getattr(resp, "answer", "") or "")[:40]).replace("\n", " ")
            if run.phase == RunPhase.REPORTING:
                self._log(db, run.id, f"{label} {_idx + 1}/{_total}", "progress")
            else:
                self._log(db, run.id, f"{label} {_idx + 1}/{_total}：{_q} → {_res}", "progress")
            if budget is not None:
                # The provider charges for input too. Keep the committed receipt
                # and its target usage, but never score an over-budget response.
                budget.require_token_fit()

        db.commit()
        return executions

    async def _score_executions(
        self,
        db,
        executions,
        eval_config,
        llm_client,
        test_cases,
        candidate_id=0,
        metric_definitions: dict[str, MetricDefinition] | None = None,
        budget: BudgetTracker | None = None,
    ):
        """Score a set of executions using the evaluation config."""
        scored = []
        tc_map = {tc.id: tc for tc in test_cases}
        locked = False
        if executions:
            current_run = db.get(Run, executions[0].run_id)
            locked = current_run is not None and current_run.phase == RunPhase.REPORTING
        accuracy = (metric_definitions or {}).get("accuracy")
        grader = load_grader(accuracy.config) if accuracy and accuracy.config and "kind" in accuracy.config else None

        for _idx, exec_obj in enumerate(executions):
            tc = tc_map.get(exec_obj.test_case_id)
            if not tc:
                continue

            se = ScoredExecution(
                execution_id=exec_obj.id,
                candidate_id=candidate_id,
                test_case_id=exec_obj.test_case_id,
                case_weight=float(tc.weight),
            )

            key = TrialKey(
                str(exec_obj.run_id), _case_partition(current_run, tc.id),
                str(tc.id), 1, str(candidate_id),
            )
            contract = fingerprint([exec_obj.run_id, exec_obj.id, tc.id, candidate_id])
            se.partition = key.partition
            for metric in eval_config.metrics:
                reason = None
                if (
                    metric.name == "accuracy" or metric.name == "answer_correctness"
                ) and exec_obj.is_error:
                    # Preserve historical cost/utility semantics, never teach from an outage.
                    reason = "request_failed"
                    se.accuracy_observation = EvaluationResult(
                        key, contract, None, status="failed", reason=reason
                    )
                    se.scores[metric.name] = 0.0
                elif metric.name == "accuracy" and grader and grader.kind != "judge":
                    answer = exec_obj.answer
                    if grader.kind == "tool" and exec_obj.trace is not None:
                        calls = exec_obj.trace.tool_calls or []
                        answer = json.dumps([
                            {"tool": call.get("tool"), "params": call.get("params")}
                            for call in calls
                        ], ensure_ascii=False)
                    if grader.kind == "tool":
                        se.scores[metric.name], reason = grader.grade(answer, tc.expected_answer)
                    else:
                        observation = score_observation(key, contract, grader, answer, tc.expected_answer)
                        if observation.status != "scored":
                            observation.passed = None
                        se.accuracy_observation = observation
                        se.scores[metric.name] = float(bool(observation.passed))
                        reason = observation.reason
                    se.accuracy_reason = reason
                elif metric.name == "accuracy" or metric.name == "answer_correctness":
                    if budget:
                        budget.record_call("judge")
                    judge_resp = await llm_client.judge(
                        tc.question, exec_obj.answer or "", tc.expected_answer or ""
                    )
                    if budget is not None:
                        budget.record_tokens(judge_resp.usage.total_tokens)
                        budget.require_token_fit()
                    judge_data = judge_resp.parsed or {}
                    if grader and (type(judge_data.get("score")) not in (int, float)
                                   or not 0 <= judge_data["score"] <= 1):
                        raise ValueError("模型评分缺少有效的 0 到 1 分数，评测已停止")
                    score = float(judge_data.get("score", 0.0) or 0.0)
                    if not math.isfinite(score):
                        raise ValueError(
                            f"Judge returned a non-finite score for test case {tc.id}"
                        )
                    se.scores[metric.name] = max(0.0, min(1.0, score))
                elif metric.name == "latency":
                    se.scores[metric.name] = (
                        self.ERROR_COST_PENALTY
                        if exec_obj.is_error
                        else MetricCalculator.compute_latency(exec_obj.latency_ms or 0)
                    )
                elif metric.name == "token_efficiency":
                    se.scores[metric.name] = (
                        self.ERROR_COST_PENALTY
                        if exec_obj.is_error
                        else MetricCalculator.compute_token_efficiency(
                            exec_obj.input_tokens or 0, exec_obj.output_tokens or 0
                        )
                    )
                elif metric.name == "tool_selection_accuracy":
                    se.scores[metric.name] = self._compute_tool_accuracy(exec_obj, tc)
                elif metric.name == "parameter_accuracy":
                    se.scores[metric.name] = self._compute_param_accuracy(exec_obj, tc)
                else:
                    raise ValueError(f"Unsupported evaluation metric: {metric.name}")

                if metric_definitions is not None:
                    definition = metric_definitions.get(metric.name)
                    if definition is None:
                        raise ValueError(
                            f"Metric definition missing for '{metric.name}'"
                        )
                    db.add(
                        MetricResult(
                            execution_id=exec_obj.id,
                            metric_definition_id=definition.id,
                            score=se.scores[metric.name],
                            detail={
                                "candidate_id": candidate_id,
                                "test_case_id": tc.id,
                                "case_weight": float(tc.weight),
                                **({"reason": reason} if reason else {}),
                            },
                        )
                    )

            scored.append(se)
            _score = se.scores.get("accuracy", se.scores.get("answer_correctness", 0.0))
            self._log(db, exec_obj.run_id, "评分 {}/{}：{} → {:.2f}".format(
                _idx + 1, len(executions), "锁定验收题" if locked else (tc.question or "")[:40], 0.0 if _score is None else _score), "progress")

        db.commit()
        return scored

    def _identify_failures(self, scored_executions, test_cases, executions=None, quality_threshold=0.5):
        """Identify failure cases from scored executions."""
        tc_map = {tc.id: tc for tc in test_cases}
        execution_map = {
            execution.test_case_id: execution for execution in (executions or [])
        }
        failures = []
        for se in scored_executions:
            if se.test_case_id not in tc_map or getattr(se, "partition", None) != "development":
                continue
            source = execution_map.get(se.test_case_id)
            if se.accuracy_reason == "no_answer" or (source is not None and source.is_error):
                continue
            observation = getattr(se, "accuracy_observation", None)
            if observation is not None and observation.status != "scored":
                continue
            quality_scores = {
                name: score
                for name, score in se.scores.items()
                if name
                in {
                    "accuracy",
                    "answer_correctness",
                    "tool_selection_accuracy",
                    "parameter_accuracy",
                }
            }
            failed_metrics = {
                name: score for name, score in quality_scores.items() if score < quality_threshold
            }
            if failed_metrics:
                tc = tc_map.get(se.test_case_id)
                execution = execution_map.get(se.test_case_id)
                trace = execution.trace if execution is not None else None
                failures.append({
                    "test_case_id": se.test_case_id,
                    "question": tc.question if tc else "",
                    "expected": tc.expected_answer if tc else "",
                    "actual": (execution.answer or "") if execution else "",
                    "error": (
                        execution.error_message
                        if execution and execution.error_message
                        else "low_accuracy"
                    ),
                    "scores": dict(se.scores),
                    "failed_metrics": failed_metrics,
                    "trace": {
                        "intent": trace.intent,
                        "tool_calls": trace.tool_calls or [],
                        "field_mappings": trace.field_mappings or [],
                        "steps": trace.steps or [],
                    } if trace else None,
                    "tool_calls": trace.tool_calls or [] if trace else [],
                    "field_mappings": trace.field_mappings or [] if trace else [],
                    "steps": trace.steps or [] if trace else [],
                })
        return failures

    def _compute_tool_accuracy(self, execution, test_case):
        """Compute tool selection accuracy for Skills optimization.
        
        Checks if the correct tool was selected based on expected intent.
        """
        trace = execution.trace
        if trace is None:
            return 0.0
        if not trace.tool_calls:
            return 0.0
        # Check if the tool matches expected intent
        expected_tool_map = {
            "query_trade_data": "query_bond_trades",
            "query_price_data": "query_bond_price",
            "query_bond_info": "query_bond_info",
        }
        expected_tool = expected_tool_map.get(test_case.inferred_intent or "")
        if expected_tool is None:
            return 0.0
        actual_tool = trace.tool_calls[0].get("tool", "")
        return 1.0 if actual_tool == expected_tool else 0.0

    def _compute_param_accuracy(self, execution, test_case):
        """Compute parameter accuracy for Skills optimization.
        
        Checks if tool parameters match expected field mappings.
        """
        trace = execution.trace
        if trace is None:
            return 0.0
        if not trace.tool_calls:
            return 0.0
        params = trace.tool_calls[0].get("params", {})
        expected_fields = test_case.inferred_target_fields or {}
        if not expected_fields:
            return 0.5  # No expected fields to compare
        matches = 0
        for key, expected_val in expected_fields.items():
            if params.get(key) == expected_val:
                matches += 1
        return matches / max(len(expected_fields), 1)

    def _pick_mutation_strategies(self, run_config: dict) -> list:
        """Pick mutation strategies based on configured ratio."""
        local_ratio = run_config.get("candidate_local_repair_ratio", 0.7)
        max_candidates = run_config.get("max_candidates_per_round", 8)
        local_count = max(1, int(max_candidates * local_ratio))
        global_count = max_candidates - local_count
        strategies = ["local_repair"] * local_count + ["global_rewrite"] * global_count
        return strategies

    def _log(self, db: Session, run_id: int, message: str, phase: str = ""):
        """Write a log entry for the run (shown in the web UI console)."""
        from apps.api.app.models import RunLog
        db.add(RunLog(run_id=run_id, phase=phase, message=message))
        db.commit()

    @staticmethod
    def _build_checkpoint_state(
        *,
        completed_round: int,
        current_candidate: Candidate | None,
        current_version: ArtifactVersion,
        current_score: float,
        best_candidate: Candidate | None,
        best_score: float,
        rounds_without_improvement: int,
        budget: BudgetTracker,
    ) -> dict:
        """Build the complete durable state required to resume safely."""

        return {
            "resume_schema_version": 1,
            "completed_round": completed_round,
            "current_candidate_id": (
                current_candidate.id if current_candidate is not None else None
            ),
            "current_version_id": current_version.id,
            "current_score": current_score,
            "best_candidate_id": best_candidate.id if best_candidate is not None else None,
            "best_score": best_score,
            "rounds_without_improvement": rounds_without_improvement,
            "budget": budget.snapshot(),
        }

    @staticmethod
    def _load_persisted_scores(
        *,
        db: Session,
        run: Run,
        artifact_version: ArtifactVersion,
        test_cases: list[TestCase],
        candidate_id: int,
        eval_config: EvaluationConfig,
        metric_definitions: dict[str, MetricDefinition],
        metric_references: dict[str, float],
    ) -> tuple[list[Execution], list[ScoredExecution]]:
        """Rehydrate executions and metric scores without external calls."""

        case_by_id = {case.id: case for case in test_cases}
        executions = (
            db.query(Execution)
            .filter(
                Execution.run_id == run.id,
                Execution.artifact_version_id == artifact_version.id,
                Execution.test_case_id.in_(case_by_id),
            )
            .order_by(Execution.id)
            .all()
        )
        # A version can also be evaluated on the locked partition.  The case
        # filter above excludes it; this guard rejects incomplete checkpoints.
        execution_by_case: dict[int, Execution] = {}
        for execution in executions:
            execution_by_case.setdefault(execution.test_case_id, execution)
        if set(execution_by_case) != set(case_by_id):
            missing = sorted(set(case_by_id) - set(execution_by_case))
            raise ValueError(
                f"Checkpoint is missing persisted executions for cases: {missing}"
            )
        executions = [execution_by_case[case.id] for case in test_cases]

        definition_names = {
            definition.id: name for name, definition in metric_definitions.items()
        }
        results = (
            db.query(MetricResult)
            .filter(MetricResult.execution_id.in_([item.id for item in executions]))
            .order_by(MetricResult.id)
            .all()
        )
        scores_by_execution: dict[int, dict[str, float]] = {
            execution.id: {} for execution in executions
        }
        for result in results:
            detail = result.detail or {}
            if int(detail.get("candidate_id", candidate_id)) != candidate_id:
                continue
            metric_name = definition_names.get(result.metric_definition_id)
            if metric_name is not None:
                scores_by_execution[result.execution_id][metric_name] = float(result.score)

        required_names = {metric.name for metric in eval_config.metrics}
        scored: list[ScoredExecution] = []
        for execution in executions:
            raw_scores = scores_by_execution[execution.id]
            missing_metrics = sorted(required_names - set(raw_scores))
            if missing_metrics:
                raise ValueError(
                    "Checkpoint execution {} is missing metrics: {}".format(
                        execution.id, ", ".join(missing_metrics)
                    )
                )
            scored.append(
                ScoredExecution(
                    execution_id=execution.id,
                    candidate_id=candidate_id,
                    test_case_id=execution.test_case_id,
                    case_weight=float(case_by_id[execution.test_case_id].weight),
                    scores=raw_scores,
                    partition=_case_partition(run, execution.test_case_id),
                    accuracy_reason="no_answer" if execution.answer is None else None,
                )
            )
        MetricCalculator.compute_utilities(
            scored, eval_config.metrics, metric_references
        )
        return executions, scored

    def _check_pause(
        self,
        controller: RunController | None,
        round_num: int,
        phase: str,
        state: dict,
    ):
        """Check if pause was requested and handle it."""
        if controller is None:
            return False
        if controller.should_pause():
            logger.info("Pause detected at round %d phase %s", round_num, phase)
            controller.save_checkpoint(round_num, phase, state)
            return True
        return False

    @staticmethod
    async def _close_resource(resource) -> None:
        close = getattr(resource, "close", None)
        if close is None:
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Failed to close optimization resource")

    def _validate_skills_trace(self, db, task, executions) -> tuple[bool, str]:
        """Validate that Skills optimization has required traces (D37)."""
        if task.artifact_type.value != "skill" or (getattr(task, "config_snapshot", None) or {}).get("skill_mode") == "instructions":
            return True, ""
        from apps.api.app.models import Trace as TraceModel
        for exec_obj in executions:
            if exec_obj.is_error:
                continue
            trace = db.query(TraceModel).filter(TraceModel.execution_id == exec_obj.id).first()
            if trace is None:
                return False, f"Execution {exec_obj.id} has no trace"
            if not trace.tool_calls:
                return False, f"Execution {exec_obj.id} trace has no tool_calls"
        return True, ""

    def _ensure_skills_capability(self, adapter, task) -> tuple[bool, str]:
        """Ensure the adapter supports Skills requirements (D37)."""
        if task.artifact_type.value != "skill" or (getattr(task, "config_snapshot", None) or {}).get("skill_mode") == "instructions":
            return True, ""
        caps = adapter.capabilities
        if not caps.get("tool_calls", False):
            return False, "Adapter does not support tool_calls, required for Skills optimization"
        if not caps.get("traces", False):
            return False, "Adapter does not support traces, required for Skills optimization"
        return True, ""

    def _save_checkpoint(
        self,
        db: Session,
        run: Run,
        round_num: int,
        state: dict,
    ):
        """Save a checkpoint for pause/resume support."""
        import uuid
        checkpoint = Checkpoint(
            run_id=run.id,
            round_number=round_num,
            phase=run.phase,
            idempotency_key=str(uuid.uuid4()),
            state=state,
        )
        db.add(checkpoint)
        db.commit()
