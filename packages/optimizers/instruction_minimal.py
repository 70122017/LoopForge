"""One-predicate repairs for an ordered, finite decision list. No labels outside development."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from packages.optimizers.instruction_evolution import (
    DevCase,
    Patch,
    Task,
    Version,
    apply_patch,
    feedback,
)
from packages.optimizers.instruction_rules import Vocabulary, observations

Term = tuple[str, str]


@dataclass(frozen=True)
class Clause:
    terms: tuple[Term, ...]
    action: str


@dataclass(frozen=True)
class DecisionList:
    clauses: tuple[Clause, ...]
    default: str

    def decide(self, facts: dict[str, str]) -> str:
        for clause in self.clauses:
            if all(facts[k] == v for k, v in clause.terms):
                return clause.action
        return self.default

    def edits(self, index: int, vocabulary: Vocabulary):
        """Delete or replace exactly one literal. Never reorder or introduce a branch."""
        clause = self.clauses[index]
        atoms = sorted((k, v) for k, values in vocabulary.facts.items() for v in values)
        for pos, old in enumerate(clause.terms):
            head, tail = clause.terms[:pos], clause.terms[pos + 1 :]
            other = {k for k, _ in head + tail}
            for new in [None, *atoms]:
                if new == old or (new and new[0] in other) or (not new and not other):
                    continue
                terms = head + ((new,) if new else ()) + tail
                replacement = Clause(terms, clause.action)
                changed = self.clauses[:index] + (replacement,) + self.clauses[index + 1 :]
                yield old, new, DecisionList(changed, self.default)


def _disagreement(predictions):
    # Count pairs of candidates voting for different actions, before consulting the label.
    votes = Counter(predictions)
    n = sum(votes.values())
    return n * n - sum(v * v for v in votes.values())


def propose(
    task: Task,
    cases: Sequence[DevCase],
    parent: Version,
    *,
    field: str,
    vocabulary: Vocabulary,
    extract: Callable,
    parse: Callable[[str], DecisionList],
    render: Callable[[DecisionList], str],
    groups: list[dict] | None = None,
) -> dict:
    """Use one eligible developer error group. A proposal is never an execution result.

    Pass the engine's verified history groups to use a repaired witness. Otherwise use
    only current errors. A missing branch, inconsistent replay or tie keeps the parent.
    """
    result = {"parent": parent.key, "field": field, "steps": [], "patch": None}
    by_id = {c.ident: c for c in cases}
    if (
        not cases
        or len(cases) != len(by_id)
        or by_id.keys() != parent.rows.keys()
        or any(c.partition != "dev" for c in cases)
        or parent.text != task.render(parent.region)
    ):
        raise ValueError("incomplete development sheet or stale parent")
    rules = parse(parent.region)
    actions = vocabulary.actions[field]
    if (
        render(rules) != parent.region
        or rules.default not in actions
        or any(len(set(v)) != len(v) for v in vocabulary.facts.values())
        or any(
            not c.terms
            or c.action not in actions
            or len(dict(c.terms)) != len(c.terms)
            or any(v not in vocabulary.facts.get(k, ()) for k, v in c.terms)
            for c in rules.clauses
        )
    ):
        raise ValueError("ambiguous or unsupported decision list")
    facts = {}
    for c in cases:
        obs = observations(vocabulary, c.question, extract)
        if obs.keys() != vocabulary.facts.keys():
            return result | {"reason": "unknown_facts"}
        facts[c.ident] = {k: o["value"] for k, o in obs.items()}
        row = parent.rows[c.ident]
        if (
            row["format_error"]
            or c.expected.get(field) not in actions
            or rules.decide(facts[c.ident]) != row["actual"].get(field)
        ):
            return result | {"reason": "execution_mismatch", "case": c.ident}

    if groups is None:
        groups = feedback(task, cases, parent, 1, None)["groups"]
    group = next((g for g in groups if g["eligible"] and g["field"] == field), None)
    if not group:
        return result | {"reason": "no_supported_group"}
    current = group.get("current_ids", group["ids"])
    historical = group.get("historical_ids", [])
    ids = [*current, *historical]
    if (
        not current
        or len(historical) > 1
        or len(set(ids)) != len(ids)
        or set(ids) != set(group["ids"])
        or not set(ids) <= by_id.keys()
        or any(field not in parent.rows[i]["wrong"] for i in current)
        or any(not parent.rows[i]["passed"] for i in historical)
        or len({by_id[i].condition for i in ids}) != 1
        or len({by_id[i].expected[field] for i in ids}) != 1
    ):
        return result | {"reason": "invalid_pair"}
    target = by_id[current[0]].expected[field]
    # Only repair an existing rule. Changing an unrelated default is not a local edit.
    action = parent.rows[current[0]]["actual"][field] if target == rules.default else target
    indices = [j for j, c in enumerate(rules.clauses) if c.action == action]
    if not indices:
        return result | {"reason": "missing_branch"}
    edits = [edit for idx in indices for edit in rules.edits(idx, vocabulary)]
    result["generated"] = len(edits)
    result["target_action"] = target
    steps = result["steps"]

    def check(ident, role):
        before = len(edits)
        expected = by_id[ident].expected[field]
        edits[:] = [entry for entry in edits if entry[2].decide(facts[ident]) == expected]
        steps.append({"id": ident, "role": role, "before": before, "after": len(edits)})

    for i in ids:
        check(i, "historical" if i in historical else "current")
    # Every already-correct field remains protected, including partially correct objects.
    protected = {i for i, row in parent.rows.items() if field not in row["wrong"]}
    controls = sorted(protected - set(ids))
    while len(edits) > 1 and controls:

        def score(ident):
            return _disagreement(item[2].decide(facts[ident]) for item in edits)

        best = max(controls, key=score)
        if not score(best):
            break
        check(best, "contrast")
        controls.remove(best)
    # All survivors may agree on a wrong answer. Never skip unanimous controls.
    survivors = [
        e
        for e in edits
        if all(e[2].decide(facts[i]) == by_id[i].expected[field] for i in protected)
    ]
    # The opposite error may also be present (e.g. false positives alongside misses).
    # Use it to break ties only by strict inclusion of fixed cases. Never trade one
    # repair for another, nor force a choice between equally supported predicates.
    result["safe_after_controls"] = len(survivors)
    remaining = sorted(by_id.keys() - protected - set(ids))
    if len(survivors) > 1 and remaining:
        progress = [
            {i for i in remaining if e[2].decide(facts[i]) == by_id[i].expected[field]}
            for e in survivors
        ]
        best = [
            e
            for e, fixed in zip(survivors, progress, strict=True)
            if not any(fixed < other for other in progress)
        ]
        result["additional_fixes"] = [sorted(fixed) for fixed in progress]
        survivors = best
    result["survivors"] = len(survivors)
    if len(survivors) != 1:
        return result | {
            "reason": "ambiguous" if survivors else "no_safe_edit",
            "alternatives": [render(edit[2]) for edit in survivors],
        }

    old, new, child = survivors[0]
    region = render(child)
    if parse(region) != child:
        raise ValueError("renderer changed the selected decision list")
    patch = Patch(
        action="patch",
        parent_hash=parent.key,
        find=parent.region,
        replace=region,
        evidence_ids=ids,
        preserve_ids=sorted(i for i, r in parent.rows.items() if r["passed"]),
        prediction="单条件修改，修复目标分流并保持已有正确字段和判断顺序。",
    )
    try:
        validated = apply_patch(task, cases, parent, patch, groups)
    except ValueError as exc:
        return result | {"reason": str(exc)}
    if validated != region:
        raise ValueError("patch render mismatch")
    return result | {
        "reason": "proposed",
        "removed": list(old),
        "added": list(new) if new else None,
        "projected_fixes": sorted(
            i
            for i in by_id
            if i not in protected and child.decide(facts[i]) == by_id[i].expected[field]
        ),
        "patch": patch.model_dump(),
    }
