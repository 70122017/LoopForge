"""Production-runner end-to-end coverage for Skills optimization."""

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
    OptimizationTask,
    Project,
    Reflection,
    Report,
    Run,
    TaskStatus,
)
from apps.api.app.models import TestCase as EvaluationCase
from packages.adapters.protocol import AdapterResponse, BaseAdapter, TraceData, UsageData
from packages.evaluation.splits import FrozenDatasetSplit, compute_dataset_hash
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.loop_core.runner import LoopRunner


class DeterministicSkillAdapter(BaseAdapter):
    """Content-sensitive Skill target that always exposes a complete trace."""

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
        "LOCKED-0": 0,
        "LOCKED-1": 1,
        "LOCKED-2": 2,
    }

    def __init__(self):
        self.calls = []
        self.closed = False

    async def execute(self, request):
        content = request.artifact_content
        question = request.input["question"]
        self.calls.append(
            {
                "question": question,
                "content": content,
                "artifact_type": request.artifact_type,
            }
        )

        if "BAD" in content:
            level = -1
        elif "LEVEL=2" in content:
            level = 2
        elif "LEVEL=1" in content:
            level = 1
        else:
            level = 0

        correct = level >= self.REQUIRED_LEVEL[question]
        field = question.lower().replace("-", "_")
        tool = "query_bond_trades" if correct else "query_bond_info"
        params = {"field": field if correct else "wrong_field"}
        trace = TraceData(
            intent="query_trade_data",
            tool_calls=[{"tool": tool, "params": params, "result": {"status": "ok"}}],
            field_mappings=[
                {
                    "user_expression": question,
                    "mapped_field": params["field"],
                    "confidence": 1.0 if correct else 0.0,
                }
            ],
            steps=[
                {"step": 1, "action": "select_tool", "result": tool},
                {"step": 2, "action": "map_field", "result": params["field"]},
            ],
        )
        return AdapterResponse(
            answer="ok" if correct else "wrong",
            trace=trace,
            usage=UsageData(input_tokens=3, output_tokens=1),
            latency_ms=10.0,
        )

    async def health_check(self):
        return True

    @property
    def capabilities(self):
        return {
            "traces": True,
            "usage": True,
            "latency": True,
            "tool_calls": True,
            "field_mappings": True,
        }

    async def close(self):
        self.closed = True


class RecordingSkillLLM:
    """Deterministic reflector/mutator used with the unmodified LoopRunner."""

    def __init__(self):
        self.reflect_calls = []
        self.mutate_calls = []
        self.closed = False
        self._total_usage = LLMUsage(model="offline-skill-fake")

    @property
    def total_usage(self):
        return self._total_usage

    def _response(self, payload):
        usage = LLMUsage(input_tokens=2, output_tokens=1, model="offline-skill-fake")
        self._total_usage.input_tokens += usage.input_tokens
        self._total_usage.output_tokens += usage.output_tokens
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
                "failure_clusters": [{"name": "tool_or_parameter_mismatch"}],
                "root_causes": [{"cause": "missing routing rule"}],
                "improvement_directions": [{"action": "add a routing rule"}],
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
                "object_type": object_type,
                "reflection": copy.deepcopy(reflection),
            }
        )
        if mutation_strategy == "global_rewrite":
            content = "SKILL BAD deterministic candidate"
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
        raise AssertionError("Skills-only metrics must not invoke the answer judge")

    async def close(self):
        self.closed = True


def test_skill_run_uses_production_runner_for_two_rounds_and_complete_traces():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    db = session_factory()

    project = Project(name="skill-offline", adapter_type="injected", adapter_config={})
    db.add(project)
    db.flush()
    task = OptimizationTask(
        project_id=project.id,
        name="production-runner-skill-e2e",
        artifact_type=ArtifactType.SKILL,
        optimization_goal="improve tool routing and parameter mapping",
        status=TaskStatus.READY,
    )
    db.add(task)
    db.flush()
    artifact = Artifact(
        task_id=task.id,
        artifact_type=ArtifactType.SKILL,
        content_hash="skill-offline-v1",
    )
    db.add(artifact)
    db.flush()
    start_version = ArtifactVersion(
        artifact_id=artifact.id,
        version_label="v1.0",
        content="SKILL LEVEL=0 deterministic baseline",
    )
    db.add(start_version)
    db.flush()
    dataset = Dataset(task_id=task.id, name="skill frozen split")
    db.add(dataset)
    db.flush()

    grouped_questions = {
        "train": [f"TRAIN-{index}" for index in range(6)],
        "validation": [f"VALIDATION-{index}" for index in range(3)],
        "locked": [f"LOCKED-{index}" for index in range(3)],
    }
    cases = {}
    for group, questions in grouped_questions.items():
        cases[group] = []
        for question in questions:
            case = EvaluationCase(
                dataset_id=dataset.id,
                case_type=CaseType.SEED,
                question=question,
                expected_answer="ok",
                inferred_intent="query_trade_data",
                inferred_target_fields={"field": question.lower().replace("-", "_")},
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
        seed=23,
        dataset_hash=compute_dataset_hash(all_cases),
    )
    run = Run(
        task_id=task.id,
        run_label="production-skill-e2e",
        start_artifact_version_id=start_version.id,
        max_rounds=2,
        run_config={
            "seed": 23,
            "dataset_split": split.to_dict(),
            "max_candidates_per_round": 2,
            "candidate_local_repair_ratio": 0.5,
            "minimum_improvement": 0.0,
            "metrics": [
                {
                    "name": "tool_selection_accuracy",
                    "direction": "higher_better",
                    "weight": 0.6,
                },
                {
                    "name": "parameter_accuracy",
                    "direction": "higher_better",
                    "weight": 0.4,
                },
            ],
        },
    )
    db.add(run)
    db.commit()
    run_id = run.id
    db.close()

    resources = {}

    def adapter_factory(project, config, log):
        adapter = DeterministicSkillAdapter()
        resources["adapter"] = adapter
        return adapter

    def llm_factory(config, log):
        llm = RecordingSkillLLM()
        resources["llm"] = llm
        return llm

    runner = LoopRunner(
        session_factory,
        adapter_factory=adapter_factory,
        llm_client_factory=llm_factory,
    )
    result = asyncio.run(runner.execute(run_id))

    verify_db = session_factory()
    try:
        candidates = (
            verify_db.query(Candidate)
            .filter(Candidate.run_id == run_id)
            .order_by(Candidate.round_number, Candidate.id)
            .all()
        )
        reflections = (
            verify_db.query(Reflection)
            .filter(Reflection.run_id == run_id)
            .order_by(Reflection.round_number)
            .all()
        )
        executions = verify_db.query(Execution).filter(Execution.run_id == run_id).all()
        report = verify_db.query(Report).filter(Report.run_id == run_id).one()

        assert result["status"] == "completed"
        assert result["best_score"] > result["baseline_score"]
        assert len(candidates) == 4
        assert len(reflections) == 2
        assert {candidate.mutation_strategy for candidate in candidates} == {
            "local_repair",
            "global_rewrite",
        }
        assert {candidate.round_number for candidate in candidates} == {1, 2}

        round1 = next(
            candidate
            for candidate in candidates
            if candidate.round_number == 1
            and "LEVEL=1" in candidate.artifact_version.content
        )
        round2 = next(
            candidate
            for candidate in candidates
            if candidate.round_number == 2
            and "LEVEL=2" in candidate.artifact_version.content
        )
        assert round1.regression_passed is True
        assert round2.regression_passed is True
        assert round2.parent_candidate_id == round1.id
        assert report.recommended_candidate_id == round2.id
        review = compare_run(verify_db, run_id, round2.id)
        assert review["splits"]["holdout"]["paired"] == 3
        assert "LOCKED-" not in json.dumps(review)
        assert any("tool_selection_accuracy" in row["candidate"].get("scores", {}) for row in review["rows"])
        assert round2.is_pareto_optimal is True

        bad_candidates = [
            candidate for candidate in candidates if "BAD" in candidate.artifact_version.content
        ]
        assert len(bad_candidates) == 2
        assert all(candidate.status == CandidateStatus.ELIMINATED for candidate in bad_candidates)
        assert all(candidate.regression_passed is False for candidate in bad_candidates)

        assert executions
        assert all(execution.trace is not None for execution in executions)
        assert all(execution.trace.tool_calls for execution in executions)
        assert all(execution.trace.field_mappings for execution in executions)
        assert all(call["artifact_type"] == "skill" for call in resources["adapter"].calls)
        assert all(call["object_type"] == "skill" for call in resources["llm"].mutate_calls)
        assert all(call["failure_cases"] for call in resources["llm"].reflect_calls)

        summary = json.loads(report.summary)
        assert summary["evaluation_mode"] == "separated"
        assert summary["locked_test_passed"] is True
        assert resources["adapter"].closed is True
        assert resources["llm"].closed is True
    finally:
        verify_db.close()
        engine.dispose()
