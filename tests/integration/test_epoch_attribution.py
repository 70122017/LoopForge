"""Audit fixed evidence only. No live training, generated candidates or test questions."""

import json

import pytest

from packages.benchmark import epoch_attribution as audit
from packages.benchmark.finqa_g02_search import StopSearch

pytest.importorskip("skillopt")


@pytest.fixture(scope="module")
def report():
    return audit.audit()


def test_reproduces_review_and_previous_counts(report):
    assert report == json.loads(audit.REPORT.read_text())
    assert len(report["events"]) == 38
    summary = report["summary"]["all"]
    assert (summary["events"], summary["fields"], summary["unique_cases"]) == (111, 141, 25)
    assert (summary["sent"], summary["unrecovered_after_feedback"]) == (109, 57)
    assert sum(x["events"] for x in summary["overlapping"].values()) > summary["events"]
    assert all(r["case"].startswith("D") for v in report["events"].values() for r in v["rows"])


def test_ordinary_and_slow_are_distinct(report):
    event = report["events"]["epoch-pairs/print-41-C-4-slow"]
    (row,) = event["rows"]
    assert row["case"] == "D03" and row["labels"] == ["A", "C", "E"]
    assert row["receipts_parent_child_final"][1] == 248
    assert 278 in event["optimizer_receipts_by_step"]["5"]
    assert row["next_failure_step"] == 5 and row["still_lost"] == ["复核"]
    missing = [
        (k, r["case"])
        for k, v in report["events"].items()
        for r in v["rows"]
        if r["next_failure_step"] is None
    ]
    assert sorted(missing) == [
        (f"epoch-repeat/print-41-C-{step}-ordinary", "D14") for step in (2, 4)
    ]


def test_identical_wrong_value_can_have_different_evidence(report):
    def labels(tag):
        rows = report["events"][f"epoch-pairs/print-{tag}-ordinary"]["rows"]
        return next(r["labels"] for r in rows if r["case"] == "D05")

    assert labels("17-B-3") == ["B"]
    assert labels("17-C-1") == ["D"]


def test_reject_wrong_body_and_missing_annotations(monkeypatch, tmp_path):
    history = audit.epoch_reflection.training_only(audit.epoch_reflection.ARCHIVES[-1])
    run = history["results"]["print"]["search"]["41-C"]
    run["versions"]["5"] += " altered"
    with pytest.raises(StopSearch, match="wrong train body"):
        audit.development(run, history["plan"]["tasks"]["print"])
    notes = json.loads(audit.NOTES.read_text())
    notes["epoch-pairs/print-41-C-4-slow"] = []
    path = tmp_path / "notes.json"
    path.write_text(json.dumps(notes))
    monkeypatch.setattr(audit, "NOTES", path)
    with pytest.raises(StopSearch, match="incomplete or duplicate review"):
        audit.audit()
