"""Focused tests for run and per-round budget enforcement."""

import pytest

from packages.loop_core.budget import BudgetConfig, BudgetTracker


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_time_budget_uses_injected_monotonic_clock_without_sleep():
    clock = FakeClock()
    tracker = BudgetTracker(
        BudgetConfig(max_rounds=3, max_seconds=10),
        clock=clock,
    )

    clock.advance(9.5)
    assert not tracker.is_exhausted()
    assert tracker.remaining()["seconds"] == pytest.approx(0.5)

    clock.advance(0.5)
    assert tracker.is_seconds_exhausted()
    assert tracker.is_exhausted()
    assert tracker.reason == BudgetTracker.TIME_LIMIT
    assert tracker.remaining()["seconds"] == 0.0


def test_candidate_limit_is_per_round_not_run_exhaustion():
    clock = FakeClock()
    tracker = BudgetTracker(
        BudgetConfig(max_rounds=2, max_candidates_per_round=2),
        clock=clock,
    )

    tracker.record_candidate(2)
    assert tracker.candidate_limit_reached()
    assert not tracker.can_generate_candidate()
    assert not tracker.is_exhausted()
    assert tracker.reason is None

    tracker.start_round()
    assert tracker.can_generate_candidate()
    assert tracker.remaining()["candidates_this_round"] == 2.0


def test_round_and_token_limits_report_deterministic_reasons():
    tracker = BudgetTracker(
        BudgetConfig(max_rounds=2, max_tokens=100),
        clock=FakeClock(),
    )

    tracker.record_tokens(100)
    assert tracker.reason == BudgetTracker.TOKEN_LIMIT

    tracker.record_round(2)
    # The documented priority makes the stop reason deterministic when
    # multiple limits are reached at the same boundary.
    assert tracker.reason == BudgetTracker.ROUND_LIMIT
    assert tracker.resource_exhaustion_reason() == BudgetTracker.TOKEN_LIMIT
    assert tracker.is_resource_exhausted()
    assert tracker.snapshot()["remaining"]["tokens"] == 0.0


def test_round_limit_does_not_block_post_round_reporting_budget():
    tracker = BudgetTracker(BudgetConfig(max_rounds=1), clock=FakeClock())

    tracker.record_round()

    assert tracker.is_exhausted()
    assert tracker.reason == BudgetTracker.ROUND_LIMIT
    assert not tracker.is_resource_exhausted()
    assert tracker.resource_exhaustion_reason() is None


def test_restore_preserves_usage_but_excludes_time_spent_paused():
    clock = FakeClock()
    tracker = BudgetTracker(
        BudgetConfig(max_rounds=4, max_tokens=1000, max_seconds=30),
        clock=clock,
    )
    tracker.restore(
        {
            "rounds_used": 1,
            "tokens_used": 250,
            "seconds_elapsed": 8.0,
            "candidates_this_round": 2,
        }
    )

    assert tracker.state.rounds_used == 1
    assert tracker.state.tokens_used == 250
    assert tracker.elapsed_seconds == pytest.approx(8.0)
    clock.advance(3.0)
    assert tracker.elapsed_seconds == pytest.approx(11.0)
    assert tracker.remaining()["seconds"] == pytest.approx(19.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_rounds": 0},
        {"max_candidates_per_round": 0},
        {"max_tokens": 0},
        {"max_seconds": 0},
    ],
)
def test_invalid_limits_are_rejected(kwargs):
    with pytest.raises(ValueError):
        BudgetConfig(**kwargs)


def test_negative_consumption_is_rejected():
    tracker = BudgetTracker(BudgetConfig(), clock=FakeClock())

    with pytest.raises(ValueError):
        tracker.record_tokens(-1)
    with pytest.raises(ValueError):
        tracker.record_round(-1)
    with pytest.raises(ValueError):
        tracker.record_candidate(-1)
