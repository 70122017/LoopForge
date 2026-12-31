"""Read-only diagnostics of original answers available before editing."""

from collections import Counter, defaultdict

from .comparison import Plan, review
from .splits import family_hash

_NOTES = {
    "unmeasured": "没有可核验的原稿答卷，改进空间未测。",
    "no_observed_error": "已测题次均正确，暂未观察到整题提分空间，改稿仍可能退化。",
    "errors_observed": "已测题次存在错误，可观察修复，不代表改稿一定有效。",
}


def _families(cases):
    if any(c.family.strip().casefold() in {"unknown", "manual"} for c in cases):
        return None
    return len({(c.business, family_hash(c.family)) for c in cases})


def _partition(checked, partition):
    cases = [c for c in checked.plan.cases if c.partition == partition]
    groups = defaultdict(list)
    valid = passed = 0
    for key, row in checked.valid.items():
        if key.partition == partition:
            valid += 1
            passed += row.passed
            # A repeat number alone cannot distinguish a fresh answer from a cached copy.
            # review() already excludes every occurrence of a duplicate trace.
            attempts = groups[key.business, key.case]
            if row.trace:
                attempts.append(row.passed)
    observed = [c for c in cases if (c.business, c.case) in groups]
    repeated = [values for values in groups.values() if len(values) >= 2]
    issues = Counter(
        issue["status"]
        for issue in checked.issues
        if issue.get("key", {}).get("partition") == partition
    )
    planned = len(cases) * checked.plan.repeats
    missing = issues.get("missing", 0)
    headroom = "unmeasured"
    if valid:
        headroom = "errors_observed" if passed < valid else "no_observed_error"
    return {
        "status": "unmeasured" if not valid else "partial" if issues else "measured",
        "headroom": headroom,
        "headroom_note": _NOTES[headroom],
        "planned_cases": len(cases),
        "planned_families": _families(cases),
        "planned_trials": planned,
        "observed_cases": len(observed),
        "observed_families": _families(observed),
        "valid": valid,
        "passed": passed if valid else None,
        "wrong": valid - passed if valid else None,
        "missing": missing,
        # Count invalid trial slots once, even if there are several duplicate rows.
        "invalid": planned - valid - missing,
        "issues": dict(issues),
        "repeated_cases": len(repeated),
        "mixed_cases": sum(any(v) and not all(v) for v in repeated) if repeated else None,
        "repeated_errors": sum(not any(v) for v in repeated) if repeated else None,
    }


def baseline(plan: Plan, receipts, *, budget_preview=None, actual_usage=None):
    """Use a frozen, seed-only plan and an as-of receipt slice. Never fetch missing rows."""
    partitions = ("development", "validation")
    if len(plan.candidates) != 1 or any(c.partition not in partitions for c in plan.cases):
        raise ValueError("expected only the original development and validation plan")
    checked = review(plan, receipts)
    return {
        **{part: _partition(checked, part) for part in partitions},
        "budget_preview": budget_preview,
        "actual_usage": actual_usage,
    }
