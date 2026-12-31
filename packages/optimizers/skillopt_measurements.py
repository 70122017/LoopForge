"""Optional development-only observations. No validation access or selection policy."""

from random import Random

from packages.optimizers.skillopt_fields import _checks
from packages.optimizers.skillopt_retention import sha


def history_sample(schedule, current, original, step):
    """Only earlier DataLoader batches, in a fixed draw for the entire step."""
    rng = Random(17 + step)
    old = [c.id for c in schedule.previous]
    repairs = {i for i, _ in schedule.repairs}
    relapsed = {i for i, _ in schedule.relapsed}
    before, now = original.values, current.values
    prior = schedule.retained.values if schedule.retained else {}
    groups = [
        ("recurred", 2, [i for i in old if i in relapsed]),
        ("repaired", 4, [i for i in old if i in repairs and i not in relapsed]),
        (
            "stable",
            2,
            [
                i
                for i in old
                if i not in repairs
                and before[i]
                and now[i]
                and prior.get(i, True)
                and i not in schedule.failed_retained
            ],
        ),
    ]
    return [
        (schedule.positions[i], kind)
        for kind, n, ids in groups
        for i in rng.sample(ids, min(n, len(ids)))
    ]


def pick_repeats(cases, before, after, repaired, step):
    """One draw per category, then uniformly fill to four, without duplicates."""
    rng = Random(317 + step)
    known = {i for i, _ in repaired}
    lhs, rhs = before.values, after.values
    slots = {"recurrence": [], "loss": [], "gain": [], "stable": [], "other": []}
    for pos, case in enumerate(cases):
        k = case.id
        lost = (before.checks[k] - after.checks[k]) | ({"$"} if lhs[k] and not rhs[k] else set())
        if k in known and any((k, name) in repaired for name in lost):
            group = "recurrence"
        elif lost:
            group = "loss"
        elif (not lhs[k] and rhs[k]) or after.checks[k] - before.checks[k]:
            group = "gain"
        else:
            group = "stable" if lhs[k] and rhs[k] else "other"
        slots[group].append(pos)
    chosen = {rng.choice(g): k for k, g in slots.items() if g and k != "other"}
    remaining = [p for p in range(len(cases)) if p not in chosen]
    for p in rng.sample(remaining, min(4 - len(chosen), len(remaining))):
        chosen[p] = "random"
    return chosen


def binary(grader, case, answer):
    checks = grader.passed_checks(answer, case.expected)
    return {
        "whole": int(grader.grade(answer, case.expected)[0]),
        **{
            name: int(name in checks)
            for name in sorted(_checks(grader, case.expected))
            if "#" not in name
        },
    }


async def repeat_measurement(probes, step, cases, positions, parent, child, before, after, repairs):
    """Keep the first measured answers and obtain two additional uncached draws per text."""
    selected = pick_repeats(cases, before, after, repairs, step)
    questions = [probes.pool[positions[i]] for i in selected]
    probes.budget.require_batch(targets=4 * len(questions))
    texts = {"parent": parent, "candidate": child}
    answers = {
        label: [[batch.rows[i].answer for i in selected]]
        for label, batch in (("parent", before), ("candidate", after))
    }
    order = ["parent", "candidate", "candidate", "parent"]
    for label in order:
        answers[label].append(await probes.observe("repeat_" + label, texts[label], questions))
    samples = {}
    for j, (i, kind) in enumerate(selected.items()):
        q = questions[j]
        item = {"category": kind}
        for label, runs in answers.items():
            scores = [binary(probes.grader, q, r[j]) for r in runs]
            item[label] = {name: [s[name] for s in scores] for name in scores[0]}
        samples[q.key] = item
    return {"sha256": {k: sha(v) for k, v in texts.items()}, "order": order, "samples": samples}


def compact_repeats(report):
    """Only changing checks and whole scores, not the extra raw answers."""
    out = {}
    for key, item in report["samples"].items():
        out[key] = {
            name: [item["parent"][name], item["candidate"][name]]
            for name in item["parent"]
            if name == "whole" or len(set(item["parent"][name] + item["candidate"][name])) > 1
        }
    return {
        "meaning": "Each check lists [previous working, previous candidate]. Each vector is the first observation then two new draws. Mixed values indicate uncertainty. Preserve repeatable gains, inspect repeated losses against the rule. The previous candidate may have been rejected. These selected development cases are not population estimates.",
        "checks": out,
    }
