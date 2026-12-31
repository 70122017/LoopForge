"""Exercise failure signals independently of the optimizer's pre-scripted mock gains."""

from dataclasses import replace

import pytest

from packages.evaluation.comparison import EvaluationResult, TrialKey
from packages.evaluation.iteration_report import assess_trajectory


def sample(bodies):
    return {
        name: {
            (case, r): EvaluationResult(
                TrialKey("offline", "locked_test", case, r, name),
                "test",
                ok,
                fields={"risk": "correct", "result": "correct" if ok else "wrong_value"},
                grader_sha="same",
                answer_sha=case,
            )
            for case, hits in zip(("A", "B"), (bits[:2], bits[2:]), strict=True)
            for r, ok in enumerate((v == "1" for v in hits), 1)
        }
        for name, bits in bodies.items()
    }


def view(panels, best, working=None):
    return assess_trajectory(
        panels,
        original="seed",
        final=best[-1],
        first=best[0],
        first_round=1,
        tracks=[
            {"round": n, "best": b, "ordinary": b, "working": w, "update_kind": "slow_update"}
            for n, (b, w) in enumerate(zip(best, working or best, strict=True), 1)
        ],
        critical=["risk"],
        questions=2,
        repeats=2,
        training_cost={},
    )


def test_best_and_working_have_independent_losses_recurrences_and_denominators():
    rows = sample({"seed": "0011", "good": "1011", "bad": "0001", "last": "1111"})
    report = view(rows, ["good"] * 4, ["good", "bad", "good", "last"])
    assert report["coverage"]["paired_trials"] == 4
    assert report["research"]["variable_cases"]["final"] == ["A"]
    assert report["research"]["first_repairs"] is None
    curve = report["trajectory"]
    assert curve["best"]["after_second"] == 0 and curve["best"]["continuous"] is False
    assert curve["best"]["relapsed_ids"] == []
    step = curve["rounds"][1]
    assert step["working_score"] == 1 and step["best_score"] == 3
    assert step["slow_update"]["harmed_ids"] == [["A", 1], ["B", 1]]
    assert step["slow_update"]["harm_rate"] == 2 / 3
    assert curve["working"]["after_second"] == 3 and curve["working"]["continuous"]
    assert curve["working"]["relapsed_ids"] == [["A", 1]]
    assert curve["working"]["recovered_after_relapse"] == [["A", 1]]
    assert curve["working"]["recovered_after_harm"] == [["B", 1]]
    assert report["research"]["final_minus"]["original"]["net"] == 1


@pytest.mark.parametrize("last,net", [("plus", 1), ("seed", -1)])
def test_only_one_gain_or_a_regression_is_not_continuous(last, net):
    rows = sample({"seed": "0000", "x": "0100", "plus": "0110"})
    measured = view(rows, ["x", "x", "plus", last])["trajectory"]["best"]
    assert measured["after_second"] == net
    assert not measured["continuous"]
    assert measured["steps"][-1]["unchanged_body"] == (last == "plus")


def test_unobserved_intermediate_is_not_zero_or_interpolated():
    rows = sample({"seed": "0000", "last": "1111"})
    report = view(rows, ["a", "b", "last", "last"])
    assert report["coverage"]["status"] == "partial"
    assert "working_2" in report["coverage"]["missing"]
    assert report["research"]["final_minus"]["first"] is None
    assert report["research"]["after_second"] is None
    assert report["research"]["recovered_after_harm"] is None
    assert report["trajectory"]["working"]["steps"][2] is None
    assert report["trajectory"]["working"]["continuous"] is None
    assert report["trajectory"]["best"]["relapsed_ids"] is None


def test_net_gain_with_lost_critical_field_on_already_wrong_answer():
    rows = sample({"seed": "0000", "last": "1000"})
    old = rows["last"]["B", 2]
    rows["last"]["B", 2] = replace(old, fields={**old.fields, "risk": "wrong_value"})
    report = view(rows, ["last"] * 4)
    assert report["research"]["direction"] == "improved"
    assert report["research"]["final_minus"]["original"]["harmed"] == 0
    assert report["delivery_risk"]["blockers"] == ["no_critical_loss"]
    assert report["delivery_risk"]["critical_losses"] == [
        {"case": "B", "repeat": 2, "fields": ["risk"]}
    ]


@pytest.mark.parametrize("fault", ["repeat", "partition", "grade", "invalid"])
def test_working_only_panels_are_also_checked(fault):
    rows = sample({"seed": "0011", "good": "1011", "bad": "0001"})
    bad = rows["bad"]
    row = bad["A", 1]
    if fault == "repeat":
        bad.pop(("A", 1))
    elif fault == "partition":
        bad["A", 1] = replace(row, key=replace(row.key, partition="validation"))
    elif fault == "grade":
        bad["A", 1] = replace(row, grader_sha="different")
    else:
        bad["A", 1] = replace(row, status="failed")
    with pytest.raises(ValueError, match="unpaired|incompatible"):
        view(rows, ["good"] * 4, ["good", "bad", "good", "good"])


def test_every_body_using_the_same_changed_reference_on_one_repeat_still_fails():
    rows = sample({"seed": "0011", "good": "1011"})
    for panel in rows.values():
        panel["A", 2] = replace(panel["A", 2], answer_sha="different task")
    with pytest.raises(ValueError, match="incompatible"):
        view(rows, ["good"] * 4)
