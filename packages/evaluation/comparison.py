"""Planned comparisons of offline observations. No runner, model, or storage dependencies."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from itertools import combinations
from typing import Literal


def fingerprint(value) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True, order=True)
class TrialKey:
    business: str
    partition: str
    case: str
    repeat: int
    candidate: str


@dataclass(frozen=True)
class Case:
    business: str
    partition: str
    case: str
    family: str
    input_sha: str
    answer_sha: str
    grader: str
    positive: bool | None = None


@dataclass(frozen=True)
class Candidate:
    id: str
    # One body per business. None denotes the no-skill baseline.
    bodies: dict[str, str | None]
    parent: str | None = None
    round: int | None = None


@dataclass(frozen=True)
class Plan:
    cases: tuple[Case, ...]
    candidates: tuple[Candidate, ...]
    repeats: int
    context: dict
    comparisons: tuple[tuple[str, str], ...] | None = None

    @property
    def ids(self):
        return tuple(c.id for c in self.candidates)

    @classmethod
    def from_dict(cls, data):
        return cls(
            cases=tuple(Case(**item) for item in data["cases"]),
            candidates=tuple(Candidate(**item) for item in data["candidates"]),
            repeats=data["repeats"],
            context=data["context"],
            comparisons=tuple(tuple(edge) for edge in data["comparisons"])
            if data.get("comparisons") is not None
            else None,
        )

    def __post_init__(self):
        if not self.context.get("model") or any(
            self.context.get(k) is None for k in ("tools", "permissions", "requests", "micro_cny")
        ):
            raise ValueError("missing model, tool policy or budget")
        for k in ("requests", "micro_cny"):
            if type(self.context[k]) is not int or self.context[k] < 0:
                raise ValueError("invalid budget")
        if (
            not self.cases
            or not self.candidates
            or type(self.repeats) is not int
            or self.repeats < 1
        ):
            raise ValueError("empty plan or invalid repeats")
        if len(set(self.ids)) != len(self.ids) or not all(
            isinstance(i, str) and i.strip() for i in self.ids
        ):
            raise ValueError("duplicate or empty candidate ID")
        case_keys = {(c.business, c.partition, c.case) for c in self.cases}
        if len(case_keys) != len(self.cases):
            raise ValueError("duplicate case")
        families = {}
        for c in self.cases:
            if not all(
                (c.business, c.partition, c.case, c.family, c.input_sha, c.answer_sha, c.grader)
            ):
                raise ValueError("incomplete case contract")
            if families.setdefault((c.business, c.family), c.partition) != c.partition:
                raise ValueError("family crosses partitions")
        for candidate in self.candidates:
            if any(
                v is not None and (not isinstance(v, str) or not v)
                for v in candidate.bodies.values()
            ):
                raise ValueError("empty body fingerprint")
            if set(candidate.bodies) != {c.business for c in self.cases}:
                raise ValueError("missing or unexpected candidate business")
        if self.comparisons is None:
            object.__setattr__(self, "comparisons", tuple(combinations(self.ids, 2)))
        if len(set(self.comparisons)) != len(self.comparisons) or any(
            a == b or a not in self.ids or b not in self.ids for a, b in self.comparisons
        ):
            raise ValueError("invalid comparison")

        # frozen dataclasses still allow nested dictionaries to change.
        object.__setattr__(self, "_seal", fingerprint(asdict(self)))

    def deduplicated(self):
        """Before dispatch only. Retain logical IDs and lineage, never backfill a lost trial."""
        owners = {}
        aliases = {}
        for candidate in self.candidates:
            # A fixed prompt and an auto-discovered file may share bytes, never execution.
            mode = self.context.get("execution_modes", {}).get(candidate.id)
            owner = owners.setdefault(fingerprint([candidate.bodies, mode]), candidate)
            if owner.id != candidate.id:
                aliases[candidate.id] = owner.id
        edges = []
        for a, b in self.comparisons:
            pair = aliases.get(a, a), aliases.get(b, b)
            if pair[0] != pair[1] and pair not in edges:
                edges.append(pair)
        return replace(self, candidates=tuple(owners.values()), comparisons=tuple(edges)), aliases

    def expected(self):
        if fingerprint(asdict(self)) != self._seal:
            raise ValueError("plan changed after declaration")
        for c in self.cases:
            for i in range(1, self.repeats + 1):
                for candidate in self.candidates:
                    key = TrialKey(c.business, c.partition, c.case, i, candidate.id)
                    yield (
                        key,
                        fingerprint(
                            [asdict(key), asdict(c), candidate.bodies[c.business], self.context]
                        ),
                    )


@dataclass
class EvaluationResult:
    """An observation. A failed task is distinct from a failure to obtain a score."""

    key: TrialKey
    contract: str
    passed: bool | None
    fields: dict[str, str] = field(default_factory=dict)
    extra: tuple[str, ...] = ()
    status: Literal["scored", "not_run", "failed", "missing_evidence", "mismatch"] = "scored"
    reason: str | None = None
    source: str = "text"
    trace: str | None = None
    routing: dict | None = None
    reply: str | None = None
    usage: dict = field(default_factory=dict)
    answer_sha: str | None = None
    grader_sha: str | None = None
    official: bool | None = None

    @property
    def correct(self):
        return {k for k, v in self.fields.items() if v == "correct"}

    def changes_to(self, after):
        """Pair only after reviewing field schemas, even when both answers fail."""
        fixed = after.correct - self.correct
        harmed = self.correct - after.correct
        return [k for k in self.fields if k in fixed], [k for k in self.fields if k in harmed]


def field_grades(obj, expected, equal):
    """Top-level outcomes. The adapter chooses numeric and nested-value semantics."""
    grades = {}
    for key, gold in expected.items():
        if not isinstance(obj, dict):
            grade = "invalid_object"
        elif key not in obj:
            grade = "missing"
        elif type(obj[key]) is not type(gold):
            grade = "wrong_type"
        elif equal(obj[key], gold):
            grade = "correct"
        else:
            grade = "wrong_value"
        grades[key] = grade
    extra = tuple(sorted(obj.keys() - expected.keys())) if isinstance(obj, dict) else ()
    return grades, extra


def score_text(key, contract, grader, answer, expected, **metadata):
    """Preserve Grader.grade verbatim. JSON top-level fields are secondary diagnostics."""
    from .graders import _same

    passed, reason = grader.grade(answer, expected)
    grades, extra = {}, ()
    if grader.kind == "json":
        ref = grader.reference(expected)
        if isinstance(ref, dict):
            try:
                obj = grader.reference(answer or "")
            except ValueError:
                obj = None
            grades, extra = field_grades(obj, ref, _same)
    elif grader.kind == "rules":
        checks = grader.passed_checks(answer, expected)
        for name, items in grader.reference(expected).items():
            for i in range(len(items) if isinstance(items, list) else 1):
                label = f"{name}[{i}]"
                grades[label] = "correct" if label in checks else "wrong_value"
    return EvaluationResult(
        key,
        contract,
        bool(passed),
        grades,
        extra,
        reason=reason,
        status="missing_evidence" if answer is None else "scored",
        answer_sha=fingerprint(expected),
        grader_sha=fingerprint(grader.model_dump()),
        **metadata,
    )


def metrics(rows):
    rows = list(rows)
    ratios = [len(r.correct) / len(r.fields) for r in rows if r.fields]
    correct = sum(len(r.correct) for r in rows)
    total = sum(len(r.fields) for r in rows)
    return {
        "valid": len(rows),
        "passed": sum(r.passed for r in rows),
        "correct_fields": correct,
        "fields": total,
        "field_micro": correct / total if total else None,
        # The serialized metric is part of the replay digest. Built-in float
        # summation changed in Python 3.12.
        "field_macro": math.fsum(ratios) / len(ratios) if ratios else None,
    }


def pair_metrics(rows):
    changes = [
        (a.changes_to(b), not a.passed and not b.passed) for a, b in rows if a.fields and b.fields
    ]
    result = {
        "comparable": len(rows),
        "fixed": sum(not a.passed and b.passed for a, b in rows) if rows else None,
        "harmed": sum(a.passed and not b.passed for a, b in rows) if rows else None,
        "field_pairs": len(changes),
    }
    for i, direction in enumerate(("fixed", "harmed")):
        result[direction + "_fields"] = (
            sum(len(delta[i]) for delta, _ in changes) if changes else None
        )
        result[direction + "_both_failed"] = (
            sum(len(delta[i]) for delta, failed in changes if failed) if changes else None
        )
    return result


def usage_totals(rows):
    totals = {}
    for name in ("calls", "input", "output", "micro_cny", "seconds"):
        values = [r.usage.get(name) for r in rows]
        totals[name] = (
            (math.fsum(values) if name == "seconds" else sum(values))
            if values
            and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values)
            else None
        )
    return totals


@dataclass
class Review:
    plan: Plan
    valid: dict[TrialKey, EvaluationResult]
    issues: list[dict]
    observations: list[EvaluationResult]

    def pairs(self):
        """Use the planned order and a typed identity, never parse IDs from display strings."""
        for old, new in self.plan.comparisons:
            for key, before in self.valid.items():
                if key.candidate != old:
                    continue
                after = self.valid.get(replace(key, candidate=new))
                if after is None:
                    continue
                yield before, after

    def summary(self):
        planned = len(self.plan.cases) * self.plan.repeats
        groups = {k: [] for k in self.plan.ids}
        for key, r in self.valid.items():
            groups[key.candidate].append(r)
        comparisons = {(a, b): [] for a, b in self.plan.comparisons}
        for before, after in self.pairs():
            comparisons[before.key.candidate, after.key.candidate].append((before, after))
        pairs = []
        for (old, new), rows in comparisons.items():
            pairs.append(
                {
                    "before": old,
                    "after": new,
                    "planned": planned,
                    **pair_metrics(rows),
                }
            )
        strata = defaultdict(list)
        for c in self.plan.cases:
            strata[c.business, c.partition, c.positive].append(c.case)
        breakdown = []
        for (business, partition, positive), ids in strata.items():
            for arm, observations in groups.items():
                sub = [
                    r
                    for r in observations
                    if r.key.business == business
                    and r.key.partition == partition
                    and r.key.case in ids
                ]
                wins = Counter(r.key.case for r in sub if r.passed)
                completed = Counter(r.key.case for r in sub)
                breakdown.append(
                    {
                        "business": business,
                        "partition": partition,
                        "positive": positive,
                        "candidate": arm,
                        "planned": len(ids) * self.plan.repeats,
                        "complete_cases": sum(n == self.plan.repeats for n in completed.values()),
                        "passed_all_repeats": sum(n == self.plan.repeats for n in wins.values()),
                        **metrics(sub),
                    }
                )
        return {
            "strata": breakdown,
            "complete": not self.issues,
            "planned": planned * len(groups),
            "received": len(self.observations),
            "usage": usage_totals(self.observations),
            **metrics(self.valid.values()),
            "issues": self.issues,
            "candidates": {k: metrics(v) for k, v in groups.items()},
            "comparisons": pairs,
        }


def review(plan: Plan, observations) -> Review:
    """Exclude every copy of duplicate trials and logs, without dropping the missing slots."""
    expected = dict(plan.expected())
    cases = {(c.business, c.partition, c.case): c for c in plan.cases}
    rows = list(observations)
    keys = Counter(r.key for r in rows)
    logs = Counter(r.trace for r in rows if r.trace)
    valid = {}
    issues = []
    schemas = defaultdict(set)
    for key in expected.keys() - {r.key for r in rows if type(r.key.repeat) is int}:
        issues.append({"key": asdict(key), "status": "missing"})
    for r in rows:
        k = r.key
        if k not in expected or type(k.repeat) is not int:
            status = "unexpected"
        elif keys[k] > 1:
            status = "duplicate"
        elif r.contract != expected[k]:
            status = "contract_mismatch"
        elif r.trace and logs[r.trace] > 1:
            status = "duplicate_trace"
        elif r.status != "scored":
            status = r.status
        elif r.answer_sha and r.answer_sha != cases[k.business, k.partition, k.case].answer_sha:
            status = "answer_mismatch"
        elif r.grader_sha and r.grader_sha != cases[k.business, k.partition, k.case].grader:
            status = "grader_mismatch"
        elif type(r.passed) is not bool:
            status = "missing_evidence"
        else:
            valid[k] = r
            schemas[k.business, k.partition, k.case].add(frozenset(r.fields))
            continue
        issues.append({"key": asdict(k), "status": status, "reason": r.reason})
    for k in list(valid):
        if len(schemas[k.business, k.partition, k.case]) != 1:
            issues.append({"key": asdict(k), "status": "field_schema_mismatch"})
            del valid[k]
    totals = usage_totals(rows)
    for k, limit in (("calls", "requests"), ("micro_cny", "micro_cny")):
        if totals[k] is not None and totals[k] > plan.context[limit]:
            issues.append(
                {
                    "status": "budget_exceeded",
                    "metric": k,
                    "observed": totals[k],
                    "limit": plan.context[limit],
                }
            )
    return Review(plan, valid, sorted(issues, key=lambda i: json.dumps(i, sort_keys=True)), rows)


def score_file(key, contract, actual, expected, *, official, **metadata):
    """Flat, strictly typed JSON. Shape and whole-file success are not partial credit."""
    grades, extra = field_grades(actual, expected, lambda a, b: a == b)
    valid = isinstance(actual, dict) and not extra and all(g == "correct" for g in grades.values())
    metadata.setdefault("source", "file")
    result = EvaluationResult(
        key,
        contract,
        official,
        grades,
        extra,
        official=official,
        answer_sha=fingerprint(expected),
        **metadata,
    )
    if official is None or valid != official:
        return replace(result, status="mismatch", reason="verifier_mismatch")
    return result
