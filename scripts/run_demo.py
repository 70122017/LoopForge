"""Run a deterministic two-round demo through the production LoopRunner.

The demo uses local fake Adapter/LLM implementations through LoopRunner's
documented dependency-injection hooks. It does not monkeypatch the Runner and
does not make network calls. All state lives in a temporary SQLite database.

Usage:
    python scripts/run_demo.py
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from apps.api.app.core.database import Base  # noqa: E402
from apps.api.app.models import (  # noqa: E402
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
from packages.adapters.protocol import (  # noqa: E402
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)
from packages.evaluation.splits import (  # noqa: E402
    FrozenDatasetSplit,
    compute_dataset_hash,
)
from packages.loop_core.llm_client import LLMResponse, LLMUsage  # noqa: E402
from packages.loop_core.runner import LoopRunner  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("loopforge.demo")


class DemoAdapter(BaseAdapter):
    """Content-sensitive offline target that improves at LEVEL=1/2."""

    REQUIRED_LEVEL = {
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

    def __init__(self) -> None:
        self.closed = False

    async def execute(self, request):
        content = request.artifact_content
        if "BAD" in content:
            level = -1
        elif "LEVEL=2" in content:
            level = 2
        elif "LEVEL=1" in content:
            level = 1
        else:
            level = 0
        question = request.input["question"]
        answer = "ok" if level >= self.REQUIRED_LEVEL[question] else "wrong"
        return AdapterResponse(
            answer=answer,
            trace=TraceData(intent="classify", steps=[{"level": level}]),
            usage=UsageData(input_tokens=3, output_tokens=1),
            latency_ms=10.0,
        )

    async def health_check(self):
        return True

    async def close(self) -> None:
        self.closed = True

    @property
    def capabilities(self):
        return {
            "traces": True,
            "usage": True,
            "latency": True,
            "tool_calls": False,
        }


class DemoOptimizer:
    """Deterministic reflection/mutation/judge client for an offline demo."""

    def __init__(self) -> None:
        self._total_usage = LLMUsage(model="offline-demo")
        self.closed = False

    @property
    def total_usage(self):
        return self._total_usage

    def _response(self, payload: dict) -> LLMResponse:
        usage = LLMUsage(input_tokens=2, output_tokens=1, model="offline-demo")
        self._total_usage.input_tokens += usage.input_tokens
        self._total_usage.output_tokens += usage.output_tokens
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False),
            usage=usage,
            parsed=payload,
        )

    async def reflect(self, current_prompt, optimization_goal, failure_cases, metrics):
        del current_prompt, optimization_goal, metrics
        return self._response(
            {
                "failure_clusters": [
                    {"name": "insufficient_level", "cases": len(failure_cases)}
                ],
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
        del optimization_goal, reflection, object_type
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
        del question, criteria
        score = 1.0 if answer == expected_answer else 0.0
        return self._response(
            {
                "score": score,
                "is_correct": bool(score),
                "reasoning": "deterministic exact match",
                "errors": [] if score else ["mismatch"],
            }
        )

    async def close(self) -> None:
        self.closed = True


class DemoEmitter:
    async def emit_phase(self, run_id, phase, message, **kwargs):
        del run_id, kwargs
        logger.debug("%s: %s", phase, message)


def _seed_demo(session_factory) -> int:
    db = session_factory()
    try:
        project = Project(name="Offline demo", adapter_type="injected", adapter_config={})
        db.add(project)
        db.flush()
        task = OptimizationTask(
            project_id=project.id,
            name="Production Runner offline demo",
            artifact_type=ArtifactType.PROMPT,
            optimization_goal="increase deterministic coverage without regressions",
            status=TaskStatus.READY,
        )
        db.add(task)
        db.flush()
        artifact = Artifact(
            task_id=task.id,
            artifact_type=ArtifactType.PROMPT,
            content_hash="offline-demo-v1",
        )
        db.add(artifact)
        db.flush()
        version = ArtifactVersion(
            artifact_id=artifact.id,
            version_label="v1.0",
            content="PROMPT LEVEL=0 deterministic baseline",
        )
        db.add(version)
        db.flush()
        dataset = Dataset(task_id=task.id, name="Offline deterministic split")
        db.add(dataset)
        db.flush()

        groups = {
            "train": [f"TRAIN-{index}" for index in range(6)],
            "validation": [f"VALIDATION-{index}" for index in range(3)],
            "locked": [f"LOCKED-{index}" for index in range(3)],
        }
        cases: dict[str, list[TestCase]] = {}
        for group, questions in groups.items():
            cases[group] = []
            for question in questions:
                case = TestCase(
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
        run = Run(
            task_id=task.id,
            run_label="offline-production-runner-demo",
            start_artifact_version_id=version.id,
            max_rounds=2,
            run_config={
                "seed": 17,
                "dataset_split": split.to_dict(),
                "max_candidates_per_round": 2,
                "candidate_local_repair_ratio": 0.5,
                "minimum_improvement": 0.0,
                "metrics": [
                    {
                        "name": "accuracy",
                        "direction": "higher_better",
                        "weight": 1.0,
                    }
                ],
            },
        )
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


async def main() -> dict:
    with tempfile.TemporaryDirectory(prefix="loopforge-demo-") as temporary_directory:
        database_path = Path(temporary_directory) / "demo.db"
        engine = create_engine(
            f"sqlite:///{database_path}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(bind=engine)
        run_id = _seed_demo(session_factory)
        resources: dict[str, object] = {}

        def adapter_factory(project, config, log):
            del project, config, log
            adapter = DemoAdapter()
            resources["adapter"] = adapter
            return adapter

        def llm_factory(config, log):
            del config, log
            optimizer = DemoOptimizer()
            resources["optimizer"] = optimizer
            return optimizer

        runner = LoopRunner(
            session_factory,
            adapter_factory=adapter_factory,
            llm_client_factory=llm_factory,
            progress_emitter=DemoEmitter(),
        )
        try:
            result = await runner.execute(run_id)
            db = session_factory()
            try:
                candidates = (
                    db.query(Candidate)
                    .filter(Candidate.run_id == run_id)
                    .order_by(Candidate.round_number, Candidate.id)
                    .all()
                )
                report = db.query(Report).filter(Report.run_id == run_id).one()
                strategies_by_round = {
                    round_number: {
                        candidate.mutation_strategy
                        for candidate in candidates
                        if candidate.round_number == round_number
                    }
                    for round_number in (1, 2)
                }
                expected_strategies = {"local_repair", "global_rewrite"}
                if any(
                    strategies != expected_strategies
                    for strategies in strategies_by_round.values()
                ):
                    raise RuntimeError("demo did not produce both strategies in each round")
                if report.recommended_candidate_id is None:
                    raise RuntimeError("demo did not produce a recommended candidate")
            finally:
                db.close()

            logger.info("Production LoopRunner demo completed")
            logger.info(
                "baseline %.3f -> best %.3f (improvement %+.3f)",
                result["baseline_score"],
                result["best_score"],
                result["improvement"],
            )
            logger.info(
                "rounds=%d candidates=%d strategies=%s",
                result["rounds"],
                result["candidates"],
                copy.deepcopy(strategies_by_round),
            )
            logger.info("temporary database cleaned automatically")
            return result
        finally:
            engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
