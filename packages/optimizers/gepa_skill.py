"""Complete-skill search via GEPA 0.1.4. No provider, DB, site or SkillOpt imports.

Callers supply local answer(skill, question) and rewrite(gepa_prompt) functions.
The latter returns the entire replacement Markdown document, without an outer fence.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from typing import Literal

from packages.evaluation.comparison import (
    Candidate,
    Case,
    Plan,
    Review,
    TrialKey,
    fingerprint,
    review,
    score_text,
)
from packages.evaluation.graders import Grader
from packages.loop_core.budget import BudgetConfig, BudgetTracker
from packages.optimizers import GEPA_VERSION, load_gepa


@dataclass(frozen=True)
class Example:
    id: str
    family: str
    partition: Literal["development", "validation"]
    question: str
    expected: str


@dataclass(frozen=True)
class Draft:
    id: str
    body: str
    parent: str | None
    round: int

    def candidate(self, business):
        return Candidate(
            self.id, {business: sha256(self.body.encode()).hexdigest()}, self.parent, self.round
        )


@dataclass
class Round:
    number: int
    parent: str
    prompts: list[str] = field(default_factory=list)
    proposals: list[str] = field(default_factory=list)
    decisions: dict[str, str] = field(default_factory=dict)
    development: Review | None = None


@dataclass
class SearchResult:
    drafts: dict[str, Draft]
    rounds: list[Round]
    validation: Review
    pool: list[str]
    best_id: str
    calls: dict[str, int]
    stop: str

    def report(self):
        def scores(checked):
            return {
                "plan": asdict(checked.plan),
                **checked.summary(),
                "observations": [asdict(row) for row in checked.observations],
            }

        return {
            "mode": "offline",
            "gepa": GEPA_VERSION,
            "stop": self.stop,
            "calls": self.calls,
            "micro_cny": 0,
            "pool": self.pool,
            "best_id": self.best_id,
            "drafts": {k: asdict(v) for k, v in self.drafts.items()},
            "rounds": [
                {
                    "number": r.number,
                    "parent": r.parent,
                    "proposals": r.proposals,
                    "prompt_sha256": r.prompts,
                    "decisions": r.decisions,
                    "development": scores(r.development),
                }
                for r in self.rounds
            ],
            "validation": scores(self.validation),
        }


def _check(ok, message):
    if not ok:
        raise ValueError(message)


class _Session:
    """Translate official events and batch requests into P0 observations, never select a winner."""

    def __init__(self, business, skill, examples, grader, answer, rewrite, width, budget, seed):
        self.business = business
        self.grader = grader
        self.answer = answer
        self.rewrite = rewrite
        self.width = width
        self.budget = budget
        self.examples = {e.id: e for e in examples}
        _check(len(self.examples) == len(examples), "duplicate example ID")
        self.dev, self.val = [], []
        self.cases = {}
        partitions = {}
        for e in examples:
            _check(e.partition in ("development", "validation"), "unsupported split")
            _check(
                e.question.strip()
                and partitions.setdefault(e.question.strip(), e.partition) == e.partition,
                "missing question or cross-split duplicate",
            )
            grader.reference(e.expected)
            (self.dev if e.partition == "development" else self.val).append(e.id)
            self.cases[e.id] = Case(
                business,
                e.partition,
                e.id,
                e.family,
                fingerprint(e.question),
                fingerprint(e.expected),
                fingerprint(grader.model_dump()),
            )
        _check(self.dev and self.val, "both splits required")
        self.context = {
            "model": "offline",
            "tools": [],
            "permissions": [],
            "micro_cny": 0,
            "requests": budget.config.max_target_calls + budget.config.max_optimizer_calls,
            "budget": asdict(budget.config),
            "width": width,
            "rng_seed": seed,
            "gepa": GEPA_VERSION,
        }
        self.batch_size = len(self.dev)
        self.drafts = {"seed": Draft("seed", skill, None, 0)}
        self.plan([*self.dev, *self.val], ["seed"])  # Check family isolation before any calls.
        self.pool = ["seed"]
        self.rounds = []
        self.validation = []
        self.pending = ["seed"]
        self.failure = None
        self.stop_reason = None

    def plan(self, ids, names):
        # A parent can be sampled again. Its old answers must not satisfy a new round.
        context = self.context
        if self.cases[ids[0]].partition == "development":
            context = {**context, "development_round": self.budget.state.rounds_used}
        return Plan(
            tuple(self.cases[i] for i in ids),
            tuple(self.drafts[n].candidate(self.business) for n in names),
            1,
            context,
        )

    def stop(self, state):
        if self.failure is not None:
            raise self.failure
        if self.rounds:
            r = self.rounds[-1]
            _check(
                r.development is not None and len(r.decisions) == self.width and not self.pending,
                "incomplete GEPA iteration",
            )
        # One common development batch per round. GEPA evaluates the shared parent once.
        needed = (self.width + 1) * self.batch_size + self.width * len(self.val)
        self.stop_reason = self.budget.exhaustion_reason() or self.budget.batch_limit(
            needed, self.width
        )
        return self.stop_reason is not None

    def on_iteration_start(self, event):
        self.budget.start_round()
        self.budget.record_round()
        self.parents = []
        self.children = []
        self.parent_scores = None

    def on_candidate_selected(self, event):
        self.parents.append(self.pool[event["candidate_idx"]])

    def on_proposal_end(self, event):
        self.children.append(event["new_instructions"]["current_candidate"])

    def reflect(self, prompt):
        # GEPA can retry a failed batch per item. Do not call a failing transport twice.
        if self.failure is not None:
            raise self.failure
        try:
            r = self.rounds[-1]
            digest = sha256(prompt.encode()).hexdigest()
            _check(
                len(r.prompts) < self.width and (not r.prompts or digest == r.prompts[0]),
                "unexpected or inconsistent reflection evidence",
            )
            self.budget.record_call("optimizer")
            r.prompts.append(digest)
            body = self.rewrite(prompt)
            _check(isinstance(body, str) and body.strip(), "empty skill proposal")
            return "```\n" + body + "\n```"
        except Exception as exc:
            self.failure = exc
            raise

    def development_ids(self):
        return self.dev

    def answers(self, pairs):
        for body, k in pairs:
            yield self.answer(body, self.examples[k].question), {"calls": 1, "micro_cny": 0}

    def batch(self, pairs):
        """Public batch_evaluator. GEPA passes only (whole text, opaque example ID)."""
        if self.failure is not None:
            raise self.failure
        _check(bool(pairs), "empty GEPA batch")
        validation = pairs[0][1] in self.val
        if validation:
            names = self.pending
            ids = self.val
        elif self.parent_scores is None:
            _check(
                len(self.parents) == self.width and len(set(self.parents)) == 1, "parent mismatch"
            )
            names = [self.parents[0]]
            ids = [k for _, k in pairs]
            _check(sorted(ids) == sorted(self.development_ids()), "incomplete parent batch")
            self.order = ids
            self.rounds.append(Round(self.budget.state.rounds_used, names[0]))
        else:
            r = self.rounds[-1]
            _check(len(r.prompts) == len(self.children) == self.width, "incomplete proposal batch")
            ids = self.order
            for slot, body in enumerate(self.children):
                uid = f"{r.number}-{slot}"  # Verified against upstream proposal_id in select().
                _check(body.strip() and uid not in self.drafts, "invalid proposal identity")
                self.drafts[uid] = Draft(uid, body, r.parent, r.number)
                r.proposals.append(uid)
                self.budget.record_candidate()
            names = r.proposals

        _check(
            pairs == [(self.drafts[n].body, k) for n in names for k in ids],
            "wrong body, split, or incomplete GEPA batch",
        )
        plan = self.plan(ids, names)
        contracts = dict(plan.expected())
        self.budget.require_batch(targets=len(pairs))
        rows = []
        results = []
        answers = iter(self.answers(pairs))
        for name in names:
            for k in ids:
                e = self.examples[k]
                key = TrialKey(self.business, e.partition, k, 1, name)
                self.budget.record_call("target")
                answer, usage = next(answers)
                _check(isinstance(answer, str), "missing offline answer")
                row = score_text(
                    key,
                    contracts[key],
                    self.grader,
                    answer,
                    e.expected,
                    usage=usage,
                )
                rows.append(row)
                # No validation answer, reference or field detail crosses this boundary.
                info = (
                    {}
                    if validation
                    else {
                        "question": e.question,
                        "answer": answer,
                        "reference": e.expected,
                        "verdict": row.reason,
                        "fields": row.fields,
                    }
                )
                results.append((float(row.passed), info))
        _check(next(answers, None) is None, "extra answers")
        if validation:
            self.validation.extend(rows)
            self.pool.extend(n for n in names if n != "seed")
            self.pending = []
        elif self.parent_scores is None:
            self.parent_scores = rows
        else:
            r.development = review(
                self.plan(self.development_ids(), [r.parent, *names]), self.parent_scores + rows
            )
            _check(not r.development.issues, "incomplete development scores")
        return results

    def observe_selection(self, proposals, selected):
        """Record the upstream selection and its within-iteration identical-body coalescing."""
        r = self.rounds[-1]
        _check(
            [p.metadata["proposal_id"] for p in proposals] == r.proposals, "proposal IDs changed"
        )
        selected_ids = {id(p) for p in selected}
        owners = {}
        for p, uid in zip(proposals, r.proposals, strict=True):
            draft = self.drafts[uid]
            _check(
                p.candidate["current_candidate"] == draft.body
                and p.parent_program_ids == [self.pool.index(r.parent)]
                and [self.dev[i] for i in p.subsample_indices] == self.order,
                "proposal evidence mismatch",
            )
            if id(p) not in selected_ids:
                r.decisions[uid] = "rejected"
            elif draft.body in owners:
                r.decisions[uid] = "duplicate:" + owners[draft.body]
            else:
                owners[draft.body] = uid
                r.decisions[uid] = "selected"
        self.pending = list(owners.values())

    def finish(self, result):
        if self.failure is not None:
            raise self.failure
        _check(
            self.stop_reason and len(self.rounds) == self.budget.state.rounds_used, "premature stop"
        )
        checked = review(self.plan(self.val, self.pool), self.validation)
        _check(
            not checked.issues and len(self.pool) == len(result.candidates),
            "pool coverage mismatch",
        )
        for idx, uid in enumerate(self.pool):
            draft = self.drafts[uid]
            parent = self.pool.index(draft.parent) if draft.parent else None
            observed = {
                i: float(checked.valid[TrialKey(self.business, "validation", k, 1, uid)].passed)
                for i, k in enumerate(self.val)
            }
            _check(
                result.parents[idx] == [parent]
                and result.candidates[idx]["current_candidate"] == draft.body
                and observed == result.val_subscores[idx],
                "GEPA lineage or score mismatch",
            )
        calls = dict(self.budget.state.calls)
        scored = len(checked.valid) + sum(len(r.development.valid) for r in self.rounds)
        _check(
            result.total_metric_calls == calls["target"] == scored
            and calls.get("optimizer", 0) == len(self.drafts) - 1,
            "GEPA call count mismatch",
        )
        return SearchResult(
            self.drafts,
            self.rounds,
            checked,
            self.pool,
            self.pool[result.best_idx],
            calls,
            self.stop_reason,
        )


def run_offline(
    *,
    business: str,
    skill: str,
    examples: Sequence[Example],
    grader: Grader,
    answer: Callable[[str, str], str],
    rewrite: Callable[[str], str],
    width: int,
    rounds: int,
    max_targets: int,
    max_rewrites: int,
    seed: int = 0,
) -> SearchResult:
    """Run with injected local fixtures only. Limits count individual answers and rewrites."""
    _check(skill.strip() and grader.kind != "judge", "nonempty skill and local grader required")
    _check(
        all(type(n) is int and n > 0 for n in (rounds, max_targets, max_rewrites))
        and type(width) is int
        and width in (1, 2),
        "invalid V1 configuration",
    )
    _check(callable(answer) and callable(rewrite), "offline functions required")
    budget = BudgetTracker(
        BudgetConfig(
            max_rounds=rounds,
            max_candidates_per_round=width,
            max_target_calls=max_targets,
            max_optimizer_calls=max_rewrites,
        )
    )
    session = _Session(business, skill, examples, grader, answer, rewrite, width, budget, seed)
    return optimize_session(session, seed)


def optimize_session(session, seed, batch_sampler="epoch_shuffled"):
    """The same official search for offline fixtures and metered benchmark sessions."""
    width = session.width
    skill = session.drafts["seed"].body
    budget = session.budget
    load_gepa()
    import gepa.optimize_anything as oa
    from gepa.strategies.proposal_sampling import SameParentSampling, SingleMutationSampling
    from gepa.strategies.proposal_selection import AllImprovements

    budget.require_batch(targets=len(session.val))

    class RecordedImprovements(AllImprovements):
        def select(self, proposals, state, acceptance_criterion):
            selected = super().select(proposals, state, acceptance_criterion)
            session.observe_selection(proposals, selected)
            return selected

    config = oa.GEPAConfig(
        engine=oa.EngineConfig(
            seed=seed,
            parallel=False,
            raise_on_exception=True,
            candidate_selection_strategy="pareto",
            frontier_type="instance",
            sampling_strategy=SameParentSampling(width) if width == 2 else SingleMutationSampling(),
            selection_strategy=RecordedImprovements(),
            acceptance_criterion="strict_improvement",
            val_evaluation_policy="full_eval",
        ),
        reflection=oa.ReflectionConfig(
            reflection_lm=session.reflect,
            reflection_minibatch_size=session.batch_size,
            batch_sampler=batch_sampler,
            skip_perfect_score=False,
        ),
        callbacks=[session],
        stop_callbacks=session.stop,
        merge=None,
    )
    result = oa.optimize_anything(
        seed_candidate=skill,
        dataset=session.dev,
        valset=session.val,
        batch_evaluator=session.batch,
        config=config,
    )
    return session.finish(result)
