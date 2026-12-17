"""Official GEPA arm using the shared Phase 2 mail evaluator."""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import version
from math import isfinite
from pathlib import Path
from typing import Any


COMPONENT = "system_prompt"
GEPA_VERSION = "0.1.4"

EvaluateMail = Callable[[str, dict], dict]
ReflectionModel = Callable[[str | list[dict]], str]


class _QuietLogger:
    """Keep upstream diagnostics from echoing prompts or raw transport errors."""

    def log(self, _message: str) -> None:
        pass


class _CandidateEvents:
    def __init__(self) -> None:
        self.proposals: list[dict[str, Any]] = []
        self.iterations = 0

    def on_proposal_end(self, event: dict) -> None:
        self.proposals.append(
            {"iteration": event["iteration"], "prompt": event["new_instructions"][COMPONENT]}
        )

    def on_candidate_accepted(self, event: dict) -> None:
        if self.proposals:
            self.proposals[-1].update(
                accepted=True,
                candidate_index=event["new_candidate_idx"],
                parent_indices=list(event["parent_ids"]),
                minibatch_score=event["new_score"],
            )

    def on_candidate_rejected(self, event: dict) -> None:
        if self.proposals:
            self.proposals[-1].update(
                accepted=False,
                previous_minibatch_score=event["old_score"],
                minibatch_score=event["new_score"],
                reason=event["reason"],
            )

    def on_iteration_end(self, _event: dict) -> None:
        self.iterations += 1


class _MailGEPAAdapter:
    """Adapt benchmark rows to the GEPAAdapter protocol; no custom proposer."""

    propose_new_texts = None

    def __init__(self, evaluate: EvaluateMail, *, train_ids: set[str], max_evals: int) -> None:
        self.evaluate_mail = evaluate
        self.train_ids = train_ids
        self.max_evals = max_evals
        self.evaluations = 0

    def evaluate(self, batch: list[dict], candidate: dict[str, str], capture_traces: bool = False):
        from gepa.core.adapter import EvaluationBatch

        if self.evaluations + len(batch) > self.max_evals:
            raise RuntimeError("GEPA proposed an evaluation batch beyond the Phase 2 budget")

        outputs = []
        scores = []
        for case in batch:
            self.evaluations += 1
            result = self.evaluate_mail(candidate[COMPONENT], case)
            score = float(result["score"])
            if not isfinite(score) or not 0.0 <= score <= 1.0:
                raise ValueError("GEPA requires Phase 2 scores in [0, 1]")
            outputs.append(result)
            scores.append(score)
        return EvaluationBatch(
            outputs=outputs, scores=scores, trajectories=list(batch) if capture_traces else None
        )

    def make_reflective_dataset(
        self, _candidate: dict[str, str], eval_batch, components_to_update: list[str]
    ) -> dict[str, list[dict]]:
        records = []
        for case, result in zip(eval_batch.trajectories or [], eval_batch.outputs, strict=True):
            if case["case_id"] not in self.train_ids:
                raise ValueError("Only training cases may be provided to GEPA reflection")
            mail = case["mail"]
            records.append(
                {
                    "Inputs": {
                        "subject": mail.get("subject", ""),
                        "body": str(mail.get("body", ""))[:20000],
                        "timezone": mail.get("timezone"),
                        "received_at": mail.get("received_at"),
                    },
                    "Generated Outputs": result.get("prediction") or {},
                    "Feedback": result["feedback"],
                }
            )
        return {component: records for component in components_to_update}


def run_official_gepa(
    *,
    seed_prompt: str,
    train: list[dict],
    validation: list[dict],
    evaluate: EvaluateMail,
    reflection: ReflectionModel,
    run_dir: Path,
    max_evals: int,
    seed: int,
    max_iterations: int | None = None,
) -> dict:
    """Run upstream instance-Pareto selection and reflective prompt mutation."""
    import gepa

    installed_version = version("gepa")
    if installed_version != GEPA_VERSION:
        raise RuntimeError(f"Phase 2 requires gepa=={GEPA_VERSION}, found {installed_version}")
    if not seed_prompt.strip() or not train or not validation:
        raise ValueError("Provide a seed prompt plus nonempty train and validation sets")
    train_ids = {case["case_id"] for case in train}
    validation_ids = {case["case_id"] for case in validation}
    if len(train_ids) != len(train) or len(validation_ids) != len(validation):
        raise ValueError("GEPA received duplicate case IDs")
    if train_ids & validation_ids:
        raise ValueError("GEPA training and validation cases must be separate")
    if max_evals < len(validation):
        raise ValueError("GEPA budget must cover the initial validation of the seed prompt")
    if max_iterations is not None and max_iterations < 1:
        raise ValueError("GEPA max_iterations must be positive")

    run_dir.mkdir(parents=True, exist_ok=True)
    if (run_dir / "gepa_state.bin").exists() or (run_dir / "gepa.stop").exists():
        raise FileExistsError("Use a fresh GEPA run directory for a comparable Phase 2 run")

    events = _CandidateEvents()
    adapter = _MailGEPAAdapter(evaluate, train_ids=train_ids, max_evals=max_evals)
    minibatch_size = min(3, len(train))
    reflection_calls = 0

    def reflect(messages: str | list[dict]) -> str:
        nonlocal reflection_calls
        reflection_calls += 1
        return reflection(messages)

    def stop_before_next_iteration(_state) -> bool:
        if max_iterations is not None and events.iterations >= max_iterations:
            return True
        # A single upstream proposal may score the parent, the child, and its full valset
        # before its metric stopper is consulted again. Reserve one complete iteration.
        worst_case_calls = 2 * minibatch_size + len(validation)
        return adapter.evaluations + worst_case_calls > max_evals

    result = gepa.optimize(
        seed_candidate={COMPONENT: seed_prompt},
        trainset=train,
        valset=validation,
        adapter=adapter,
        reflection_lm=reflect,
        candidate_selection_strategy="pareto",
        frontier_type="instance",
        reflection_minibatch_size=minibatch_size,
        use_merge=False,
        max_metric_calls=max_evals,
        stop_callbacks=stop_before_next_iteration,
        logger=_QuietLogger(),
        run_dir=str(run_dir),
        callbacks=[events],
        seed=seed,
        track_best_outputs=False,
    )
    if adapter.evaluations != result.total_metric_calls:
        raise RuntimeError("GEPA's metric call count disagrees with the shared evaluator")

    return {
        "status": "completed",
        "prompt": result.best_candidate[COMPONENT],
        "gepa_version": installed_version,
        "best_candidate_index": result.best_idx,
        "metric_calls": adapter.evaluations,
        "max_metric_calls": max_evals,
        "reflection_calls": reflection_calls,
        "iterations": events.iterations,
        "minibatch_size": minibatch_size,
        "candidates": [
            {
                "candidate_index": index,
                "prompt": candidate[COMPONENT],
                "parent_indices": result.parents[index],
                "validation_score": result.val_aggregate_scores[index],
                "validation_scores": {
                    validation[key]["case_id"]: score
                    for key, score in result.val_subscores[index].items()
                },
            }
            for index, candidate in enumerate(result.candidates)
        ],
        "proposals": events.proposals,
    }
