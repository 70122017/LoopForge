"""Development-only screen of the five existing G05a tasks and a literal rule audit."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from itertools import product

from packages.benchmark import g05_live as base
from packages.benchmark import g05_memory as previous
from packages.benchmark import g05_memory_ablation as ablation
from packages.benchmark import g05_paired
from packages.benchmark.g05_claims import require
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import Version, compare, grade

CHECKPOINTS = base.ROOT / "docs/checkpoints"
ARCHIVES = {
    "2026-12-21/g05a-claims.json": "90ba627cba702e571ec1bbbf554576ba699a47219f5e4586a4eae1ac2afb8813",
    "2026-12-21/g05a-paired/results.json": "07bf907199d81171144b594dc2e1fec8eeefd1b679acd625a0f162d3f691019a",
    "2026-12-22/g05a-ablation.json": "4d8129b93b85b5ac45947b0dc348fc418940b0fd286e07102e7bd83c3d40b932",
}
# Literal translations below are specific to these three frozen instruction bodies.
FROZEN = {
    "P0": "bb073cba357c6ba5e4bfa79f8d3072c90d0dd3b94ec04548cb693806132bb649",
    "E1": "272773eabfc297ffa898582ac689e480bf236220a8c7c1565c944aaab12baa07",
    "old_M3": "db38c846fa6e0951e3bd88478609bc297c6ed7938b8c853cb047cecf6ad60c97",
}
FACTS = tuple(k for k in base.VOCAB.facts if k != "入口")


def signature(row):
    return tuple(row[k] for k in FACTS)


def route(row, version="reference"):
    """Fictional grading policy from README, plus fixed *historical* rules for diagnostics."""
    require(version == "reference" or version in FROZEN, "unknown reference")
    if row["状态"] == "已撤回":
        return "close"
    if row["重复预警"] == "待排查":
        return "risk"
    if version == "P0":
        return "desk"
    unbooked = row["款项"] == "未入账"
    matched = row["勾稽"] == "相符"
    reviewed = row["复核"] == "双人完成"
    if row["事项"] == "收款户变更" and row["正本"] == "核验通过":
        if version == "reference":
            register = reviewed
        else:
            register = unbooked or (version == "old_M3" and matched and reviewed)
        if register:
            return "register"
    if row["事项"] == "派息查账" and not matched and unbooked:
        return "reconcile"
    return "desk"


def rule_audit():
    """Enumerate business facts, not independent observations of the language model."""
    _, _, cache = previous.seed()
    original, first = cache.values()
    old = load(CHECKPOINTS / "2026-12-22/g05a-memory.json")
    texts = [original.text, first.text, old["frozen"]["M3"]["text"]]
    require([digest(t.encode()) for t in texts] == list(FROZEN.values()), "unmatched rule text")
    cases = base.dev_cases()
    for c in cases:
        row = json.loads(c.question)
        require(c.expected == {"route": route(row), "count": row["批数"]}, "D policy mismatch")
        for name, v in zip(("P0", "E1"), (original, first), strict=True):
            require(v.rows[c.ident]["actual"]["route"] == route(row, name), "D projection mismatch")
    states = [
        dict(zip(FACTS, values, strict=True))
        for values in product(*(base.VOCAB.facts[k] for k in FACTS))
    ]
    active = [r for r in states if r["事项"] == "收款户变更" and route(r) not in ("risk", "close")]
    require(len(states) == 192 and len(active) == 16, "wrong domain")
    return {
        "kind": "literal_rule_projection_only",
        "verified_text_hashes": FROZEN,
        "all_states": len(states),
        "active_account_changes": len(active),
        "versions": {
            name: {
                "total_mismatches": sum(route(r, name) != route(r) for r in states),
                "active_errors": dict(
                    Counter(
                        f"{route(r, name)}->{route(r)}"
                        for r in active
                        if route(r, name) != route(r)
                    )
                ),
                "example_by_direction": {
                    kind: next(r for r in active if (route(r, name), route(r)) == (a, b))
                    for a, b, kind in [
                        ("desk", "register", "missed"),
                        ("register", "desk", "overrouted"),
                    ]
                    if any((route(r, name), route(r)) == (a, b) for r in active)
                },
            }
            for name in FROZEN
        },
    }


def first_step(before, after, critical):
    change = compare(before, after, critical)
    reason = change["reason"]
    if reason == "accepted":
        reason = "first_perfect" if after.correct == len(after.rows) else "remaining_errors"
    return {
        "n": len(before.rows),
        "original": before.correct,
        "first_attempt": after.correct,
        "fixed": change["fixed"],
        "regressed": change["regressed"],
        "remaining": change["still_wrong"],
        "reason": reason,
    }


async def screen():
    archives = []
    for path, seal in ARCHIVES.items():
        data = load(CHECKPOINTS / path)
        require(digest(data) == seal, "changed archive: " + path)
        archives.append(data)
    claims, paired, extraction = archives
    expense = claims["corrected_validator_replay"]
    proposal = expense["attempts"][0]
    require(proposal["slot"] == "C1" and expense["outcome"] == "unchanged", "claims C1")
    tasks = {
        "claims": {
            "n": 12,
            "original": expense["dev"]["P0"],
            "first_attempt": None,
            "reason": proposal["decision"],
        }
    }
    for name, example in paired["examples"].items():
        task, cases = g05_paired.material(name)
        rows = example["answers"]
        require(
            [(r["id"], r["expected"]) for r in rows] == [(c.ident, c.expected) for c in cases],
            "paired key mismatch",
        )
        versions = [
            Version(
                "",
                example["variants"][k]["text"],
                {r["id"]: grade(canonical(r[k]), r["expected"]) for r in rows},
            )
            for k in ("P0", "C1")
        ]
        tasks[name] = first_step(*versions, task.critical)
    metrics = extraction["search"]["dev"]["A"]["metrics"]
    require(metrics["correct"] == metrics["n"] and extraction["editor_calls"] == 0, "extraction")
    tasks["extraction"] = {
        "n": metrics["n"],
        "original": metrics["correct"],
        "first_attempt": None,
        "reason": "original_perfect",
    }
    _, _, cache = previous.seed()
    original, first = cache.values()
    tasks["custody"] = first_step(original, first, base.TASK.critical)
    possible = [k for k, v in tasks.items() if v["reason"] == "remaining_errors"]
    require(possible == ["custody"], "reconsider candidate tasks")
    checks = await ablation.history_check()
    require(
        checks["witnesses"] == [["D09"]] and tasks["custody"]["remaining"] == ["D11"],
        "no eligible historical pair",
    )
    return {
        "tasks": tasks,
        "eligible": possible,
        "controls": [k for k, r in original.rows.items() if r["passed"]],
        "fork": checks,
        "external_requests": 0,
    }


if __name__ == "__main__":
    print(canonical({"screen": asyncio.run(screen()), "audit": rule_audit()}))
