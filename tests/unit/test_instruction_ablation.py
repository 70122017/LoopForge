"""Only the history field may differ at the shared fork."""

import json

import pytest

from packages.benchmark import g05_memory_ablation as study
from packages.benchmark.materials import canonical
from packages.optimizers.instruction_ablation import SHARED_EDITOR, AblationEvolution
from packages.optimizers.instruction_evolution import Patch, apply_patch


@pytest.mark.asyncio
async def test_previous_fork_and_eligibility():
    result = await study.history_check()
    assert result["witnesses"] == [["D09"]] and result["visible_history"] == [0, 1]
    seed = study.previous.Continuation(None)
    original = await seed._evaluate(seed.task.editable)
    first, _ = await seed._attempt("C1", original, original)
    engine = AblationEvolution(
        seed.task, list(seed.cases), target=None, proposer=None, max_calls=7, max_tokens=500000
    )
    engine.cache = seed.cache
    engine.history = seed.history.copy()
    # Real archived edit is checked by the same validator in both branches.
    old = study.load(study.ROOT / "docs/checkpoints/2026-12-22/g05a-memory.json")
    patch = Patch.model_validate(
        next(
            json.loads(r["content"])
            for r in old["receipts"]
            if r["arm"] == "M2" and r["role"] == "g05_edit"
        )
    )
    results = []
    for slot in ["E2", "M2"]:
        editor, packet = engine._edit_request(slot, first, {"bogus": "must not leak"})
        assert editor == SHARED_EDITOR and "bogus" not in canonical(packet)
        assert "repair" not in packet["focus"]["priority"]
        assert ("history" in packet) == slot.startswith("M")
        results.append(apply_patch(engine.task, engine.cases, first, patch, packet["groups"]))
        with pytest.raises(ValueError):
            apply_patch(
                engine.task,
                engine.cases,
                first,
                patch.model_copy(update={"evidence_ids": ["D09"]}),
                packet["groups"],
            )
    assert results[0] == results[1]
    for slot in ("R2", "E2", "M2"):
        engine.history.append(
            {"slot": slot, "parent": first.key, "reason": "only-" + slot, "retained": first.key}
        )
    _, plain = engine._edit_request("E3", first, None)
    _, rich = engine._edit_request("M3", first, None)
    assert "only-E2" not in canonical(plain) and "history" not in plain
    assert "only-M2" in canonical(rich) and "only-E2" not in canonical(rich)
    assert "only-R2" not in canonical(rich)
    assert engine.history[-2]["slot"] == "E2"
    assert "history" not in engine._edit_request("R3", original, None)[1]


@pytest.mark.parametrize(
    "field,value,content",
    [
        ("term_years", True, False),
        ("term_years", "5", False),
        ("term_years", 3, True),
        ("issuer", "甲公司 ", False),
        ("issuer", "乙公司", True),
        ("actual_issue_amount", None, True),
        ("interest_start_date", "2026/10/21", False),
        ("coupon_rate_pct", "2.5%", False),
        ("coupon_rate_pct", 3.1, True),
    ],
)
def test_grade_and_content_gate(field, value, content):
    expected = dict(zip(study.FIELDS, ["甲公司", 4000000, 2.5, 5, "2026-10-21"], strict=True))
    r = study.score(canonical({**expected, field: value}), expected)
    assert not r["passed"]
    assert bool(study.content_errors(r, expected)) == content
    assert study.score(canonical({**expected, "actual_issue_amount": 4000000.0}), expected)[
        "passed"
    ]
    assert not study.content_errors(
        study.score('{"issuer":"甲","issuer":"乙"}', expected), expected
    )


def test_missing_fields_are_protected_even_for_two_failed_answers():
    expected = dict(zip(study.FIELDS, ["甲公司", 4000000, 2.5, 5, None], strict=True))

    def version(amt):
        r = study.score(
            canonical({**expected, "term_years": 1, "actual_issue_amount": amt}), expected
        )
        return study.Version("", "", {"d": r})

    delta = study.paired(version(4000000), version(None), [{"id": "d", "source": "template"}])[
        "delta"
    ]
    assert delta["critical_losses"] == {"d": ["actual_issue_amount"]}
