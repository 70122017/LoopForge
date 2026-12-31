"""Budget tracking and enforcement for optimization runs.

The tracker deliberately keeps *run* exhaustion (rounds, tokens and wall
clock time) separate from the per-round candidate limit.  Hitting the latter
only prevents another candidate from being generated in the current round;
``start_round`` makes capacity available again.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field


class ResourceBudgetExhausted(Exception):
    """Control signal distinct from adapter/network exceptions."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Resource budget exhausted: {reason}")


def paired_acceptance_calls(case_count: int) -> int:
    """One baseline and one frozen winner on the same independent cases."""
    return 2 * case_count


def gepa_round_targets(batch_size: int, validation: int, *, parent_cached: bool) -> int:
    """Reserve a new proposal and validation, plus any uncached parent batch."""
    return (1 if parent_cached else 2) * batch_size + validation


@dataclass
class BudgetConfig:
    max_rounds: int = 6
    max_tokens: int | None = None
    max_seconds: int | None = None
    max_candidates_per_round: int = 8
    max_target_calls: int | None = None
    max_optimizer_calls: int | None = None

    def __post_init__(self) -> None:
        if self.max_rounds <= 0:
            raise ValueError("max_rounds must be greater than zero")
        if self.max_candidates_per_round <= 0:
            raise ValueError("max_candidates_per_round must be greater than zero")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be greater than zero when configured")
        if self.max_seconds is not None and self.max_seconds <= 0:
            raise ValueError("max_seconds must be greater than zero when configured")


@dataclass
class BudgetState:
    rounds_used: int = 0
    tokens_used: int = 0
    seconds_elapsed: float = 0.0
    candidates_generated: int = 0
    calls: dict[str, int] = field(default_factory=dict)
    retries: int = 0


class BudgetTracker:
    """Tracks and enforces resource budgets during optimization."""

    ROUND_LIMIT = "max_rounds"
    TOKEN_LIMIT = "max_tokens"
    TIME_LIMIT = "max_seconds"
    CANDIDATE_LIMIT = "max_candidates_per_round"

    def __init__(
        self,
        config: BudgetConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.state = BudgetState()
        self._reserved_targets = 0
        self._clock = clock
        self._started_at = clock()

    def _refresh_elapsed(self) -> float:
        """Refresh and return monotonic elapsed wall-clock time.

        ``max(0, ...)`` protects snapshots from a badly behaved injected test
        clock without ever allowing the consumed time to move backwards.
        """
        observed = max(0.0, float(self._clock() - self._started_at))
        self.state.seconds_elapsed = max(self.state.seconds_elapsed, observed)
        return self.state.seconds_elapsed

    @property
    def elapsed_seconds(self) -> float:
        return self._refresh_elapsed()

    def record_tokens(self, count: int):
        if count < 0:
            raise ValueError("token count cannot be negative")
        self.state.tokens_used += count

    def remaining_tokens(self) -> int | None:
        limit = self.config.max_tokens
        return None if limit is None else max(0, limit - self.state.tokens_used)

    @property
    def token_overrun(self) -> int:
        limit = self.config.max_tokens
        return 0 if limit is None else max(0, self.state.tokens_used - limit)

    def require_token_fit(self) -> None:
        """Check a charged response, including the final one. Exact fits are valid."""
        if self.token_overrun:
            raise ResourceBudgetExhausted(self.TOKEN_LIMIT)

    def reserve_targets(self, count: int) -> None:
        """Keep capacity for a later phase without billing any unmade calls."""
        if count < 0:
            raise ValueError("negative target reservation")
        self._reserved_targets = count

    def batch_limit(self, targets: int = 0, optimizer: int = 0) -> str | None:
        """Check the whole next batch, including attempts already spent on retries."""
        calls = self.state.calls
        used_targets = calls.get("target", 0)
        if (
            self.config.max_target_calls is not None
            and used_targets + targets + self._reserved_targets > self.config.max_target_calls
        ):
            return "max_target_calls"
        used_optimizer = sum(calls.values()) - used_targets
        if (
            self.config.max_optimizer_calls is not None
            and used_optimizer + optimizer > self.config.max_optimizer_calls
        ):
            return "max_optimizer_calls"
        return self.resource_exhaustion_reason()

    def require_batch(self, targets: int = 0, optimizer: int = 0):
        reason = self.batch_limit(targets, optimizer)
        if reason:
            raise ResourceBudgetExhausted(reason)

    def record_call(self, role: str, *, retry: bool = False):
        self.require_batch(targets=int(role == "target"), optimizer=int(role != "target"))
        self.state.calls[role] = self.state.calls.get(role, 0) + 1
        if retry:
            self.state.retries += 1

    def record_round(self, count: int = 1):
        if count < 0:
            raise ValueError("round count cannot be negative")
        self.state.rounds_used += count

    def record_candidate(self, count: int = 1):
        if count < 0:
            raise ValueError("candidate count cannot be negative")
        self.state.candidates_generated += count

    def start_round(self):
        """Reset the per-round candidate counter at the start of a new round."""
        self.state.candidates_generated = 0

    def is_rounds_exhausted(self) -> bool:
        return self.state.rounds_used >= self.config.max_rounds

    def is_tokens_exhausted(self) -> bool:
        if self.config.max_tokens is None:
            return False
        return self.state.tokens_used >= self.config.max_tokens

    def is_seconds_exhausted(self) -> bool:
        if self.config.max_seconds is None:
            return False
        return self.elapsed_seconds >= self.config.max_seconds

    def is_exhausted(self) -> bool:
        return self.exhaustion_reason() is not None

    def is_resource_exhausted(self) -> bool:
        """Return whether token or wall-clock capacity is exhausted.

        Round exhaustion intentionally does not block final reporting or a
        held-out evaluation after the last optimization round.
        """
        return self.resource_exhaustion_reason() is not None

    def resource_exhaustion_reason(self) -> str | None:
        if self.is_tokens_exhausted():
            return self.TOKEN_LIMIT
        if self.is_seconds_exhausted():
            return self.TIME_LIMIT
        return None

    def exhaustion_reason(self) -> str | None:
        """Return the first exhausted run-level budget, if any."""
        # A real overrun must remain visible even after the final training round.
        if self.token_overrun:
            return self.TOKEN_LIMIT
        if self.is_rounds_exhausted():
            return self.ROUND_LIMIT
        if self.is_tokens_exhausted():
            return self.TOKEN_LIMIT
        if self.is_seconds_exhausted():
            return self.TIME_LIMIT
        return None

    @property
    def reason(self) -> str | None:
        """Compatibility-friendly property for status/reporting code."""
        return self.exhaustion_reason()

    def can_generate_candidate(self) -> bool:
        return (
            not self.is_exhausted()
            and self.state.candidates_generated < self.config.max_candidates_per_round
        )

    def candidate_limit_reached(self) -> bool:
        return self.state.candidates_generated >= self.config.max_candidates_per_round

    def remaining(self) -> dict[str, float | None]:
        """Return remaining capacity using ``None`` for unlimited budgets."""
        elapsed = self.elapsed_seconds
        return {
            "rounds": float(max(0, self.config.max_rounds - self.state.rounds_used)),
            "tokens": self.remaining_tokens(),
            "seconds": (
                None
                if self.config.max_seconds is None
                else max(0.0, float(self.config.max_seconds) - elapsed)
            ),
            "candidates_this_round": float(
                max(
                    0,
                    self.config.max_candidates_per_round - self.state.candidates_generated,
                )
            ),
        }

    def snapshot(self) -> dict:
        """Return a serializable status snapshot for checkpoints and reports."""
        self._refresh_elapsed()
        return {
            "calls": dict(self.state.calls),
            "retries_included": self.state.retries,
            "max_target_calls": self.config.max_target_calls,
            "max_optimizer_calls": self.config.max_optimizer_calls,
            "rounds_used": self.state.rounds_used,
            "max_tokens": self.config.max_tokens,
            "tokens_used": self.state.tokens_used,
            "token_overrun": self.token_overrun,
            "seconds_elapsed": self.state.seconds_elapsed,
            "candidates_this_round": self.state.candidates_generated,
            "remaining": self.remaining(),
            "exhaustion_reason": self.exhaustion_reason(),
            "candidate_limit_reached": self.candidate_limit_reached(),
        }

    def restore(self, snapshot: dict) -> None:
        """Restore cumulative usage from a durable checkpoint.

        Paused wall-clock time must not consume the run budget.  Re-basing the
        monotonic start point preserves the elapsed time recorded before the
        pause while counting only work performed after resume.
        """

        rounds_used = int(snapshot.get("rounds_used", 0))
        tokens_used = int(snapshot.get("tokens_used", 0))
        seconds_elapsed = float(snapshot.get("seconds_elapsed", 0.0))
        candidates_generated = int(snapshot.get("candidates_this_round", 0))
        if min(rounds_used, tokens_used, candidates_generated) < 0:
            raise ValueError("checkpoint budget counters cannot be negative")
        if seconds_elapsed < 0:
            raise ValueError("checkpoint elapsed time cannot be negative")

        self.state.rounds_used = rounds_used
        self.state.tokens_used = tokens_used
        self.state.seconds_elapsed = seconds_elapsed
        self.state.candidates_generated = candidates_generated
        self.state.calls = dict(snapshot.get("calls", {}))
        self.state.retries = int(snapshot.get("retries_included", 0))
        self._started_at = self._clock() - seconds_elapsed
