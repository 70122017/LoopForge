"""Descriptive comparisons on one complete P0 panel. Never pick a candidate."""

from collections import defaultdict
from itertools import combinations

from packages.evaluation.comparison import Review, review


def panel(checked: Review):
    """Index aligned outcomes on one business and split, preserving repeat identity."""
    verified = review(checked.plan, checked.observations)
    if verified.issues or len({(c.business, c.partition) for c in checked.plan.cases}) != 1:
        raise ValueError("one complete, comparable panel required")
    scores = {}
    for key, row in verified.valid.items():
        scores.setdefault(key.candidate, {})[key.case, key.repeat] = row
    return scores


def _sets(items):
    return {"count": len(items), "items": sorted(items)}


def _outcomes(scores):
    first = next(iter(scores.values()))
    if not first or any(rows.keys() != first.keys() for rows in scores.values()):
        raise ValueError("unaligned trial keys")
    trials, fields, stable, never = {}, {}, {}, {}
    for name, rows in scores.items():
        trials[name] = {k for k, r in rows.items() if r.passed}
        fields[name] = {(*k, field) for k, r in rows.items() for field in r.correct}
        cases = defaultdict(list)
        for (qid, _), r in rows.items():
            cases[qid].append(r.passed)
        stable[name] = {k for k, hits in cases.items() if all(hits)}
        never[name] = {k for k, hits in cases.items() if not any(hits)}
    return trials, fields, stable, never


def contrast(scores, parent, children):
    """Unique fixes require a wrong parent. Unstable answers are not persistent errors."""
    if len(children) < 2 or len(set(children)) != len(children) or parent in children:
        raise ValueError("distinct candidates required")
    trials, fields, stable, never = _outcomes({n: scores[n] for n in [parent, *children]})
    union = set.union(*(stable[n] for n in children))
    all_wrong = set.intersection(*(never[n] for n in children))
    correct = set.union(*(trials[n] for n in children))
    unique = {}
    for n in children:
        others = [x for x in children if x != n]
        unique[n] = {
            "exclusive_fixed_trials": _sets(
                trials[n].difference(trials[parent], *(trials[x] for x in others))
            ),
            "exclusive_fixed_fields": _sets(
                fields[n].difference(fields[parent], *(fields[x] for x in others))
            ),
            "exclusive_consistent_fixes": _sets(
                stable[n].intersection(never[parent], *(never[x] for x in others))
            ),
            "harmed_trials": _sets(trials[parent] - trials[n]),
            "lost_fields": _sets(fields[parent] - fields[n]),
            "stable": len(stable[n]),
        }
    return {
        "baseline": parent,
        "per_candidate": unique,
        "stable_union": _sets(union),
        "max_stable_one_body": max(len(stable[n]) for n in children),
        "all_children_always_wrong": _sets(all_wrong),
        "unresolved_including_parent": _sets(all_wrong & never[parent]),
        "all_children_wrong_trials": _sets(set(scores[parent]) - correct),
        "shared_harm_trials": _sets(trials[parent] - correct),
    }


def lineage(scores, path):
    """Walk actual edges. Count a repair only once, then follow it through later drafts."""
    if len(path) != len(set(path)) or not path:
        raise ValueError("expected an acyclic path")
    trials, fields, _, _ = _outcomes({n: scores[n] for n in path})

    def track(values):
        repaired, observed, relapsed, recovered = set(), set(), set(), set()
        followup = set()
        for after in path[1:]:
            followup |= relapsed
            observed |= repaired
            relapsed |= repaired - values[after]
            recovered |= relapsed & values[after]
            repaired |= values[after] - values[path[0]]
        return {
            "repaired": len(repaired),
            "with_followup": len(observed),
            "relapsed": _sets(relapsed) if observed else None,
            "relapse_with_followup": len(followup),
            "recovered_later": _sets(recovered) if followup else None,
            "lost_at_end": _sets(observed - values[path[-1]]) if observed else None,
        }

    return {"path": path, "trials": track(trials), "fields": track(fields)}


def comparable_pairs(evidence):
    """Report eligibility separately from outcomes. Same source is required for attribution."""
    out = []
    for a, b in combinations(evidence, 2):
        left, right = evidence[a], evidence[b]
        reasons = [
            k
            for k in ("parent", "batch", "grader", "feedback", "method")
            if not left.get(k) or left.get(k) != right.get(k)
        ]
        if not left.get("body") or not right.get("body"):
            reasons.append("missing_body")
        elif left["body"] == right["body"]:
            reasons.append("same_body")
        out.append({"pair": [a, b], "differences": reasons, "eligible": not reasons})
    return out
