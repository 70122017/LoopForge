"""Offline end-to-end coverage for the real LoopRunner implementation."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import ClassVar

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes.run_review import compare_run
from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Candidate,
    CandidateStatus,
    CaseType,
    Dataset,
    Execution,
    MetricDefinition,
    MetricResult,
    OptimizationTask,
    Project,
    Reflection,
    Report,
    Run,
    RunPhase,
    TaskStatus,
)
from apps.api.app.models import TestCase as EvaluationCase
from packages.adapters.protocol import AdapterResponse, BaseAdapter, TraceData, UsageData
from packages.evaluation.splits import FrozenDatasetSplit, compute_dataset_hash
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.loop_core.runner import LoopRunner


class CapturingEmitter:
    def __init__(self):
        self.events = []

    async def emit_phase(self, run_id, phase, message, **kwargs):
        self.events.append((run_id, phase, message, kwargs))


class ImmediatePauseController:
    def __init__(self):
        self.checkpoints = []

    def should_pause(self):
        return True

    def save_checkpoint(self, round_num, phase, state):
        self.checkpoints.append((round_num, phase, copy.deepcopy(state)))
        return len(self.checkpoints)


class PauseOnSecondBoundaryController:
    """Pause after one complete round and retain an in-memory checkpoint."""

    def __init__(self):
        self.checkpoints = []
        self.boundary_checks = 0
        self.pause_enabled = True

    def should_pause(self):
        self.boundary_checks += 1
        return self.pause_enabled and self.boundary_checks >= 2

    def save_checkpoint(self, round_num, phase, state):
        self.checkpoints.append((round_num, phase, copy.deepcopy(state)))
        return len(self.checkpoints)

    def load_latest_checkpoint(self):
        round_num, phase, state = self.checkpoints[-1]
        return {
            "checkpoint_id": len(self.checkpoints),
            "round_number": round_num,
            "phase": phase,
            "state": copy.deepcopy(state),
        }


class DeterministicAdapter(BaseAdapter):
    """A content-sensitive target application with no randomness or network."""

    REQUIRED_LEVEL: ClassVar[dict[str, int]] = {
        "TRAIN-0": 0,
        "TRAIN-1": 0,
        "TRAIN-2": 0,
        "TRAIN-3": 0,
        "TRAIN-4": 0,
        "TRAIN-5": 2,
        "VALIDATION-0": 0,
        "VALIDATION-1": 1,
        "VALIDATION-2": 2,
        "LOCKED_SECRET_0": 0,
        "LOCKED_SECRET_1": 1,
        "LOCKED_SECRET_2": 2,
    }

    def __init__(self, *, regress_locked=False, candidate_extra_tokens=0):
        self.calls = []
        self.closed = False
        self.regress_locked = regress_locked
        self.candidate_extra_tokens = candidate_extra_tokens

    async def execute(self, request):
        content = request.artifact_content
        question = request.input["question"]
        self.calls.append((request.case_id, question, content))
        if "BAD" in content:
            level = -1
        elif "LEVEL=2" in content:
            level = 2
        elif "LEVEL=1" in content:
            level = 1
        else:
            level = 0
        answer = "ok" if level >= self.REQUIRED_LEVEL[question] else "wrong"
        if self.regress_locked and level == 2 and question == "LOCKED_SECRET_0":
            answer = "wrong"
        return AdapterResponse(
            answer=answer,
            trace=TraceData(intent="classify", steps=[{"level": level}]),
            usage=UsageData(
                input_tokens=3,
                output_tokens=1 + (self.candidate_extra_tokens if level > 0 else 0),
            ),
            latency_ms=10.0,
        )

    async def health_check(self):
        return True

    @property
    def capabilities(self):
        return {"traces": True, "usage": True, "latency": True, "tool_calls": False}

    async def close(self):
        self.closed = True


class RecordingFakeLLM:
    """Deterministic optimizer/judge that records all optimization context."""

    def __init__(self, *, fail_on_judge=False, nan_on_judge=False):
        self.reflect_calls = []
        self.mutate_calls = []
        self.closed = False
        self.fail_on_judge = fail_on_judge
        self.nan_on_judge = nan_on_judge
        self._total_usage = LLMUsage(model="offline-fake")

    @property
    def total_usage(self):
        return self._total_usage

    def _response(self, payload, *, input_tokens=2, output_tokens=1):
        usage = LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model="offline-fake",
        )
        self._total_usage.input_tokens += input_tokens
        self._total_usage.output_tokens += output_tokens
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            usage=usage,
            parsed=payload,
        )

    async def reflect(self, current_prompt, optimization_goal, failure_cases, metrics):
        self.reflect_calls.append(
            {
                "current_prompt": current_prompt,
                "optimization_goal": optimization_goal,
                "failure_cases": copy.deepcopy(failure_cases),
                "metrics": copy.deepcopy(metrics),
            }
        )
        return self._response(
            {
                "failure_clusters": [{"name": "insufficient_level"}],
                "root_causes": [{"cause": "missing deterministic rule"}],
                "improvement_directions": [{"action": "increase level"}],
            }
        )

    async def mutate(
        self,
        current_prompt,
        optimization_goal,
        reflection,
        mutation_strategy,
        object_type="prompt",
    ):
        self.mutate_calls.append(
            {
                "current_prompt": current_prompt,
                "strategy": mutation_strategy,
                "reflection": copy.deepcopy(reflection),
            }
        )
        if mutation_strategy == "global_rewrite":
            content = "PROMPT BAD deterministic candidate"
        elif "LEVEL=0" in current_prompt:
            content = current_prompt.replace("LEVEL=0", "LEVEL=1")
        elif "LEVEL=1" in current_prompt:
            content = current_prompt.replace("LEVEL=1", "LEVEL=2")
        else:
            content = current_prompt
        return self._response(
            {"content": content, "change_summary": mutation_strategy}
        )

    async def judge(self, question, answer, expected_answer, criteria=None):
        if self.fail_on_judge:
            raise RuntimeError("offline judge failure")
        score = float("nan") if self.nan_on_judge else (
            1.0 if answer == expected_answer else 0.0
        )
        return self._response(
            {
                "score": score,
                "is_correct": bool(score),
                "reasoning": "deterministic exact match",
                "errors": [] if score else ["mismatch"],
            },
            input_tokens=1,
            output_tokens=1,
        )

    async def close(self):
        self.closed = True


def _run_fixture(
    *,
    regress_locked=False,
    grader=None,
    max_tokens=None,
    hard_accuracy_threshold=None,
    include_token_metric=False,
    llm_options=None,
    expect_failure=False,
    persist_split=True,
    pause_immediately=False,
    require_train_critical_case=False,
    controller=None,
):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()

    project = Project(name="offline", adapter_type="injected", adapter_config={})
    db.add(project)
    db.flush()
    task = OptimizationTask(
        project_id=project.id,
        name="real-runner-offline",
        artifact_type=ArtifactType.PROMPT,
        optimization_goal="increase deterministic level",
        status=TaskStatus.READY,
    )
    db.add(task)
    db.flush()
    artifact = Artifact(
        task_id=task.id,
        artifact_type=ArtifactType.PROMPT,
        content_hash="offline-v1",
    )
    db.add(artifact)
    db.flush()
    start_version = ArtifactVersion(
        artifact_id=artifact.id,
        version_label="v1.0",
        content="PROMPT LEVEL=0 deterministic baseline",
    )
    db.add(start_version)
    db.flush()
    dataset = Dataset(task_id=task.id, name="offline split")
    db.add(dataset)
    db.flush()

    groups = {
        # Baseline train accuracy is deliberately much higher than validation
        # accuracy.  This catches accidental train+validation vs validation
        # score comparisons during parent selection.
        "train": [f"TRAIN-{index}" for index in range(6)],
        "validation": ["VALIDATION-0", "VALIDATION-1", "VALIDATION-2"],
        "locked": ["LOCKED_SECRET_0", "LOCKED_SECRET_1", "LOCKED_SECRET_2"],
    }
    cases = {}
    for group, questions in groups.items():
        cases[group] = []
        for question in questions:
            case = EvaluationCase(
                dataset_id=dataset.id,
                case_type=CaseType.SEED,
                question=question,
                expected_answer="ok",
                confidence=1.0,
            )
            db.add(case)
            db.flush()
            cases[group].append(case)

    all_cases = cases["train"] + cases["validation"] + cases["locked"]
    split = FrozenDatasetSplit(
        train_ids=tuple(case.id for case in cases["train"]),
        validation_ids=tuple(case.id for case in cases["validation"]),
        locked_test_ids=tuple(case.id for case in cases["locked"]),
        seed=17,
        dataset_hash=compute_dataset_hash(all_cases),
    )
    accuracy_metric = {
        "name": "accuracy",
        "direction": "higher_better",
        "weight": 0.8 if include_token_metric else 1.0,
    }
    if hard_accuracy_threshold is not None:
        accuracy_metric.update(
            {
                "is_hard_constraint": True,
                "threshold": hard_accuracy_threshold,
            }
        )
    configured_metrics = [accuracy_metric]
    if include_token_metric:
        configured_metrics.append(
            {
                "name": "token_efficiency",
                "direction": "lower_better",
                "weight": 0.2,
            }
        )
    run_config = {
        "seed": 17,
        "max_candidates_per_round": 2,
        "candidate_local_repair_ratio": 0.5,
        "minimum_improvement": 0.0,
        "metrics": configured_metrics,
    }
    if grader:
        run_config["grader"] = grader
    if persist_split:
        run_config["dataset_split"] = split.to_dict()
    if max_tokens is not None:
        run_config["max_tokens"] = max_tokens
    if require_train_critical_case:
        run_config["critical_case_ids"] = [cases["train"][-1].id]
        run_config["critical_case_min_score"] = 0.5
    run = Run(
        task_id=task.id,
        run_label="offline-real-runner",
        start_artifact_version_id=start_version.id,
        max_rounds=2,
        run_config=run_config,
    )
    db.add(run)
    db.commit()
    run_id = run.id
    db.close()

    resources = {}

    def adapter_factory(project, config, log):
        adapter = DeterministicAdapter(
            regress_locked=regress_locked,
            candidate_extra_tokens=4 if include_token_metric else 0,
        )
        resources["adapter"] = adapter
        return adapter

    def llm_factory(config, log):
        client = RecordingFakeLLM(**(llm_options or {}))
        resources["llm"] = client
        return client

    emitter = CapturingEmitter()
    runner = LoopRunner(
        SessionLocal,
        adapter_factory=adapter_factory,
        llm_client_factory=llm_factory,
        progress_emitter=emitter,
    )
    if controller is None and pause_immediately:
        controller = ImmediatePauseController()
    resources["controller"] = controller
    resources["runner"] = runner
    resources["session_factory"] = SessionLocal
    execution_error = None
    try:
        result = asyncio.run(runner.execute(run_id, controller=controller))
    except Exception as exc:
        if not expect_failure:
            raise
        result = None
        execution_error = exc

    verify_db = SessionLocal()
    candidates = verify_db.query(Candidate).order_by(Candidate.round_number, Candidate.id).all()
    reflections = verify_db.query(Reflection).order_by(Reflection.round_number).all()
    report = verify_db.query(Report).filter(Report.run_id == run_id).one_or_none()
    executions = verify_db.query(Execution).filter(Execution.run_id == run_id).all()
    metric_definitions = verify_db.query(MetricDefinition).filter(
        MetricDefinition.run_id == run_id
    ).all()
    metric_results = verify_db.query(MetricResult).all()
    persisted_run = verify_db.query(Run).filter(Run.id == run_id).one()

    signature = None
    if result is not None and report is not None:
        signature = {
            "result": {
                key: result[key]
                for key in (
                    "baseline_score",
                    "best_score",
                    "improvement",
                    "rounds",
                    "candidates",
                )
            },
            "candidates": [
                (
                    candidate.round_number,
                    candidate.mutation_strategy,
                    candidate.artifact_version.content,
                    candidate.status.value,
                    candidate.regression_passed,
                    round(candidate.composite_score or 0.0, 8),
                    candidate.parent_candidate.artifact_version.content
                    if candidate.parent_candidate
                    else None,
                )
                for candidate in candidates
            ],
            "recommended_content": (
                report.recommended_candidate.artifact_version.content
                if report.recommended_candidate
                else None
            ),
        }

    collected = {
        "engine": engine,
        "db": verify_db,
        "resources": resources,
        "emitter": emitter,
        "result": result,
        "execution_error": execution_error,
        "candidates": candidates,
        "reflections": reflections,
        "report": report,
        "executions": executions,
        "metric_definitions": metric_definitions,
        "metric_results": metric_results,
        "run": persisted_run,
        "signature": signature,
    }
    return collected


def _close_fixture(fixture):
    fixture["db"].close()
    fixture["engine"].dispose()


def test_real_runner_evolves_parent_and_keeps_locked_test_out_of_optimization():
    fixture = _run_fixture()
    try:
        result = fixture["result"]
        candidates = fixture["candidates"]
        reflections = fixture["reflections"]
        report = fixture["report"]
        fake_llm = fixture["resources"]["llm"]
        adapter = fixture["resources"]["adapter"]

        assert result["status"] == "completed"
        assert result["best_score"] > result["baseline_score"]
        assert len(candidates) == 4

        round1_good = next(
            candidate
            for candidate in candidates
            if candidate.round_number == 1 and "LEVEL=1" in candidate.artifact_version.content
        )
        round2_good = next(
            candidate
            for candidate in candidates
            if candidate.round_number == 2 and "LEVEL=2" in candidate.artifact_version.content
        )
        assert round1_good.parent_candidate_id is None
        assert round2_good.parent_candidate_id == round1_good.id
        assert round2_good.artifact_version.parent_version_id == round1_good.artifact_version_id
        assert reflections[1].parent_candidate_id == round1_good.id
        assert any("LEVEL=1" in call["current_prompt"] for call in fake_llm.mutate_calls[2:])

        bad_candidates = [
            candidate for candidate in candidates if "BAD" in candidate.artifact_version.content
        ]
        assert len(bad_candidates) == 2
        assert all(candidate.regression_passed is False for candidate in bad_candidates)
        assert all(candidate.status == CandidateStatus.ELIMINATED for candidate in bad_candidates)

        assert report.recommended_candidate_id == round2_good.id
        review = compare_run(fixture["db"], report.run_id, round2_good.id)
        assert review["splits"]["holdout"]["paired"] == 3
        assert review["splits"]["holdout"]["fixed"] == 2
        assert "LOCKED_SECRET" not in json.dumps(review)
        earlier = compare_run(fixture["db"], report.run_id, round1_good.id)
        assert earlier["splits"]["holdout"]["missing"] == 3
        assert round2_good.regression_passed is True
        assert round2_good.passed_constraints is True
        summary = json.loads(report.summary)
        assert summary["evaluation_mode"] == "separated"
        assert summary["locked_test_passed"] is True

        serialized_optimizer_context = json.dumps(
            fake_llm.reflect_calls + fake_llm.mutate_calls,
            ensure_ascii=False,
        )
        assert "LOCKED_SECRET" not in serialized_optimizer_context
        assert "VALIDATION-" not in serialized_optimizer_context
        assert all(call["failure_cases"] for call in fake_llm.reflect_calls)
        for call in fake_llm.reflect_calls:
            for failure in call["failure_cases"]:
                assert failure["actual"] == "wrong"
                assert "scores" in failure
                assert "test_case_id" in failure

        locked_calls = [call for call in adapter.calls if "LOCKED_SECRET" in call[1]]
        assert len(locked_calls) == 6  # baseline and final winner, once each
        assert all("LOCKED_SECRET" not in call[1] for call in adapter.calls[:-6])
        assert all("LOCKED_SECRET" in call[1] for call in adapter.calls[-6:])
        assert len(fixture["metric_definitions"]) == 1
        assert len(fixture["metric_results"]) == len(fixture["executions"])
        assert fake_llm.closed is True
        assert adapter.closed is True
    finally:
        _close_fixture(fixture)


def test_real_runner_is_reproducible_with_the_same_seed():
    first = _run_fixture(persist_split=False)
    second = _run_fixture(persist_split=False)
    try:
        assert first["signature"] == second["signature"]
        assert (
            first["run"].run_config["dataset_split"]
            == second["run"].run_config["dataset_split"]
        )
    finally:
        _close_fixture(first)
        _close_fixture(second)


def test_locked_test_rejects_a_higher_average_that_regresses_a_baseline_case():
    fixture = _run_fixture(regress_locked=True)
    try:
        report = fixture["report"]
        summary = json.loads(report.summary)

        # LEVEL=2 gets 2/3 locked cases right, versus baseline's 1/3, but it
        # breaks LOCKED_SECRET_0 which the baseline handled.  A composite-only
        # gate would recommend it; per-case regression must reject it.
        assert summary["locked_test_candidate_score"] > summary["locked_test_baseline_score"]
        assert summary["locked_test_passed"] is False
        assert summary["locked_test_regression_violations"]
        rejected = next(c for c in fixture["candidates"] if "LEVEL=2" in c.artifact_version.content)
        comparison = compare_run(fixture["db"], report.run_id, rejected.id)
        assert comparison["splits"]["holdout"]["regressed"] == 1
        assert comparison["splits"]["holdout"]["fixed"] == 2
        assert report.recommended_candidate_id is None
        assert fixture["result"]["recommended_candidate_id"] is None
        assert fixture["result"]["best_score"] == fixture["result"]["baseline_score"]
    finally:
        _close_fixture(fixture)


def test_runner_stops_before_the_next_call_after_token_budget_is_exhausted():
    fixture = _run_fixture(max_tokens=61)
    try:
        result = fixture["result"]
        run = fixture["run"]
        report = fixture["report"]
        adapter = fixture["resources"]["adapter"]
        fake_llm = fixture["resources"]["llm"]

        assert result["status"] == "completed"
        assert result["recommended_candidate_id"] is None
        assert result["best_score"] == result["baseline_score"]
        assert run.stop_reason == "budget_exhausted:max_tokens"
        assert all(
            candidate.status == CandidateStatus.ELIMINATED
            for candidate in fixture["candidates"]
        )
        assert all(
            candidate.scores["_budget_exhausted"] == "max_tokens"
            for candidate in fixture["candidates"]
        )

        # Nine optimization-visible cases run for the baseline.  The mutator's
        # final indivisible call may cross the limit, but no candidate or
        # locked-test target call starts afterwards.
        assert len(adapter.calls) == 9
        assert not any("LOCKED_SECRET" in question for _id, question, _content in adapter.calls)
        assert len(fake_llm.reflect_calls) == 1
        assert len(fake_llm.mutate_calls) == 2
        resources = report.resource_consumption
        assert resources["budget"]["exhaustion_reason"] == "max_tokens"
        assert fake_llm.closed is True
        assert adapter.closed is True
    finally:
        _close_fixture(fixture)


def test_validation_hard_constraint_cannot_be_hidden_by_better_train_scores():
    fixture = _run_fixture(hard_accuracy_threshold=0.75)
    try:
        result = fixture["result"]
        local_candidates = [
            candidate
            for candidate in fixture["candidates"]
            if candidate.mutation_strategy == "local_repair"
        ]

        # LEVEL=1 gets 5/6 train cases right but only 2/3 validation cases.
        # The validation threshold must fail even though a train+validation
        # aggregate would exceed 0.75.
        assert local_candidates
        assert all(candidate.passed_constraints is False for candidate in local_candidates)
        assert all(candidate.status == CandidateStatus.FILTERED for candidate in local_candidates)
        assert result["recommended_candidate_id"] is None
        assert result["best_score"] == result["baseline_score"]
    finally:
        _close_fixture(fixture)


def test_cost_metric_is_a_soft_objective_unless_explicitly_guarded():
    fixture = _run_fixture(include_token_metric=True)
    try:
        result = fixture["result"]
        round1_good = next(
            candidate
            for candidate in fixture["candidates"]
            if candidate.round_number == 1 and "LEVEL=1" in candidate.artifact_version.content
        )

        assert round1_good.scores["_raw"]["token_efficiency"] > 4.0
        assert round1_good.regression_passed is True
        assert result["recommended_candidate_id"] is not None
        assert result["best_score"] > result["baseline_score"]
    finally:
        _close_fixture(fixture)


def test_failure_path_marks_run_failed_and_closes_both_resources():
    fixture = _run_fixture(
        llm_options={"fail_on_judge": True},
        expect_failure=True,
    )
    try:
        assert isinstance(fixture["execution_error"], RuntimeError)
        assert fixture["run"].phase == RunPhase.FAILED
        assert "offline judge failure" in fixture["run"].stop_reason
        assert fixture["report"] is None
        assert fixture["resources"]["llm"].closed is True
        assert fixture["resources"]["adapter"].closed is True
    finally:
        _close_fixture(fixture)


def test_non_finite_judge_score_is_rejected_instead_of_becoming_full_credit():
    fixture = _run_fixture(
        llm_options={"nan_on_judge": True},
        expect_failure=True,
    )
    try:
        assert isinstance(fixture["execution_error"], ValueError)
        assert "non-finite score" in str(fixture["execution_error"])
        assert fixture["run"].phase == RunPhase.FAILED
        assert fixture["resources"]["llm"].closed is True
        assert fixture["resources"]["adapter"].closed is True
    finally:
        _close_fixture(fixture)


def test_pause_stays_paused_and_is_not_misreported_as_completed():
    fixture = _run_fixture(pause_immediately=True)
    try:
        assert fixture["result"]["status"] == "paused"
        assert fixture["result"]["resume_supported"] is True
        assert fixture["run"].phase == RunPhase.PAUSED
        assert fixture["run"].stop_reason == "user_paused"
        assert fixture["report"] is None
        assert fixture["candidates"] == []
        checkpoints = fixture["resources"]["controller"].checkpoints
        assert len(checkpoints) == 1
        assert checkpoints[0][0:2] == (1, "failure_analysis")
        assert checkpoints[0][2]["resume_schema_version"] == 1
        assert checkpoints[0][2]["completed_round"] == 0
        assert checkpoints[0][2]["current_candidate_id"] is None
        assert fixture["resources"]["llm"].closed is True
        assert fixture["resources"]["adapter"].closed is True
    finally:
        _close_fixture(fixture)


def test_runner_resumes_from_completed_round_without_replaying_baseline():
    controller = PauseOnSecondBoundaryController()
    fixture = _run_fixture(controller=controller)
    try:
        assert fixture["result"]["status"] == "paused"
        assert fixture["run"].current_round == 2
        assert controller.checkpoints[-1][2]["completed_round"] == 1

        fixture["db"].close()
        controller.pause_enabled = False
        resumed = asyncio.run(
            fixture["resources"]["runner"].execute(
                fixture["run"].id,
                controller=controller,
                resume_from_checkpoint=True,
            )
        )
        assert resumed["status"] == "completed"
        assert resumed["rounds"] == 2

        session = fixture["resources"]["session_factory"]()
        try:
            persisted_run = session.query(Run).filter(Run.id == fixture["run"].id).one()
            report = session.query(Report).filter(Report.run_id == persisted_run.id).one()
            candidates = (
                session.query(Candidate)
                .filter(Candidate.run_id == persisted_run.id)
                .order_by(Candidate.round_number, Candidate.id)
                .all()
            )
            start_version_id = persisted_run.start_artifact_version_id
            baseline_optimization_executions = (
                session.query(Execution)
                .filter(
                    Execution.run_id == persisted_run.id,
                    Execution.artifact_version_id == start_version_id,
                    Execution.test_case_id.in_(range(1, 10)),
                )
                .all()
            )
            assert persisted_run.phase == RunPhase.COMPLETED
            assert report.recommended_candidate_id is not None
            assert [candidate.round_number for candidate in candidates] == [1, 1, 2, 2]
            assert len(baseline_optimization_executions) == 9
        finally:
            session.close()
    finally:
        fixture["engine"].dispose()


def test_train_partition_critical_case_is_not_silently_ignored():
    fixture = _run_fixture(require_train_critical_case=True)
    try:
        result = fixture["result"]
        local_candidates = [
            candidate
            for candidate in fixture["candidates"]
            if candidate.mutation_strategy == "local_repair"
        ]

        assert local_candidates
        assert all(candidate.passed_constraints is False for candidate in local_candidates)
        assert all(
            any(
                "critical case" in violation
                for violation in candidate.scores["_constraint_violations"]
            )
            for candidate in local_candidates
        )
        assert result["recommended_candidate_id"] is None
    finally:
        _close_fixture(fixture)

def test_explicit_grader_runs_search_and_acceptance_without_llm_judging():
    fixture = _run_fixture(grader={"kind": "exact"}, llm_options={"fail_on_judge": True})
    try:
        assert fixture["result"]["status"] == "completed"
        assert fixture["resources"]["llm"].mutate_calls
        report = fixture["report"]
        assert json.loads(report.summary)["grader"]["kind"] == "exact"
        assert report.recommended_candidate_id is not None
        result = compare_run(fixture["db"], report.run_id, report.recommended_candidate_id)
        assert result["splits"]["holdout"]["fixed"] == 2
    finally:
        _close_fixture(fixture)
