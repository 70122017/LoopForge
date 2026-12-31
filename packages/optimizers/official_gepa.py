"""Single-proposal GEPA with async LoopForge execution and training-only feedback."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field

from packages.loop_core.budget import gepa_round_targets
from packages.optimizers import load_gepa
from packages.optimizers.reflection import add_contrasts

COMPONENT = "system_prompt"
BATCH_PROTOCOL = "independent_epoch_v1"


@dataclass
class Attempt:
    number: int
    parent: int = 0
    proposal: str | None = None
    accepted_index: int | None = None
    reason: str = "no_proposal"
    training_ids: list[int] = field(default_factory=list)
    contrasts: list[dict] = field(default_factory=list)
    reflection_usage: dict | None = None
    development_feedback: dict = field(default_factory=dict)


class _Events:
    """GEPA callbacks only update local state. Never access the SQL session here."""

    def __init__(self):
        self.attempts: list[Attempt] = []

    def on_iteration_start(self, event):
        self.attempts.append(Attempt(len(self.attempts) + 1))

    def on_candidate_selected(self, event):
        self.attempts[-1].parent = event["candidate_idx"]

    def on_evaluation_skipped(self, event):
        self.attempts[-1].reason = event["reason"]

    def on_proposal_end(self, event):
        self.attempts[-1].proposal = event["new_instructions"][COMPONENT]

    def on_candidate_rejected(self, event):
        self.attempts[-1].reason = event["reason"]

    def on_candidate_accepted(self, event):
        attempt = self.attempts[-1]
        attempt.accepted_index = event["new_candidate_idx"]
        attempt.reason = "accepted_into_pool"


class _QuietLogger:
    def log(self, _message):
        # The upstream logger can include full prompts, examples and raw exceptions.
        pass


class _Adapter:
    propose_new_texts = None

    def __init__(self, events, train, validation, evaluate, goal, reflection="standard"):
        self.events = events
        self.train = train
        self.validation = set(validation)
        if self.validation.intersection(train):
            raise ValueError("GEPA training and validation overlap")
        self.evaluate_batch = evaluate
        self.goal = goal
        self.reflection = reflection
        self.captured = None
        self.feedback_error = None
        self.metric_calls = 0

    def evaluate(self, batch, candidate, capture_traces=False):
        from gepa.core.adapter import EvaluationBatch

        ids = list(batch)
        attempt = self.events.attempts[-1] if self.events.attempts else None
        training = bool(ids) and set(ids) <= self.train.keys()
        if not training and (set(ids) != self.validation or len(ids) != len(self.validation)):
            raise ValueError("GEPA attempted a mixed, incomplete or unauthorized validation batch")
        if training and capture_traces:
            attempt.training_ids = ids
        outputs, scores = self.evaluate_batch(attempt, candidate[COMPONENT], ids, training)
        self.metric_calls += len(ids)
        result = EvaluationBatch(
            outputs=outputs,
            scores=scores,
            trajectories=ids if training and capture_traces else None,
        )
        if training and capture_traces:
            self.captured = (attempt, candidate[COMPONENT], result)
        return result

    def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
        # GEPA can swallow dataset construction errors and skip the proposal.
        # Retain the cause and stop the entire run before another LM request.
        try:
            return self._feedback(candidate, eval_batch, components_to_update)
        except Exception as exc:
            self.feedback_error = exc
            raise

    def _feedback(self, candidate, eval_batch, components_to_update):
        if self.captured is None:
            raise ValueError("No parent training batch available for reflection")
        attempt, parent, captured = self.captured
        self.captured = None
        if (
            attempt is not self.events.attempts[-1]
            or parent != candidate[COMPONENT]
            or captured is not eval_batch
        ):
            raise ValueError("Reflection must use the current parent training batch")
        rows = []
        if attempt.development_feedback and set(attempt.development_feedback) != set(
            eval_batch.trajectories
        ):
            raise ValueError("misaligned GEPA development feedback")
        for ident, answer, score in zip(
            eval_batch.trajectories, eval_batch.outputs, eval_batch.scores, strict=True
        ):
            if ident not in self.train:
                raise ValueError("Only training cases may be used for reflection")
            question, reference = self.train[ident]
            rows.append(
                {
                    "Inputs": question,
                    "Generated Outputs": answer,
                    "Feedback": {
                        "goal": self.goal,
                        "score": score,
                        "reference": reference,
                        "guidance": "Generalize the rule. Never copy examples or answers into the prompt.",
                    },
                }
            )
            if attempt.development_feedback.get(ident):
                rows[-1]["Feedback"]["development_progress"] = attempt.development_feedback[ident]
        if self.reflection == "contrastive":
            attempt.contrasts = add_contrasts(rows, attempt.training_ids)
        return {name: rows for name in components_to_update}


async def search(
    *,
    prompt,
    train,
    validation,
    evaluate,
    reflect,
    plan,
    budget,
    seed,
    goal,
    full_batch=False,
    parent_cached=None,
):
    """Keep GEPA synchronous in a worker, and all DB/client I/O on the owner loop."""
    gepa = load_gepa()
    from gepa.strategies.batch_sampler import EpochShuffledBatchSampler

    loop = asyncio.get_running_loop()
    events = _Events()
    # Keep the original website and replay protocol. The unified comparison
    # opts in to a full epoch per round, including the matching budget check.
    batch_size = len(train) if full_batch else min(3, len(train))
    budget.require_batch(targets=len(validation))
    stop_reason = None
    reflection_error = None

    def on_owner(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    adapter = _Adapter(
        events,
        train,
        validation,
        lambda *args: on_owner(evaluate(*args)),
        goal,
        plan.reflection,
    )

    def reflect_once(messages):
        # Upstream retries a failed batch per item and may treat a second
        # exception as a skipped proposal. Never silently spend a second call.
        nonlocal reflection_error
        if reflection_error is not None:
            raise reflection_error
        try:
            return on_owner(reflect(messages, events.attempts[-1]))
        except Exception as exc:
            reflection_error = exc
            raise

    def stop(state):
        nonlocal stop_reason
        if reflection_error is not None or adapter.feedback_error is not None:
            return True
        if len(events.attempts) >= budget.config.max_rounds:
            stop_reason = "max_rounds"
        else:
            # Upstream chooses the parent *after* this callback. Only deduct a
            # full batch if every possible choice will reuse its observations.
            targets = gepa_round_targets(batch_size, len(validation), parent_cached=False)
            stop_reason = budget.batch_limit(targets, 1)
            if (
                stop_reason == "max_target_calls"
                and full_batch
                and parent_cached is not None
                and all(parent_cached(c[COMPONENT]) for c in state.program_candidates)
            ):
                targets = gepa_round_targets(batch_size, len(validation), parent_cached=True)
                stop_reason = budget.batch_limit(targets, 1)
        return stop_reason is not None

    result = await asyncio.to_thread(
        gepa.optimize,
        seed_candidate={COMPONENT: prompt},
        trainset=list(train),
        valset=list(validation),
        adapter=adapter,
        reflection_lm=reflect_once,
        candidate_selection_strategy=plan.selection,
        frontier_type="instance",
        # Upstream's default shares an RNG with Pareto selection. A random parent
        # draw must not change which examples the next iteration will see.
        batch_sampler=EpochShuffledBatchSampler(minibatch_size=batch_size, rng=random.Random(seed)),
        use_merge=False,
        stop_callbacks=stop,
        callbacks=[events],
        seed=seed,
        logger=_QuietLogger(),
        track_best_outputs=False,
        raise_on_exception=True,
    )
    if adapter.feedback_error is not None:
        raise adapter.feedback_error
    if reflection_error is not None:
        raise reflection_error
    if result.total_metric_calls != adapter.metric_calls:
        raise RuntimeError("GEPA and LoopForge evaluation counts differ")
    if stop_reason is None:
        raise RuntimeError("GEPA ended without an explicit stop condition")
    return result, events.attempts, stop_reason
