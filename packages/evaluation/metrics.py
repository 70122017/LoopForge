"""Evaluation metrics and scoring for optimization runs.

Implements user-configurable multi-objective evaluation (D9, D10).
"""

import math
from dataclasses import dataclass, field
from enum import Enum

from .comparison import EvaluationResult


class MetricDirection(Enum):
    HIGHER_BETTER = "higher_better"
    LOWER_BETTER = "lower_better"


@dataclass
class MetricConfig:
    """Configuration for a single evaluation metric."""

    name: str
    direction: MetricDirection
    weight: float = 1.0
    is_hard_constraint: bool = False
    threshold: float | None = None
    regression_tolerance: float | None = None
    description: str = ""


@dataclass
class EvaluationConfig:
    """Complete evaluation configuration for a run (per D10)."""

    metrics: list[MetricConfig] = field(default_factory=list)
    normalize: bool = True

    def validate(self) -> tuple[bool, str | None]:
        """Validate the metric contract before an optimization run starts."""
        if not self.metrics:
            return False, "At least one metric must be configured"
        names = [metric.name for metric in self.metrics]
        if len(names) != len(set(names)):
            return False, "Metric names must be unique"
        if any(
            not math.isfinite(metric.weight) or metric.weight < 0
            for metric in self.metrics
        ):
            return False, "Metric weights must be finite and non-negative"
        if any(
            metric.is_hard_constraint and metric.threshold is None
            for metric in self.metrics
        ):
            return False, "Hard-constraint metrics require a threshold"
        if any(
            metric.threshold is not None and not math.isfinite(metric.threshold)
            for metric in self.metrics
        ):
            return False, "Metric thresholds must be finite"
        if any(
            metric.regression_tolerance is not None
            and (
                not math.isfinite(metric.regression_tolerance)
                or metric.regression_tolerance < 0
            )
            for metric in self.metrics
        ):
            return False, "Regression tolerances must be finite and non-negative"
        total_weight = sum(m.weight for m in self.metrics)
        if not math.isfinite(total_weight) or abs(total_weight - 1.0) > 0.01:
            return False, f"Metric weights sum to {total_weight}, expected 1.0"
        return True, None

    @classmethod
    def default_prompt_config(cls) -> "EvaluationConfig":
        return cls(
            metrics=[
                MetricConfig(
                    name="accuracy",
                    direction=MetricDirection.HIGHER_BETTER,
                    weight=0.60,
                    description="Answer correctness",
                ),
                MetricConfig(
                    name="latency",
                    direction=MetricDirection.LOWER_BETTER,
                    weight=0.20,
                    description="Response time in milliseconds",
                ),
                MetricConfig(
                    name="token_efficiency",
                    direction=MetricDirection.LOWER_BETTER,
                    weight=0.20,
                    description="Total tokens consumed",
                ),
            ]
        )

    @classmethod
    def preset(cls, direction: str = "balanced") -> "EvaluationConfig":
        """Return a preset metric configuration based on optimization direction.

        direction: "accuracy"（准确性优先）| "efficiency"（效率/时延优先）|
                   "token"（Token 消耗优先）| "balanced"（平衡，默认）
        """
        presets = {
            "accuracy": [
                MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, 0.80, description="准确性"),
                MetricConfig("latency", MetricDirection.LOWER_BETTER, 0.10, description="时延"),
                MetricConfig("token_efficiency", MetricDirection.LOWER_BETTER, 0.10, description="Token"),
            ],
            "efficiency": [
                MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, 0.40, description="准确性"),
                MetricConfig("latency", MetricDirection.LOWER_BETTER, 0.50, description="时延"),
                MetricConfig("token_efficiency", MetricDirection.LOWER_BETTER, 0.10, description="Token"),
            ],
            "token": [
                MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, 0.40, description="准确性"),
                MetricConfig("latency", MetricDirection.LOWER_BETTER, 0.10, description="时延"),
                MetricConfig("token_efficiency", MetricDirection.LOWER_BETTER, 0.50, description="Token"),
            ],
            "balanced": [
                MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, 0.60, description="准确性"),
                MetricConfig("latency", MetricDirection.LOWER_BETTER, 0.20, description="时延"),
                MetricConfig("token_efficiency", MetricDirection.LOWER_BETTER, 0.20, description="Token"),
            ],
        }
        metrics = presets.get(direction, presets["balanced"])
        return cls(metrics=metrics, normalize=True)

    @classmethod
    def default_skill_config(cls) -> "EvaluationConfig":
        return cls(
            metrics=[
                MetricConfig(
                    name="tool_selection_accuracy",
                    direction=MetricDirection.HIGHER_BETTER,
                    weight=0.35,
                    description="Correct tool selection",
                ),
                MetricConfig(
                    name="parameter_accuracy",
                    direction=MetricDirection.HIGHER_BETTER,
                    weight=0.25,
                    description="Correct tool parameters",
                ),
                MetricConfig(
                    name="answer_correctness",
                    direction=MetricDirection.HIGHER_BETTER,
                    weight=0.20,
                    description="Final answer correctness",
                ),
                MetricConfig(
                    name="latency",
                    direction=MetricDirection.LOWER_BETTER,
                    weight=0.10,
                    description="Response time",
                ),
                MetricConfig(
                    name="token_efficiency",
                    direction=MetricDirection.LOWER_BETTER,
                    weight=0.10,
                    description="Token consumption",
                ),
            ]
        )


@dataclass
class ScoredExecution:
    """A single execution with its metric scores."""

    execution_id: int
    candidate_id: int
    test_case_id: int
    case_weight: float = 1.0
    # Raw metric values. These are never overwritten by utility conversion.
    scores: dict[str, float] = field(default_factory=dict)
    # Comparable, higher-is-better values used only for aggregation/selection.
    utility_scores: dict[str, float] = field(default_factory=dict)
    passed_constraints: bool = True
    constraint_violations: list[str] = field(default_factory=list)
    # The local grader's observation, independent of a model's diagnosis.
    accuracy_reason: str | None = None
    accuracy_observation: EvaluationResult | None = None
    partition: str = "execution"


class MetricCalculator:
    """Computes evaluation metrics from execution results."""

    @staticmethod
    def compute_accuracy(
        answer: str,
        expected: str,
    ) -> float:
        """Simple exact-match accuracy (MVP).

        In production, this would use fuzzy matching, LLM judge, etc.
        """
        if not answer or not expected:
            return 0.0
        # Normalize and compare
        a = answer.strip().lower()
        e = expected.strip().lower()
        if a == e:
            return 1.0
        # Check if expected is contained in answer
        if e in a:
            return 0.8
        return 0.0

    @staticmethod
    def compute_token_efficiency(
        input_tokens: int,
        output_tokens: int,
    ) -> float:
        """Return the raw token count (lower is better)."""
        return float(input_tokens + output_tokens)

    @staticmethod
    def compute_latency(latency_ms: float) -> float:
        return latency_ms

    @staticmethod
    def normalize_scores(
        scored_executions: list[ScoredExecution],
        metric_name: str,
        direction: MetricDirection,
    ) -> None:
        """Populate utilities for an already bounded higher-is-better metric.

        Kept for source compatibility, this deliberately no longer performs
        candidate-local min-max normalization. Such normalization makes two
        candidates incomparable and turns a constant all-zero vector into all
        ones. Cost metrics require a frozen baseline reference and must use
        :meth:`compute_utilities` instead.
        """
        if direction == MetricDirection.LOWER_BETTER:
            raise ValueError(
                "lower-better metrics require a frozen reference; "
                "use MetricCalculator.compute_utilities"
            )
        for execution in scored_executions:
            raw = execution.scores.get(metric_name)
            if raw is None:
                raise ValueError(f"Missing raw metric '{metric_name}'")
            execution.utility_scores[metric_name] = MetricCalculator._clamp01(raw)

    @staticmethod
    def freeze_references(
        baseline_executions: list[ScoredExecution],
        metrics: list[MetricConfig],
    ) -> dict[str, float]:
        """Build utility references from the baseline and freeze them per run."""
        references: dict[str, float] = {}
        for metric in metrics:
            weighted_values = []
            for execution in baseline_executions:
                if metric.name not in execution.scores:
                    raise ValueError(f"Missing raw metric '{metric.name}'")
                if execution.case_weight <= 0:
                    raise ValueError("case weights must be greater than zero")
                raw_value = float(execution.scores[metric.name])
                if not math.isfinite(raw_value):
                    raise ValueError(f"Metric '{metric.name}' must be finite")
                weighted_values.append((raw_value, execution.case_weight))

            if not weighted_values:
                raise ValueError(
                    f"Cannot freeze reference for '{metric.name}' without baseline scores"
                )
            values = [value for value, _weight in weighted_values]

            if metric.direction == MetricDirection.LOWER_BETTER:
                # Zero is a meaningful edge case. It is kept explicitly so
                # any later positive cost maps to zero utility.
                weighted_total = sum(
                    max(0.0, value) * weight
                    for value, weight in weighted_values
                )
                total_weight = sum(weight for _value, weight in weighted_values)
                references[metric.name] = weighted_total / total_weight
            elif any(value < 0.0 or value > 1.0 for value in values):
                positive_max = max(values)
                if positive_max <= 0:
                    raise ValueError(
                        f"Unbounded higher-better metric '{metric.name}' needs "
                        "a positive baseline reference"
                    )
                references[metric.name] = positive_max
        return references

    @staticmethod
    def compute_utilities(
        scored_executions: list[ScoredExecution],
        metrics: list[MetricConfig],
        frozen_references: dict[str, float],
    ) -> None:
        """Populate comparable higher-is-better utilities without changing raw scores."""
        for execution in scored_executions:
            for metric in metrics:
                if metric.name not in execution.scores:
                    raise ValueError(f"Missing raw metric '{metric.name}'")
                raw = float(execution.scores[metric.name])
                if not math.isfinite(raw):
                    raise ValueError(f"Metric '{metric.name}' must be finite")

                if metric.direction == MetricDirection.LOWER_BETTER:
                    if metric.name not in frozen_references:
                        raise ValueError(
                            f"Missing frozen reference for lower-better metric '{metric.name}'"
                        )
                    reference = float(frozen_references[metric.name])
                    non_negative_raw = max(0.0, raw)
                    if reference <= 0:
                        utility = 1.0 if non_negative_raw <= 0 else 0.0
                    else:
                        # This scale is stable across candidates and rounds.
                        utility = reference / (reference + non_negative_raw)
                else:
                    reference = frozen_references.get(metric.name)
                    if reference is None:
                        utility = MetricCalculator._clamp01(raw)
                    elif reference <= 0:
                        raise ValueError(
                            f"Invalid frozen reference for metric '{metric.name}'"
                        )
                    else:
                        utility = MetricCalculator._clamp01(raw / reference)

                execution.utility_scores[metric.name] = utility

    @staticmethod
    def _clamp01(value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("utility values must be finite")
        return max(0.0, min(1.0, float(value)))

    @staticmethod
    def compute_composite(
        scored_executions: list[ScoredExecution],
        metrics: list[MetricConfig],
    ) -> dict[int, float]:
        """Compute weighted composite utility per candidate.

        Raw lower-is-better values must never be aggregated directly. Call
        :meth:`compute_utilities` with references frozen from the baseline
        before computing a composite score.
        """
        candidate_scores: dict[int, float] = {}
        candidate_weights: dict[int, float] = {}

        for se in scored_executions:
            cid = se.candidate_id
            missing = [m.name for m in metrics if m.name not in se.utility_scores]
            if missing:
                raise ValueError(
                    "Missing comparable utility scores for: " + ", ".join(missing)
                )
            if se.case_weight <= 0:
                raise ValueError("case weights must be greater than zero")
            if any(
                not math.isfinite(se.utility_scores[metric.name])
                for metric in metrics
            ):
                raise ValueError("utility scores must be finite")
            weighted = sum(
                se.utility_scores[m.name] * m.weight
                for m in metrics
            )
            candidate_scores[cid] = (
                candidate_scores.get(cid, 0.0) + weighted * se.case_weight
            )
            candidate_weights[cid] = (
                candidate_weights.get(cid, 0.0) + se.case_weight
            )

        # Average across test cases
        return {
            cid: total / candidate_weights[cid]
            for cid, total in candidate_scores.items()
        }
