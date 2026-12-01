"""Policy-level checks for Runner metric and adapter contracts."""

import pytest

from packages.evaluation.metrics import EvaluationConfig, MetricConfig, MetricDirection
from packages.loop_core.runner import LoopRunner


class CapabilityAdapter:
    def __init__(self, **capabilities):
        self._capabilities = capabilities

    @property
    def capabilities(self):
        return self._capabilities


def _default_config():
    return EvaluationConfig(
        metrics=[
            MetricConfig("accuracy", MetricDirection.HIGHER_BETTER, 0.6),
            MetricConfig("latency", MetricDirection.LOWER_BETTER, 0.2),
            MetricConfig("token_efficiency", MetricDirection.LOWER_BETTER, 0.2),
        ]
    )


def test_default_regression_guards_quality_but_keeps_costs_soft():
    config = _default_config()

    guarded = LoopRunner._regression_metric_names(config, {}, {}, {})

    assert guarded == {"accuracy"}


def test_explicit_tolerance_or_hard_constraint_guards_a_cost_metric():
    config = _default_config()
    config.metrics[1].is_hard_constraint = True
    config.metrics[1].threshold = 500.0

    guarded = LoopRunner._regression_metric_names(
        config,
        {},
        {"token_efficiency": 0.25},
        {},
    )

    assert guarded == {"accuracy", "latency", "token_efficiency"}


def test_unknown_regression_metric_is_rejected():
    with pytest.raises(ValueError, match="unknown metrics"):
        LoopRunner._regression_metric_names(
            _default_config(),
            {"regression_metrics": ["hallucinated_metric"]},
            {},
            {},
        )


def test_token_metric_requires_adapter_usage_capability():
    valid, error = LoopRunner._ensure_metric_capabilities(
        CapabilityAdapter(latency=True, usage=False),
        _default_config(),
        {},
    )

    assert valid is False
    assert "token usage" in error
