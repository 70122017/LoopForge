"""Offline P0 replay and injected faults against independent expected keys."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from scripts import skill_delivery as delivery
from scripts import skill_report as report

BASE = report.BASE / "docs/checkpoints/2026-12-28"
ARCHIVE = BASE / "skill-execution-02/live/receipts.json"


@pytest.fixture()
def archive():
    return json.loads(ARCHIVE.read_text()), json.loads(
        (BASE / "skill-delivery-01/replies.json").read_text()
    )["replies"]


def test_complete(archive, tmp_path):
    data, replies = archive
    summary = delivery.export(ARCHIVE, replies, tmp_path / "full")
    checks = json.loads((tmp_path / "full/integrity.json").read_text())
    assert checks["complete"] and checks["issues"] == []
    assert checks["planned"] == checks["valid"] == 48 and checks["passed"] == 35
    assert checks["field_micro"] == 110 / 156 and checks["field_macro"] != checks["field_micro"]
    for row, r in zip(checks["observations"], data["records"], strict=True):
        assert row["passed"] == report.classify(r)["passed"]
        assert row["reply"] and row["trace"] == r["trace_sha"]
    assert checks["usage"]["calls"] == len(data["usage"])
    assert checks["usage"]["micro_cny"] == sum(r["micro_cny"] for r in data["records"])
    assert summary["all"]["passed"] == 35 and len(checks["strata"]) == 12
    assert data == json.loads(ARCHIVE.read_text())


def test_missing_triplet_keeps_denominator(archive, tmp_path):
    data, replies = archive
    data["records"] = [r for r in data["records"] if (r["case"], r["repeat"]) != ("r01", 1)]
    subset = {report.trial_id(r): replies[report.trial_id(r)] for r in data["records"]}
    path = tmp_path / "missing.json"
    path.write_text(json.dumps(data))
    folder = tmp_path / "partial"
    with pytest.raises(ValueError, match="incomplete evaluation"):
        delivery.export(path, subset, folder)
    assert not (folder / "summary.json").exists()
    result = json.loads((folder / "integrity.json").read_text())
    assert not result["complete"] and result["planned"] == 48
    assert result["received"] == result["valid"] == 45 and result["fields"] == 141
    assert {e["key"]["candidate"] for e in result["issues"]} == set("ABC")
    assert all(i["status"] == "missing" and i["key"]["case"] == "r01" for i in result["issues"])
    assert all(p["comparable"] == 15 and p["planned"] == 16 for p in result["comparisons"])


@pytest.mark.parametrize("arms", [("B",), ("B", "C")])
def test_select_explicitly(archive, tmp_path, arms):
    data, replies = archive
    plan = report.suite_plan(arms)
    out = tmp_path / "out"
    result = delivery.export(ARCHIVE, replies, out, plan, select=True)
    data["records"] = [r for r in data["records"] if r["arm"] in arms]
    old = report.save(data, tmp_path / "old", plan)
    assert result["all"]["trials"] == 16 * len(arms)
    if len(arms) == 1:
        assert not result["paired_fields"] and not (out / "pairs.tsv").exists()
        assert set(old["all"]) == {"B"}
    else:
        assert result["paired_fields"] == {
            "B->C": {
                "comparable": 16,
                "fixed": 4,
                "harmed": 4,
                "fixed_both_failed": 1,
                "harmed_both_failed": 1,
            }
        }
        assert sum(old["all"]["B->C"].values()) == 16


def test_four_candidates_explicit_edges(archive, tmp_path):
    data, replies = archive
    original = report.suite_plan()
    new = replace(original.candidates[1], id="branch-01", parent="B", round=1)
    plan = replace(
        original,
        candidates=(*original.candidates, new),
        comparisons=(("branch-01", "C"), ("B", "branch-01")),
    )
    for domain in report.CASES:
        data["versions"][domain + "-branch-01"] = new.bodies[domain]
    for r in list(data["records"]):
        if r["arm"] == "B":
            clone = deepcopy(r)
            clone["input_sha"] = next(c.input_sha for c in plan.cases if c.case == r["case"])
            clone.update(arm="branch-01", trace_sha=report.sha(r["trace_sha"].encode()))
            replies[report.trial_id(clone)] = dict(
                replies[report.trial_id(r)], trace_sha=clone["trace_sha"]
            )
            data["records"].insert(0, clone)
    summary, rows, pairs = delivery.analyze(data, replies, plan)
    assert len(rows) == 64 and len(pairs) == 32
    assert summary["paired_fields"]["B->branch-01"]["fixed"] == 0
    assert summary["paired_fields"]["branch-01->C"]["harmed"] == 4
    assert report.save(data, tmp_path / "legacy", plan)["all"]["B->branch-01"] == {"unchanged": 16}


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"arm": "ghost"}, "unexpected"),
        ({"repeat": 3}, "unexpected"),
        ({"repeat": True}, "unexpected"),
        ({"body_sha": "wrong"}, "mismatch"),
        ({"input_sha": "wrong"}, "mismatch"),
        ({"answer_sha": "wrong"}, "mismatch"),
        ({"grader": "wrong"}, "mismatch"),
        ({"error": "Timeout"}, "failed"),
        ({"trace_sha": None}, "missing_evidence"),
        ({"events": []}, "missing_evidence"),
        ({"trace_sha": "wrong"}, "mismatch"),
    ],
)
def test_broken_rows(archive, change, status):
    data, replies = archive
    data["records"][0].update(change)
    result = report.audit(data, report.suite_plan(), replies)[0].summary()
    assert result["valid"] == 47 and not result["complete"]
    assert status in {i["status"] for i in result["issues"]}


def test_evidence_and_duplicates(archive):
    data, replies = archive
    plan = report.suite_plan()

    def check(status, n):
        checked = report.audit(data, plan, replies)[0]
        assert len(checked.valid) == n and status in {i["status"] for i in checked.issues}

    first = data["records"][0]
    log = replies.pop(report.trial_id(first))
    check("missing_evidence", 47)
    replies[report.trial_id(first)] = log
    data["records"].append(first)
    check("duplicate", 47)
    data["records"].pop()
    old = first["trace_sha"]
    first["trace_sha"] = data["records"][1]["trace_sha"]
    check("duplicate_trace", 46)
    first["trace_sha"] = old
    first["arm"] = "B"
    check("duplicate", 46)
    first["arm"] = "A"
    log["file_sha256"] = "wrong"
    check("mismatch", 47)
    log["file_sha256"] = None
    data["official"]["rental-B"]["dataset_digest"] = "wrong"
    check("mismatch", 32)


def test_earlier_gateway_failures_remain_incomplete():
    old = json.loads((BASE / "skill-execution-01/live/receipts.json").read_text())
    summary = report.audit(old, report.suite_plan())[0].summary()
    assert not summary["complete"] and summary["valid"] == 45
    assert [i["status"] for i in summary["issues"]] == ["failed"] * 3


@pytest.mark.parametrize("key", ["case", "trace_sha", "reward", "events", "seconds", "input"])
def test_incomplete_payload_never_looks_like_a_wrong_answer(archive, key):
    data, replies = archive
    del data["records"][0][key]
    result = report.audit(data, report.suite_plan(), replies)[0].summary()
    assert not result["complete"] and result["valid"] == 47


def test_do_not_overwrite_receipts(archive, tmp_path):
    data, _ = archive
    (tmp_path / "receipts.json").write_text("untouched")
    with pytest.raises(FileExistsError):
        report.save(data, tmp_path)
    assert (tmp_path / "receipts.json").read_text() == "untouched"


def test_mismatched_task_and_log(archive):
    data, replies = archive
    plan = report.suite_plan()
    records = data["records"]
    a, b = map(report.trial_id, records[:2])
    replies[a], replies[b] = replies[b], replies[a]
    checked = report.audit(data, plan, replies)[0]
    assert len(checked.valid) == 46 and {i["reason"] for i in checked.issues} == {
        "unmatched trial log"
    }
    data["model"] = "wrong"
    assert not report.audit(data, plan, replies)[0].valid


def test_exchanged_candidates_cannot_pass_by_swapping_replies_too(archive):
    data, replies = archive
    x, y = [
        r
        for r in data["records"]
        if r["arm"] in ("B", "C") and r["case"] == "r01" and r["repeat"] == 2
    ]
    a, b = report.trial_id(x), report.trial_id(y)
    x["arm"], y["arm"] = y["arm"], x["arm"]
    replies[a], replies[b] = replies[b], replies[a]
    checked = report.audit(data, report.suite_plan(), replies)[0]
    assert len(checked.valid) == 46 and {i["reason"] for i in checked.issues} == {"job_usage"}
