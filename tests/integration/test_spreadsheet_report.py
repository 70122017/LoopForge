"""Frozen, synthetic output from SpreadsheetBench's codegen rollout."""

import json

import pytest

from packages.evaluation.spreadsheet_report import report


def _receipts():
    cases = {}
    rows = []
    for partition, ids in (
        ("development", ("d",)),
        ("validation", ("v",)),
        ("regression", ("r1", "r2")),
    ):
        for task in ids:
            cases[task] = {
                "partition": partition,
                "family": partition,
                "input_sha": "input-" + task,
                "answer_sha": "answer-" + task,
                "grader_sha": "official",
                "n_cases": 2,
                "files": {
                    no: {"input_sha": "in-" + task + no, "answer_sha": "ans-" + task + no}
                    for no in ("1", "2")
                },
            }

    def trial(task, body, repeat, passed):
        # A failed task still passes its first workbook.
        return {
            **cases[task],
            "id": task,
            "body_sha": body,
            "repeat": repeat,
            "trace": f"{body}-{task}-{repeat}",
            "ok": passed,
            "hard": int(passed),
            "soft": (1 + passed) / 2,
            "n_pass": 1 + passed,
            "exec_ok": True,
            "fail_reason": "" if passed else "eval-mismatch: private detail",
            "cases": [
                {"no": "1", "stage": "eval", "ok": True},
                {"no": "2", "stage": "eval", "ok": passed},
            ],
            "file_reviews": [
                dict(
                    no=no,
                    **digests,
                    output_sha=task + no + body,
                    protected_ok=no != "1" or body != "b",
                    status="ok",
                )
                for no, digests in cases[task]["files"].items()
            ],
            "fields": {
                "target:1": "correct",
                "target:2": "correct" if passed else "wrong_value",
                "protected:1": "wrong_value" if body == "b" else "correct",
                "protected:2": "correct",
            },
        }

    rows.extend([trial("d", "a", 1, False), trial("v", "a", 1, True)])
    for body, bits in [("a", "0011"), ("b", "1010"), ("c", "0011"), ("d", "1111")]:
        for i, bit in enumerate(bits):
            rows.append(trial("r1" if i < 2 else "r2", body, 1 + i % 2, bit == "1"))
    tracks = [
        {
            "round": i,
            "parent": parent,
            "proposal": body,
            "ordinary": body,
            "working": body,
            "best": body,
            "decision": "accept_new_best",
        }
        for i, (parent, body) in enumerate(zip("abcc", "bccd", strict=True), 1)
    ]
    return {
        "cases": cases,
        "seed": "a",
        "tracks": tracks,
        "rows": rows,
        "repeats": 2,
        "first": "b",
        "first_round": 1,
    }


def test_only_post_training_regression_yields_changes_no_delivery_advice():
    source = _receipts()
    result = report(**source)
    assert result == report(**json.loads(json.dumps(source)))
    assert result["baseline"]["development"]["wrong"] == 1
    assert result["baseline"]["validation"]["passed"] == 1
    evidence = result["regression"]
    assert "delivery_risk" not in evidence and "private detail" not in json.dumps(result)
    assert evidence["coverage"]["paired_trials"] == 4
    assert evidence["coverage"]["families"] == 1
    assert evidence["coverage"]["planned_trials"] == 16
    assert evidence["workbooks"]["b"] == {
        "valid_trials": 4,
        "workbook_count": 8,
        "hard_mean": 0.5,
        "soft_mean": 0.75,
        "protected_changes": 4,
    }
    assert evidence["research"]["training_cost"] is None
    assert evidence["research"]["variable_cases"]["first"] == ["r1", "r2"]
    curve = evidence["trajectory"]
    assert curve["best"]["after_second"] == 2
    assert curve["best"]["continuous"] is False
    assert curve["best"]["relapsed_ids"] == [["r1", 1]]
    assert curve["best"]["recovered_after_relapse"] == [["r1", 1]]
    first, second, same, _ = [step["attribution"] for step in curve["rounds"]]
    assert first["new_repairs"] == first["new_harms"] == 1
    assert second["lost_repairs"] == second["restored"] == 1
    assert same["status"] == "same_body"
    # The official score and collateral damage are independent.
    assert first["counts"]["111"] == 1
    assert any("protected:1" in loss["fields"] for loss in first["critical_losses"])


def test_rejected_proposal_is_measured_but_does_not_change_best():
    data = _receipts()
    data["tracks"][-1].update(decision="reject", ordinary="c", best="c", working="c")
    result = report(**data)["regression"]
    assert result["trajectory"]["rounds"][-1]["attribution"]["new_repairs"] == 2
    assert result["research"]["changed_after_second"] is False


@pytest.mark.parametrize(
    "change",
    [
        {"answer_sha": "different"},
        {"input_sha": "different"},
        {"grader_sha": "different"},
        {"body_sha": "different"},
        {"hard": 0},
        {"soft": 0.1},
        {"n_pass": 0},
        {"n_cases": 1},
        {"llm_ok": False},
        {"code_ok": False},
        {"n_exec_pass": 1},
        {"hard": True},
        {"cases": None},
        {"file_reviews": None},
        {"repeat": True},
        {"fields": {}},
        {"cases": [{"no": "1", "stage": "eval", "ok": True}] * 2},
    ],
)
def test_untrusted_final_trial_never_proves_a_gain(change):
    data = _receipts()
    data["rows"][-1].update(change)
    regression = report(**data)["regression"]
    assert regression["issues"]
    assert regression["coverage"]["status"] == "unmeasured"
    assert regression["research"]["after_second"] is None


@pytest.mark.parametrize("field", ["family", "input_sha"])
def test_no_cross_partition_leakage(field):
    data = _receipts()
    data["cases"]["r1"][field] = " VALIDATION " if field == "family" else "input-d"
    with pytest.raises(ValueError, match="family|分区"):
        report(**data)


def test_failures_duplicates_and_aborted_execution_do_not_become_business_outcomes():
    data = _receipts()
    data["rows"][0].update(exec_ok=False, fail_reason="exec-error", fields={})
    data["rows"].append(data["rows"][-1])
    result = report(**data)
    assert result["baseline"]["development"]["wrong"] is None
    assert result["baseline"]["development"]["invalid"] == 1
    assert result["regression"]["research"]["direction"] is None
    data["rows"] = data["rows"][:1]
    interrupted = report(**data, interrupted=True)
    assert interrupted["baseline"]["validation"]["missing"] == 1
    assert interrupted["regression"]["coverage"]["reason"] == "interrupted"
    assert interrupted["regression"]["workbooks"]["d"]["soft_mean"] is None


@pytest.mark.parametrize(
    "fault",
    ["workbook_input", "workbook_reference", "damage", "corrupt", "missing", "trace", "exception"],
)
def test_bad_intermediate_workbook_does_not_create_a_false_recurrence(fault):
    data = _receipts()
    row = data["rows"][6]
    file = row["file_reviews"][0]
    if fault == "workbook_input":
        file["input_sha"] = "different"
    elif fault == "workbook_reference":
        file["answer_sha"] = "different"
    elif fault == "damage":
        file["protected_ok"] = True
    elif fault in ("missing", "corrupt"):
        file["status"] = fault
    elif fault == "trace":
        row["trace"] = data["rows"][0]["trace"]
    else:
        row["cases"][0]["reason"] = "eval-exception: invalid source"
    out = report(**data)
    assert out["regression"]["coverage"]["status"] == "partial"
    assert out["regression"]["trajectory"]["best"]["relapsed_ids"] is None
    assert out["regression"]["research"]["final_minus"]["first"] is None
    assert out["regression"]["research"]["after_second"] == 2


@pytest.mark.parametrize(
    "fault", ["wrong_parent", "wrong_first", "wrong_ordinary", "wrong_best", "locked_rows"]
)
def test_unknown_trajectory_and_out_of_scope_rows_are_rejected(fault):
    data = _receipts()
    if fault == "wrong_parent":
        data["tracks"][1]["parent"] = "a"
    elif fault == "wrong_first":
        data["first"] = "d"
    elif fault == "wrong_ordinary":
        data["tracks"][0]["ordinary"] = "a"
    elif fault == "wrong_best":
        data["tracks"][0]["best"] = "unknown"
    else:
        data["rows"][-1]["partition"] = "locked_test"
    with pytest.raises(ValueError):
        report(**data)


def test_slow_update_uses_ordinary_as_parent_and_is_separate_from_best():
    data = _receipts()
    data["tracks"][0].update(update_kind="slow_update", working="c")
    data["tracks"][1].update(parent="c")
    rounds = report(**data)["regression"]["trajectory"]["rounds"]
    assert rounds[0]["slow_attribution"]["lost_repairs"] == 1
    assert rounds[1]["attribution"]["status"] == "same_body"


def test_unknown_file_status_does_not_manufacture_a_failure():
    from packages.evaluation.spreadsheet_report import workbook_fields

    outcomes = [
        {"no": "1", "stage": "eval", "ok": False},
        {"no": "2", "stage": "exec", "ok": False},
    ]
    reviews = [{"no": "1", "protected_ok": True}, {"no": "2", "protected_ok": None}]
    assert workbook_fields(outcomes, reviews) == {
        "target:1": "wrong_value",
        "protected:1": "correct",
    }


def test_missing_rejected_proposal_does_not_hide_partial_coverage_or_erase_measured_best():
    data = _receipts()
    data["tracks"][-1].update(decision="reject", ordinary="c", best="c", working="c")
    data["rows"].pop()
    result = report(**data)["regression"]
    assert result["coverage"]["status"] == "partial"
    assert result["trajectory"]["rounds"][-1]["attribution"]["status"] == "unmeasured"
    assert result["research"]["final_minus"]["original"]["net"] == 0
