"""Run the existing LoopForge optimizer against shared mail extraction scores."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Callable

from sqlalchemy import URL, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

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
    TestCase as EvaluationCase,
)
from packages.adapters.protocol import (
    AdapterRequest,
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)
from packages.evaluation.splits import FrozenDatasetSplit, compute_dataset_hash
from packages.loop_core.llm_client import LLMResponse
from packages.loop_core.progress import ProgressEmitter
from packages.loop_core.runner import LoopRunner


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class _MailAdapter(BaseAdapter):
    def __init__(self, cases: dict[int, dict], evaluate: Callable[[str, dict], dict]):
        self.cases = cases
        self.evaluate = evaluate

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        case = self.cases[int(request.case_id)]
        try:
            result = await asyncio.to_thread(self.evaluate, request.artifact_content, case)
        except Exception as exc:
            # The shared evaluator handles ordinary model errors. Keep unexpected
            # exception messages (which may include transport details) out of SQL.
            return AdapterResponse(error=type(exc).__name__)

        input_tokens = result.get("input_tokens")
        output_tokens = result.get("output_tokens")
        usage = (
            UsageData(input_tokens=input_tokens, output_tokens=output_tokens)
            if input_tokens is not None and output_tokens is not None
            else None
        )
        predicted = result.get("prediction")
        return AdapterResponse(
            answer=_json({"prediction": predicted, "score": result["score"]}),
            trace=TraceData(
                intent=(predicted or {}).get("category"),
                steps=[
                    {"stage": "extraction", "raw_prediction": result.get("raw_prediction")},
                    {"stage": "deterministic_evaluation", "feedback": result.get("feedback", "")},
                ],
            ),
            usage=usage,
            latency_ms=float(result.get("latency_ms") or 0),
            error=result.get("error"),
        )

    async def health_check(self) -> bool:
        return True

    @property
    def capabilities(self) -> dict:
        # Token usage is recorded when provided, but can be unavailable for a
        # model error and isn't part of this arm's accuracy-only objective.
        return {"traces": True, "usage": False, "latency": True, "tool_calls": False}


class _DeterministicJudge:
    """Keep LoopRunner's real reflect and mutate calls, with a shared score."""

    def __init__(self, reflection):
        self.reflection = reflection

    @property
    def total_usage(self):
        return self.reflection.total_usage

    async def reflect(self, *args, **kwargs):
        return await self.reflection.reflect(*args, **kwargs)

    async def mutate(self, *args, **kwargs):
        return await self.reflection.mutate(*args, **kwargs)

    async def judge(self, question, answer, expected_answer) -> LLMResponse:
        # The shared evaluator already scored the exact extraction represented
        # in this answer. Reusing that score avoids a second model request.
        result = {"score": json.loads(answer)["score"]}
        return LLMResponse(content=_json(result), parsed=result)


def _seed_run(
    db: Session,
    seed_prompt: str,
    train: list[dict],
    validation: list[dict],
    gate: list[dict],
    seed: int,
    max_rounds: int,
    max_candidates: int,
    visible_input: Callable[[dict], str] | None,
) -> tuple[int, dict[int, dict]]:
    project = Project(name="Phase 2 z-mail-agent", adapter_type="phase2_mail", adapter_config={})
    db.add(project)
    db.flush()
    task = OptimizationTask(
        project_id=project.id,
        name="Recruitment mail extraction",
        artifact_type=ArtifactType.PROMPT,
        optimization_goal=(
            "Improve recruitment email category and normalized field extraction while keeping "
            "unsupported fields null and citing source evidence."
        ),
        status=TaskStatus.READY,
    )
    db.add(task)
    db.flush()
    artifact = Artifact(
        task_id=task.id,
        artifact_type=ArtifactType.PROMPT,
        content_hash=hashlib.sha256(seed_prompt.encode()).hexdigest(),
    )
    db.add(artifact)
    db.flush()
    version = ArtifactVersion(artifact_id=artifact.id, version_label="original", content=seed_prompt)
    dataset = Dataset(task_id=task.id, name="Phase 2 frozen development split")
    db.add_all([version, dataset])
    db.flush()

    case_lookup: dict[int, dict] = {}
    persisted: list[EvaluationCase] = []
    partition_ids: list[tuple[int, ...]] = []
    for partition in (train, validation, gate):
        rows = []
        for case in partition:
            # Keep split, scenario, and annotator metadata out of the reflector
            # input. Only the mail facts and the reference labels enter a case.
            mail_fields = (
                "subject", "sender_name", "sender_address", "body", "received_at", "timezone",
            )
            question = {key: case["mail"][key] for key in mail_fields if key in case["mail"]}
            row = EvaluationCase(
                dataset_id=dataset.id,
                case_type=CaseType.SEED,
                question=visible_input(case) if visible_input else _json(question),
                expected_answer=_json(case["expected"]),
            )
            rows.append((row, case))
            db.add(row)
        db.flush()
        partition_ids.append(tuple(row.id for row, _ in rows))
        case_lookup.update({row.id: case for row, case in rows})
        persisted.extend(row for row, _ in rows)

    split = FrozenDatasetSplit(
        train_ids=partition_ids[0],
        validation_ids=partition_ids[1],
        locked_test_ids=partition_ids[2],
        seed=seed,
        dataset_hash=compute_dataset_hash(persisted),
    )
    run = Run(
        task_id=task.id,
        run_label=f"Phase 2 mail extraction · seed {seed}",
        start_artifact_version_id=version.id,
        max_rounds=max_rounds,
        run_config={
            "seed": seed,
            "dataset_split": split.to_dict(),
            "max_candidates_per_round": max_candidates,
            "reflection_quality_threshold": 1.0,
            "candidate_local_repair_ratio": 0.5,
            "metrics": [{"name": "accuracy", "direction": "higher_better", "weight": 1.0}],
        },
    )
    db.add(run)
    db.flush()
    run_id = run.id
    db.commit()
    return run_id, case_lookup


def run_loopforge(
    *,
    seed_prompt: str,
    train: list[dict],
    validation: list[dict],
    gate: list[dict],
    evaluate: Callable[[str, dict], dict],
    reflection,
    run_dir: Path,
    seed: int,
    max_rounds: int = 1,
    max_candidates: int = 2,
    visible_input: Callable[[dict], str] | None = None,
) -> dict:
    """Run a native LoopRunner experiment with a development-only locked gate."""

    if not all((train, validation, gate)):
        raise ValueError("LoopForge needs non-empty train, validation, and development gate sets")
    cases = [*train, *validation, *gate]
    if len({case["case_id"] for case in cases}) != len(cases):
        raise ValueError("LoopForge optimization splits must be disjoint")
    if any(case["mail"].get("split") in {"holdout", "challenge"} for case in cases):
        raise ValueError("Final benchmark cases cannot enter LoopForge optimization")

    run_dir.mkdir(parents=True, exist_ok=True)
    database = run_dir / "loopforge.sqlite3"
    if database.exists():
        raise FileExistsError(f"Refusing to overwrite an existing LoopForge experiment: {database}")
    engine = create_engine(URL.create("sqlite", database=str(database.resolve())))
    sessions = sessionmaker(bind=engine)
    try:
        Base.metadata.create_all(engine)
        with sessions() as db:
            run_id, case_lookup = _seed_run(
                db, seed_prompt, train, validation, gate, seed, max_rounds, max_candidates, visible_input
            )

        runner = LoopRunner(
            sessions,
            adapter_factory=lambda _project, _config, _log: _MailAdapter(case_lookup, evaluate),
            llm_client_factory=lambda _config, _log: _DeterministicJudge(reflection),
            progress_emitter=ProgressEmitter(),
        )
        result = asyncio.run(runner.execute(run_id))

        with sessions() as db:
            report = db.scalar(select(Report).where(Report.run_id == run_id))
            recommended = report.recommended_candidate if report else None
            candidates = db.scalars(
                select(Candidate).where(Candidate.run_id == run_id).order_by(Candidate.id)
            ).all()
            return {
                **result,
                "prompt": recommended.artifact_version.content if recommended else seed_prompt,
                "report": json.loads(report.summary) if report and report.summary else None,
                "database": str(database),
                "candidates": [
                    {
                        "id": candidate.id,
                        "parent_id": candidate.parent_candidate_id,
                        "round": candidate.round_number,
                        "strategy": candidate.mutation_strategy,
                        "score": candidate.composite_score,
                        "status": candidate.status.value,
                        "is_pareto_optimal": candidate.is_pareto_optimal,
                        "regression_passed": candidate.regression_passed,
                        "passed_constraints": candidate.passed_constraints,
                        "scores": candidate.scores,
                        "prompt": candidate.artifact_version.content,
                    }
                    for candidate in candidates
                ],
            }
    finally:
        engine.dispose()
