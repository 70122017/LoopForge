"""Historical selection diagnostics must not promote candidates or fetch missing answers."""

import json
import socket
from collections import Counter
from pathlib import Path

import pytest

from packages.benchmark.skillopt_refund import StopSearch
from scripts import iteration_selection as audit


@pytest.fixture(scope="module")
def report():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", lambda *_: pytest.fail("network during replay"))
        return audit.audit()


def test_late_rejections_and_clean_delivery_are_separate(report):
    rows = report["matched"]
    assert len(rows) == 16
    assert len({(r["business"], r["key"]) for r in rows}) == 15
    assert not any(r["vs"]["seed"]["clean"] for r in rows)
    late = [r for r in rows if r["round"] > 2 and r["changed"] and r["action"] == "reject"]
    assert len(late) == 6
    assert [
        (r["business"], r["proposal"], r["vs"]["parent"]["net"])
        for r in late
        if r["vs"]["parent"]["net"] > 0
    ] == [("rental", "official-3", 6), ("rental", "official-4", 5), ("airing", "official-4", 3)]
    r = next(r for r in late if r["proposal"] == "official-3")
    assert r["validation_harmed"] == ["V01", "V03", "V11"]
    d = r["vs"]["parent"]
    assert (len(d["fixed"]), len(d["harmed"]), d["lost_fields"]) == (10, 4, 16)
    assert d["by_repeat"] == [3, 3] and d["by_panel"] == [0, 6]
    assert r["vs"]["seed"]["net"] == 9 and r["vs"]["final"]["net"] == 6
    assert all(
        sum(v["by_repeat"]) == sum(v["by_panel"]) == v["net"]
        for r in rows
        for v in r["vs"].values()
    )


def test_ties_and_aliases_do_not_inflate_pair_evidence(report):
    assert sum((Counter(x) for x in report["pairs"].values()), Counter()) == {
        "agree": 8,
        "reverse": 8,
        "validation_tie": 3,
        "diagnostic_tie": 2,
    }
    ties = [r for r in report["matched"] if r["before"] == r["validation"] and r["changed"]]
    assert len(ties) == 3 and all(r["validation_fixed"] and r["validation_harmed"] for r in ties)
    repeat = next(
        r for r in report["matched"] if r["business"] == "airing" and r["proposal"] == "direct-3"
    )
    assert repeat["key"] == repeat["parent"] == "direct-2" and not repeat["changed"]


def test_v3_admission_is_not_delivery_or_an_unmeasured_zero(report):
    late = [r for r in report["v3"] if r["round"] > 2]
    assert Counter((r["evidence"], r["changed"]) for r in late) == {
        ("skipped", None): 1,
        ("unknown", True): 13,
        ("measured", False): 6,
    }
    changed = [r for r in late if r["changed"]]
    assert len({r["digest"] for r in changed}) == 13
    assert sum(r["validation"] is None for r in changed) == 2
    assert sum(r["action"] == "selected" for r in changed) == 4
    assert not any(r["recommended"] or r["tested_as"] for r in changed)
    assert Counter(r["attribution"]["status"] for r in late) == {
        "unmeasured": 13,
        "no_proposal": 1,
        "same_body": 6,
    }
    measured = [r["attribution"] for r in report["v3"] if r["attribution"]["status"] == "measured"]
    assert measured and all(sum(t["counts"].values()) == 64 for t in measured)


def test_actual_feedback_at_each_stage(report):
    rows = report["feedback"]
    messages = [m for r in rows for m in r["messages"]]
    assert len(rows) == 48 and len(messages) == 155
    assert all(
        {q for m in r["messages"] for q in m["examples"]} == set(r["batch"])
        and len(r["batch"]) == 16
        for r in rows
    )
    assert all(not m["examples"] for m in messages if m["stage"] in ("merge", "rewrite"))
    assert (
        sum(r["selected"] for r in rows)
        == sum(m["instructions_present"] or 0 for m in messages)
        == 50
    )
    assert sum(len(r["trial_relapses"] or []) for r in rows) == 5
    r = next(
        r
        for r in rows
        if r["cohort"] == "matched"
        and r["arm"] == "official"
        and r["business"] == "rental"
        and r["round"] == 3
    )
    assert r["trial_relapses"] == ["D12"] and "D12" not in r["batch"]
    assert r["messages"][-1]["relapse_ids_present"] == ["D12"]
    assert r["messages"][-1]["history"] and r["messages"][-1]["request"] == 186


def test_incomplete_and_modified_inputs_fail_closed():
    raw = audit.receipts(audit.pool.ARCHIVE)
    raw["rows"].pop()
    with pytest.raises(StopSearch, match="receipt or plan drift"):
        audit.diagnostic_panels({}, raw)
    record = audit.receipts(audit.pool.SOURCE)
    run = record["results"]["rental"]["direct"]
    task = record["plan"]["tasks"]["rental"]
    row = next(r for r in run["receipts"] if r["role"] == "optimizer")
    row["editor_input"]["messages"][0]["content"] += "!"
    with pytest.raises(StopSearch, match="editor fingerprint"):
        audit.feedback("matched", "rental", task, "direct", run)
    run["receipts"].remove(next(r for r in run["receipts"] if r["case"] == "V01"))
    with pytest.raises(StopSearch, match="incomplete validation"):
        audit.validation_sets(task, run)


def test_export_preserves_frozen_record(tmp_path, report):
    folder = tmp_path / "out"
    audit.export(folder, report)
    assert json.loads((folder / "audit.json").read_text()) == json.loads(json.dumps(report))
    for file, size in (("selection", 16), ("v3", 40), ("feedback", 155)):
        assert len((folder / (file + ".tsv")).read_text().splitlines()) == size + 1
    with pytest.raises(FileExistsError):
        audit.export(folder, report)


def test_unmodified_old_report_still_exports_and_keeps_all_historical_results(tmp_path, report):
    old = audit.load(Path("docs/checkpoints/2026-12-29/iteration-selection-01/audit.json"))
    audit.export(tmp_path / "legacy", old)
    assert audit.load(tmp_path / "legacy/audit.json") == old

    def compare(historical, current):
        if isinstance(historical, dict):
            for k, v in historical.items():
                compare(v, current[k])
        elif isinstance(historical, list):
            for a, b in zip(historical, current, strict=True):
                compare(a, b)
        else:
            assert historical == current

    compare(old, json.loads(json.dumps(report)))


def test_history_lists_old_error_instead_of_latest_trial_error(report):
    trace = report["relapse_evidence"]["rental-official"]["D12"]
    assert [x["request"] for x in trace["answers"]] == [24, 48, 115, 198, 298]
    assert trace["answers"][1]["wrong_fields"] == []
    original = trace["answers"][0]["wrong_fields"]
    assert set(original) == {"处理", "排队"}
    assert all(
        set(x["wrong_fields"]) - set(original) == {"发运", "快线"} for x in trace["answers"][2:]
    )
    history = trace["later_history"]
    assert {186, 286} <= {x["request"] for x in history}
    assert all(x["listed_fields"] == original for x in history)
