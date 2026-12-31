"""Validate the proposed corpus and count work. No transport or credential access."""

from collections import Counter

from .grading import valid_answer
from .materials import digest, load
from .minutes_pilot import EXAMPLES, STUDY, estimate
from .runner import serialize


def trigger_scores(labels, observed):
    """Only explicit observations can establish load versus no load."""
    if not observed.keys() <= labels.keys() or any(type(v) is not bool for v in labels.values()):
        raise ValueError("Invalid trigger labels or unknown observation")
    tp = fp = tn = fn = unknown = 0
    for k, expected in labels.items():
        actual = observed.get(k)
        if actual is None:
            unknown += 1
        elif type(actual) is not bool:
            raise ValueError("Expected bool or unknown")
        elif expected and actual:
            tp += 1
        elif expected:
            fn += 1
        elif actual:
            fp += 1
        else:
            tn += 1
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "unknown": unknown,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None,
    }


def plan():
    cases = load(STUDY / "review_cases.json")
    keys = load(STUDY / "review_keys.json")
    queries = load(STUDY / "triggers.json")
    labels = load(STUDY / "trigger_keys.json")
    dev = load(STUDY / "dev.json")
    old = [r["input"]["text"] for r in load(EXAMPLES / "minutes.json")["cases"]]
    texts = [*cases.values(), *queries.values(), *old, *dev["cases"].values()]
    if len({t.strip() for t in texts}) != len(texts):
        raise ValueError("Duplicate task across pilot or proposed sets")
    if (
        len(cases) != 30
        or cases.keys() != keys.keys()
        or not all(valid_answer("minutes", k["expected"]) for k in keys.values())
    ):
        raise ValueError("Incomplete review set")
    if labels.keys() != queries.keys() or Counter(labels.values()) != {True: 10, False: 10}:
        raise ValueError("Unbalanced trigger set")
    trigger_scores(labels, {})
    files = [(EXAMPLES / "skills" / v / "SKILL.md").read_text() for v in ("v1", "v2")]
    headers = [s.split("---", 2)[1] for s in files]
    if headers[0] != headers[1] or files[0] == files[1]:
        raise ValueError("Body comparison requires identical metadata and distinct bodies")
    repeats = 3
    quality = len(cases) * 6 * repeats
    # The catalog description is identical. Test one reference version for discovery.
    triggers = len(labels) * repeats
    direct = len(cases) * 2 * repeats
    harness = quality - direct + triggers
    return {
        "source": "plan_only",
        "external_requests": 0,
        "quality_cases": len(cases),
        "trigger_cases": len(queries),
        "quality_trials": quality,
        "trigger_trials_v1": triggers,
        "direct_trials": direct,
        "harness_trials": harness,
        "total_trials": quality + triggers,
        "scenario_max_model_requests_if_four_per_harness_trial": direct + 4 * harness,
        "direct_estimate_cny_at_2048_in_256_out": estimate(direct, 2048, 256),
        "harness_cost_cny": None,
        "rules_sha256": digest(dev["rules"]),
        "corpus_sha256": digest([cases, keys, queries, labels]),
        "skill_metadata_identical": True,
    }


if __name__ == "__main__":
    print(serialize(plan()))
