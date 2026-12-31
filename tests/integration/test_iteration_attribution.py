"""P0 attribution: compare scored observations, never adjacent proposal numbers."""

from dataclasses import replace
from itertools import product

import pytest

from packages.evaluation import iteration_report as report
from packages.evaluation.comparison import EvaluationResult, TrialKey
from scripts import iteration_selection


def panels():
    rows = {name: {} for name in ("seed", "parent", "proposal")}
    for i, bits in enumerate(product((False, True), repeat=3)):
        uid, repeat = str(i // 2), i % 2 + 1
        for name, passed in zip(rows, bits, strict=True):
            key = TrialKey("books", "locked_test", uid, repeat, name)
            rows[name][uid, repeat] = EvaluationResult(
                key,
                f"contract-{uid}-{repeat}-{name}",
                passed,
                fields={"risk": "wrong_value" if i == 0 and name == "proposal" else "correct"},
                grader_sha="grading",
                answer_sha=uid,
            )
    return rows


def diagnose(rows, parent="parent", proposal="proposal"):
    return report.three_version(rows, "seed", parent, proposal, ["risk"], questions=4, repeats=2)


def test_all_eight_and_field_loss_despite_same_whole_grade():
    result = diagnose(panels())
    assert result["status"] == "measured"
    assert result["counts"] == {format(i, "03b"): 1 for i in range(8)}
    assert (
        result["new_repairs"],
        result["restored"],
        result["lost_repairs"],
        result["new_harms"],
        result["unchanged"],
    ) == (1, 1, 1, 1, 4)
    assert result["critical_losses"] == [{"case": "0", "repeat": 1, "fields": ["risk"]}]


def test_same_body_absent_and_not_proposed_are_not_zero_gain_estimates():
    rows = panels()
    assert diagnose(rows, proposal="parent")["status"] == "same_body"
    assert diagnose(rows, proposal=None)["status"] == "no_proposal"
    for key in rows:
        out = diagnose({k: panel for k, panel in rows.items() if k != key})
        assert out["status"] == "unmeasured" and out.get("counts") is None


@pytest.mark.parametrize(
    "fault",
    ["missing", "business", "repeat", "candidate", "partition", "answer", "grader", "failed"],
)
def test_unpairable_trial_cannot_be_counted(fault):
    rows = panels()
    k = ("1", 2)
    panel = rows["parent"]
    row = panel[k]
    if fault == "missing":
        del panel[k]
    elif fault in ("answer", "grader"):
        panel[k] = replace(row, **{fault + "_sha": "mismatch"})
    elif fault == "failed":
        panel[k] = replace(row, status="failed")
    else:
        panel[k] = replace(
            row, key=replace(row.key, **{fault: 1 if fault == "repeat" else "other"})
        )
    with pytest.raises(ValueError, match="unpaired|incompatible"):
        diagnose(rows)


def test_duplicate_trial_cannot_replace_a_repeat():
    from dataclasses import asdict

    row = asdict(panels()["seed"]["0", 1])
    with pytest.raises(ValueError, match="duplicate"):
        report.observations([row, row])


def test_legacy_rejected_proposal_and_same_text(tmp_path):
    audit = iteration_selection.audit()
    row = next(
        v for v in audit["matched"] if v["business"] == "rental" and v["proposal"] == "official-3"
    )
    assert row["parent"] == "official-1" and row["action"] == "reject"
    x = row["attribution"]
    assert x["counts"] == {
        "000": 30,
        "001": 4,
        "010": 3,
        "011": 7,
        "100": 1,
        "101": 6,
        "110": 1,
        "111": 12,
    }
    assert (x["new_repairs"], x["restored"], x["lost_repairs"], x["new_harms"], x["unchanged"]) == (
        4,
        6,
        3,
        1,
        50,
    )
    assert (
        sum(len(c["fields"]) for c in x["critical_losses"])
        == row["vs"]["parent"]["lost_fields"]
        == 16
    )
    unchanged = next(v for v in audit["matched"] if not v["changed"])
    assert unchanged["attribution"]["status"] == "same_body"
    folder = tmp_path / "out"
    iteration_selection.export(folder, audit)
    assert "new_repairs" in (folder / "selection.tsv").read_text().splitlines()[0]
