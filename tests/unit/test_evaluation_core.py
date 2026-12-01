"""Invariants for comparable metrics and direction-aware regression."""

import pytest

from packages.evaluation.judge import RegressionChecker
from packages.evaluation.metrics import (
    EvaluationConfig,
    MetricCalculator,
    MetricConfig,
    MetricDirection,
    ScoredExecution,
)


def _execution(candidate_id: int, case_id: int, **scores: float) -> ScoredExecution:
    return ScoredExecution(
        execution_id=candidate_id * 100 + case_id,
        candidate_id=candidate_id,
        test_case_id=case_id,
        scores=scores,
    )


def test_all_zero_accuracy_stays_zero_utility():
    scored = [_execution(1, 1, accuracy=0.0), _execution(1, 2, accuracy=0.0)]

    MetricCalculator.normalize_scores(
        scored, "accuracy", MetricDirection.HIGHER_BETTER
    )

    assert [item.scores["accuracy"] for item in scored] == [0.0, 0.0]
    assert [item.utility_scores["accuracy"] for item in scored] == [0.0, 0.0]


def test_frozen_reference_makes_costs_comparable_across_candidates():
    metrics = [MetricConfig("latency", MetricDirection.LOWER_BETTER)]
    baseline = [_execution(0, 1, latency=100.0)]
    faster = [_execution(1, 1, latency=50.0)]
    slower = [_execution(2, 1, latency=200.0)]

    references = MetricCalculator.freeze_references(baseline, metrics)
    MetricCalculator.compute_utilities(baseline, metrics, references)
    MetricCalculator.compute_utilities(faster, metrics, references)
    MetricCalculator.compute_utilities(slower, metrics, references)

    assert references == {"latency": 100.0}
    assert faster[0].utility_scores["latency"] > baseline[0].utility_scores["latency"]
    assert baseline[0].utility_scores["latency"] > slower[0].utility_scores["latency"]
    assert baseline[0].scores["latency"] == 100.0


def test_composite_requires_comparable_utilities():
    metrics = [MetricConfig("latency", MetricDirection.LOWER_BETTER, weight=1.0)]
    scored = [_execution(1, 1, latency=100.0)]

    with pytest.raises(ValueError, match="Missing comparable utility"):
        MetricCalculator.compute_composite(scored, metrics)


def test_composite_uses_same_frozen_scale_for_all_candidates():
    metrics = [
        MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, weight=0.8),
        MetricConfig("latency", MetricDirection.LOWER_BETTER, weight=0.2),
    ]
    baseline = [_execution(0, 1, accuracy=0.5, latency=100.0)]
    candidates = [
        _execution(1, 1, accuracy=0.9, latency=80.0),
        _execution(2, 1, accuracy=0.6, latency=200.0),
    ]

    references = MetricCalculator.freeze_references(baseline, metrics)
    MetricCalculator.compute_utilities(baseline, metrics, references)
    MetricCalculator.compute_utilities(candidates, metrics, references)
    composite = MetricCalculator.compute_composite(candidates, metrics)

    assert composite[1] > composite[2]


def test_regression_is_direction_aware():
    baseline = {1: {"accuracy": 0.90, "latency": 100.0}}
    candidate = {1: {"accuracy": 0.88, "latency": 104.0}}

    passed, violations = RegressionChecker.check_regression(
        baseline,
        candidate,
        metric_directions={
            "accuracy": MetricDirection.HIGHER_BETTER,
            "latency": MetricDirection.LOWER_BETTER,
        },
    )

    assert passed
    assert violations == []

    passed, violations = RegressionChecker.check_regression(
        baseline,
        {1: {"accuracy": 0.80, "latency": 120.0}},
        metric_directions={
            "accuracy": "higher_better",
            "latency": "lower_better",
        },
    )

    assert not passed
    assert len(violations) == 2
    assert "direction=higher_better" in violations[0]
    assert "direction=lower_better" in violations[1]


def test_regression_reports_missing_case_and_metric():
    baseline = {
        1: {"accuracy": 1.0, "latency": 100.0},
        2: {"accuracy": 0.8},
    }
    candidate = {1: {"accuracy": 1.0}}

    passed, violations = RegressionChecker.check_regression(baseline, candidate)

    assert not passed
    assert "metric 'latency': missing candidate score" in violations[0]
    assert "Case 2: missing candidate scores" in violations[1]


def test_regression_supports_metric_specific_tolerances():
    passed, violations = RegressionChecker.check_regression(
        {1: {"latency": 100.0}},
        {1: {"latency": 115.0}},
        metric_directions={"latency": MetricDirection.LOWER_BETTER},
        metric_tolerances={"latency": 0.20},
    )

    assert passed
    assert violations == []


def test_composite_is_weighted_by_case_importance():
    metrics = [
        MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, weight=1.0)
    ]
    scored = [
        ScoredExecution(
            execution_id=101,
            candidate_id=1,
            test_case_id=1,
            scores={"accuracy": 1.0},
            utility_scores={"accuracy": 1.0},
            case_weight=9.0,
        ),
        ScoredExecution(
            execution_id=102,
            candidate_id=1,
            test_case_id=2,
            scores={"accuracy": 0.0},
            utility_scores={"accuracy": 0.0},
            case_weight=1.0,
        ),
        ScoredExecution(
            execution_id=201,
            candidate_id=2,
            test_case_id=1,
            scores={"accuracy": 0.0},
            utility_scores={"accuracy": 0.0},
            case_weight=9.0,
        ),
        ScoredExecution(
            execution_id=202,
            candidate_id=2,
            test_case_id=2,
            scores={"accuracy": 1.0},
            utility_scores={"accuracy": 1.0},
            case_weight=1.0,
        ),
    ]

    composite = MetricCalculator.compute_composite(scored, metrics)

    assert composite == pytest.approx({1: 0.9, 2: 0.1})
    assert composite[1] > composite[2]


@pytest.mark.parametrize("invalid_weight", [0.0, -1.0])
def test_composite_rejects_non_positive_case_weight(invalid_weight: float):
    metrics = [
        MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, weight=1.0)
    ]

    with pytest.raises(
        ValueError,
        match=r"case[_ ]weights?.*(positive|greater than zero)",
    ):
        scored = [
            ScoredExecution(
                execution_id=101,
                candidate_id=1,
                test_case_id=1,
                scores={"accuracy": 1.0},
                utility_scores={"accuracy": 1.0},
                case_weight=invalid_weight,
            )
        ]
        MetricCalculator.compute_composite(scored, metrics)


def test_hard_constraint_requires_a_finite_threshold():
    missing = EvaluationConfig(
        metrics=[
            MetricConfig(
                "accuracy",
                MetricDirection.HIGHER_BETTER,
                weight=1.0,
                is_hard_constraint=True,
            )
        ]
    )
    infinite = EvaluationConfig(
        metrics=[
            MetricConfig(
                "accuracy",
                MetricDirection.HIGHER_BETTER,
                weight=1.0,
                is_hard_constraint=True,
                threshold=float("inf"),
            )
        ]
    )

    assert missing.validate() == (False, "Hard-constraint metrics require a threshold")
    assert infinite.validate() == (False, "Metric thresholds must be finite")


def test_non_finite_metric_values_are_rejected():
    metrics = [MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, weight=1.0)]
    scored = [_execution(0, 1, accuracy=float("nan"))]

    with pytest.raises(ValueError, match="must be finite"):
        MetricCalculator.freeze_references(scored, metrics)
