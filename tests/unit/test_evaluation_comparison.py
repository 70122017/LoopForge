"""A new text-only task; no file suite, runner, DB or model imports."""

import json
from dataclasses import asdict, replace
from functools import reduce
from operator import add
from types import SimpleNamespace

import pytest

from packages.evaluation import comparison
from packages.evaluation.comparison import (
    Candidate,
    Case,
    Plan,
    fingerprint,
    review,
    score_file,
    score_text,
)
from packages.evaluation.graders import Grader

GOLD = '{"units":5,"paid":true}'
JSON = Grader(kind="json")


def test_replay_macro_matches_the_archive_with_sequential_float_addition(monkeypatch):
    # Python 3.11 accumulates floats left to right. Reproduce this on newer runtimes.
    monkeypatch.setattr(comparison, "sum", lambda items: reduce(add, items, 0), raising=False)
    row = SimpleNamespace(correct="abc", fields="abcde", passed=False)
    assert comparison.metrics([row] * 10)["field_macro"] == 0.6


def plan_for(ids=("initial", "round/1"), gold=GOLD, grader=JSON):
    return Plan(
        (
            Case(
                "orders",
                "dev",
                "17",
                "order17",
                fingerprint("ship"),
                fingerprint(gold),
                fingerprint(grader.model_dump()),
            ),
        ),
        tuple(
            Candidate(k, {"orders": "same-body"}, ids[0] if i else None, i)
            for i, k in enumerate(ids)
        ),
        2,
        {"model": "mock", "requests": 0, "micro_cny": 0, "tools": [], "permissions": []},
    )


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_round_trip_same_body_ids_and_reordered_results(n):
    plan = plan_for(("initial", "round/1", "new->1", "四")[0:n])
    restored = Plan.from_dict(json.loads(json.dumps(asdict(plan))))
    assert restored == plan
    data = [score_text(k, token, JSON, GOLD, GOLD) for k, token in plan.expected()]
    checked = review(restored, reversed(data))
    assert checked.summary()["complete"]
    assert checked.summary()["usage"]["calls"] is None
    assert len(list(checked.pairs())) == n * (n - 1)
    assert all(
        a.key.repeat == b.key.repeat and a.key.candidate != b.key.candidate
        for a, b in checked.pairs()
    )
    if n > 1:
        custom = replace(plan, comparisons=(("round/1", "initial"),))
        assert len(list(review(custom, data).pairs())) == 2


def test_contract_checks():
    plan = plan_for()
    case = plan.cases[0]
    for kw in [
        {"repeats": 0},
        {"candidates": plan.candidates * 2},
        {"cases": plan.cases * 2},
        {"cases": (case, replace(case, partition="test"))},
        {"comparisons": (("initial", "x"),)},
        {"context": {}},
    ]:
        with pytest.raises(ValueError):
            replace(plan, **kw)
    rows = [score_text(k, c, JSON, GOLD, GOLD) for k, c in plan.expected()]
    for altered in (
        replace(plan, cases=(replace(case, input_sha="another"),)),
        replace(plan, context=dict(plan.context, model="another")),
    ):
        result = review(altered, rows)
        assert not result.valid and {i["status"] for i in result.issues} == {"contract_mismatch"}
    assert (
        review(plan, [score_text(k, c, JSON, GOLD, "{}") for k, c in plan.expected()]).issues[0][
            "status"
        ]
        == "answer_mismatch"
    )
    assert (
        review(
            plan, [score_text(k, c, Grader(kind="exact"), GOLD, GOLD) for k, c in plan.expected()]
        ).issues[0]["status"]
        == "grader_mismatch"
    )
    plan.context["permissions"].append("write")
    with pytest.raises(ValueError, match="plan changed"):
        list(plan.expected())


def test_text_semantics_differ_from_strict_file_types():
    key, contract = next(plan_for().expected())
    answer = '{"units":5.0,"paid":true}'
    text = score_text(key, contract, JSON, answer, GOLD)
    assert text.passed and text.correct == {"paid", "units"}
    file = score_file(key, contract, json.loads(answer), json.loads(GOLD), official=False)
    assert not file.passed and file.fields == {"units": "wrong_type", "paid": "correct"}
    for raw, grade in [
        ('{"paid":1}', "wrong_type"),
        ('{"paid":true,"paid":false}', "invalid_object"),
        ("{}", "missing"),
    ]:
        row = score_text(key, contract, JSON, raw, GOLD)
        assert not row.passed and row.fields["paid"] == grade


def test_absent_denominators_and_unavailable_fields():
    grader = Grader(kind="exact")
    plan = plan_for(gold="ok", grader=grader)
    rows = [score_text(k, c, grader, "ok", "ok") for k, c in plan.expected()]
    checked = review(plan, rows)
    assert checked.summary()["field_micro"] is None
    assert checked.summary()["comparisons"][0]["fixed_fields"] is None
    empty = review(plan, [replace(r, status="not_run", passed=None) for r in rows]).summary()
    assert not empty["complete"] and not empty["valid"] and empty["comparisons"][0]["fixed"] is None
    assert empty["comparisons"][0]["comparable"] == 0


def test_repeats_and_partitions_never_cross():
    p = plan_for()
    p = replace(p, cases=p.cases + (replace(p.cases[0], family="other", partition="test"),))
    rows = [
        score_text(k, c, JSON, GOLD if k.partition == "dev" else "{}", GOLD)
        for k, c in p.expected()
    ]
    checked = review(p, rows)
    assert checked.summary()["comparisons"][0]["comparable"] == 4
    assert all(a.passed == b.passed for a, b in checked.pairs())
    assert checked.summary()["strata"][0]["passed_all_repeats"] == 1


def test_dedup_is_explicit_before_scoring_and_does_not_fill_missing_slots():
    p = plan_for(("first", "same", "other"))
    p = replace(p, candidates=(*p.candidates[:2], Candidate("other", {"orders": "different"})))
    compact, aliases = p.deduplicated()
    assert compact.ids == ("first", "other") and aliases == {"same": "first"}
    assert compact.comparisons == (("first", "other"),)
    assert p.candidates[1].round == 1 and p.candidates[1].parent == "first"
    rows = [score_text(k, c, JSON, GOLD, GOLD) for k, c in compact.expected()]
    assert review(compact, rows).summary()["complete"]
    assert [i["status"] for i in review(p, rows).issues] == ["missing"] * 2


def test_budget_and_missing_answer():
    p = plan_for()
    rows = [
        score_text(k, c, JSON, GOLD, GOLD, usage={"calls": 1, "micro_cny": 5})
        for k, c in p.expected()
    ]
    checked = review(p, rows)
    assert {i["metric"] for i in checked.issues} == {"calls", "micro_cny"}
    assert checked.summary()["usage"]["calls"] == 4
    assert not review(p, [score_text(k, c, JSON, None, GOLD) for k, c in p.expected()]).valid


@pytest.mark.parametrize(
    ("grader", "gold", "answer"),
    [
        (Grader(kind="numeric", abs_tol=0.2), "5", "5.1"),
        (Grader(kind="rules"), '{"contains":["hello"],"max_length":8}', "hello"),
        (Grader(kind="exact"), "okay", "no"),
        (Grader(kind="tool"), '[{"tool":"open","params":{}}]', "[]"),
    ],
)
def test_text_authority(grader, gold, answer):
    p = plan_for(gold=gold, grader=grader)
    rows = [score_text(k, c, grader, answer, gold) for k, c in p.expected()]
    assert review(p, rows).summary()["complete"]
    assert rows[0].passed == bool(grader.grade(answer, gold)[0])
