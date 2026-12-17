"""Loop Orchestrator state machine and execution controller.

Drives the multi-round optimization loop:
  Baseline → Evaluate → Failure Analysis → Reflect → Mutate → Candidate Eval
  → Pareto Select → Regression → Repeat or Stop
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class LoopPhase(Enum):
    CREATED = "created"
    VALIDATING = "validating"
    BASELINE = "baseline"
    EVALUATING = "evaluating"
    FAILURE_ANALYSIS = "failure_analysis"
    REFLECTING = "reflecting"
    MUTATING = "mutating"
    CANDIDATE_EVALUATION = "candidate_evaluation"
    PARETO_SELECTION = "pareto_selection"
    REGRESSION = "regression"
    REPORTING = "reporting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


# Phase transition order (normal flow)
PHASE_ORDER: list[LoopPhase] = [
    LoopPhase.VALIDATING,
    LoopPhase.BASELINE,
    LoopPhase.EVALUATING,
    LoopPhase.FAILURE_ANALYSIS,
    LoopPhase.REFLECTING,
    LoopPhase.MUTATING,
    LoopPhase.CANDIDATE_EVALUATION,
    LoopPhase.PARETO_SELECTION,
    LoopPhase.REGRESSION,
]


@dataclass
class LoopContext:
    """Carries all mutable state for a single optimization run."""

    run_id: int
    max_rounds: int = 6
    current_round: int = 0
    phase: LoopPhase = LoopPhase.CREATED

    # Budget
    tokens_consumed: int = 0
    max_tokens: int | None = None
    max_seconds: int | None = None

    # Candidate pool
    baseline_candidate_id: int | None = None
    active_candidates: list[int] = field(default_factory=list)
    pareto_front: list[int] = field(default_factory=list)
    eliminated_candidates: list[int] = field(default_factory=list)

    # Stop control
    stop_reason: str | None = None
    rounds_without_improvement: int = 0
    max_rounds_without_improvement: int = 3
    best_score: float = 0.0

    # Extra metadata
    metadata: dict[str, Any] = field(default_factory=dict)


class StopReason:
    MAX_ROUNDS = "max_rounds_reached"
    NO_IMPROVEMENT = "no_improvement"
    TARGET_ACHIEVED = "target_achieved"
    BUDGET_EXHAUSTED = "budget_exhausted"
    REGRESSION_FAILED = "regression_failed"
    USER_PAUSED = "user_paused"
    ERROR = "error"


class LoopOrchestrator:
    """Orchestrates a strategy-agnostic reflective optimization loop.

    Designed to be strategy-agnostic — the actual reflection, mutation, and
    selection logic is injected via the OptimizerStrategy interface.
    """

    def __init__(self, strategy: "OptimizerStrategy"):
        self.strategy = strategy

    def should_continue(self, ctx: LoopContext) -> bool:
        """Check whether the loop should continue to the next round."""
        if ctx.stop_reason is not None:
            return False
        if ctx.current_round >= ctx.max_rounds:
            ctx.stop_reason = StopReason.MAX_ROUNDS
            return False
        if ctx.rounds_without_improvement >= ctx.max_rounds_without_improvement:
            ctx.stop_reason = StopReason.NO_IMPROVEMENT
            return False
        if ctx.max_tokens and ctx.tokens_consumed >= ctx.max_tokens:
            ctx.stop_reason = StopReason.BUDGET_EXHAUSTED
            return False
        return True

    def next_phase(self, ctx: LoopContext) -> LoopPhase:
        """Determine the next phase in the loop."""
        if ctx.phase == LoopPhase.CREATED:
            return LoopPhase.VALIDATING
        if ctx.phase in PHASE_ORDER:
            idx = PHASE_ORDER.index(ctx.phase)
            if idx + 1 >= len(PHASE_ORDER):
                # Completed a full round — check continue or stop
                if self.should_continue(ctx):
                    ctx.current_round += 1
                    return LoopPhase.FAILURE_ANALYSIS  # restart from analysis
                return LoopPhase.REPORTING
            return PHASE_ORDER[idx + 1]
        return LoopPhase.COMPLETED

    def advance(self, ctx: LoopContext) -> LoopPhase:
        """Advance the loop to the next phase."""
        ctx.phase = self.next_phase(ctx)
        return ctx.phase

    async def execute_run(self, ctx: LoopContext) -> LoopContext:
        """Execute the full optimization loop. Returns the final context."""
        ctx.phase = LoopPhase.VALIDATING

        while ctx.phase not in (LoopPhase.COMPLETED, LoopPhase.FAILED, LoopPhase.REPORTING):
            await self._execute_phase(ctx)
            if ctx.phase == LoopPhase.REPORTING:
                break
            self.advance(ctx)

        # Final reporting phase
        await self._execute_phase(ctx)
        ctx.phase = LoopPhase.COMPLETED
        return ctx

    async def _execute_phase(self, ctx: LoopContext):
        """Dispatch the current phase to the strategy."""
        phase_handlers: dict[LoopPhase, Callable] = {
            LoopPhase.VALIDATING: self.strategy.validate,
            LoopPhase.BASELINE: self.strategy.run_baseline,
            LoopPhase.EVALUATING: self.strategy.evaluate,
            LoopPhase.FAILURE_ANALYSIS: self.strategy.analyze_failures,
            LoopPhase.REFLECTING: self.strategy.reflect,
            LoopPhase.MUTATING: self.strategy.mutate,
            LoopPhase.CANDIDATE_EVALUATION: self.strategy.evaluate_candidates,
            LoopPhase.PARETO_SELECTION: self.strategy.pareto_select,
            LoopPhase.REGRESSION: self.strategy.regression_test,
            LoopPhase.REPORTING: self.strategy.generate_report,
        }

        handler = phase_handlers.get(ctx.phase)
        if handler:
            await handler(ctx)


class OptimizerStrategy:
    """Abstract interface for optimization strategies.

    The MVP uses a naive reflective strategy; the interface allows future algorithms
    (genetic, RL, etc.) to plug into the same Loop orchestrator.
    """

    async def validate(self, ctx: LoopContext):
        raise NotImplementedError

    async def run_baseline(self, ctx: LoopContext):
        raise NotImplementedError

    async def evaluate(self, ctx: LoopContext):
        raise NotImplementedError

    async def analyze_failures(self, ctx: LoopContext):
        raise NotImplementedError

    async def reflect(self, ctx: LoopContext):
        raise NotImplementedError

    async def mutate(self, ctx: LoopContext):
        raise NotImplementedError

    async def evaluate_candidates(self, ctx: LoopContext):
        raise NotImplementedError

    async def pareto_select(self, ctx: LoopContext):
        raise NotImplementedError

    async def regression_test(self, ctx: LoopContext):
        raise NotImplementedError

    async def generate_report(self, ctx: LoopContext):
        raise NotImplementedError
