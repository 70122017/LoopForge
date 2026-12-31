"""Offline regression for skill file fields and the final OpenCode message."""

import json
import runpy

import pytest

from scripts import skill_delivery as check
from scripts import skill_execution as suite

ARCHIVE = suite.RECHECK.with_name("skill-delivery-01")
RECEIPTS = suite.RECHECK / "live/receipts.json"


def record():
    return next(
        r
        for r in json.loads(RECEIPTS.read_text())["records"]
        if (r["case"], r["arm"], r["repeat"]) == ("r01", "C", 2)
    )


def test_reproduce_offline(tmp_path):
    data = json.loads((ARCHIVE / "replies.json").read_text())
    assert check.sha(RECEIPTS.read_bytes()) == data["receipts_sha256"]
    assert len(data["replies"]) == 48
    out = tmp_path / "report"
    summary = check.export(RECEIPTS, data["replies"], out)
    for name in ("summary.json", "fields.tsv", "pairs.tsv", "trials.json", "replies.json"):
        assert (out / name).read_bytes() == (ARCHIVE / name).read_bytes()
    assert [summary[k]["grades"]["correct"] for k in "ABC"] == [26, 42, 42]
    assert [summary[k]["positive_only"]["grades"]["correct"] for k in "ABC"] == [14, 30, 30]
    assert summary["all"]["fields"] == 156
    assert summary["all"]["full_match_but_wrong"] == 8
    assert summary["all"]["passed"] == 35
    assert summary["all"]["replies"] == {
        "full_match": 39,
        "partial_match": 4,
        "no_claim": 3,
        "ambiguous": 1,
        "conflict": 1,
    }
    assert summary["paired_fields"]["B->C"] == {
        "comparable": 16,
        "fixed": 4,
        "harmed": 4,
        "fixed_both_failed": 1,
        "harmed_both_failed": 1,
    }
    rows = json.loads((out / "trials.json").read_text())
    first = rows["rental/C/r01/1"]
    assert {k for k, v in first["fields"].items() if v["claim"] == "conflict"} == {
        "处理",
        "发运",
        "排队",
        "复查",
    }
    assert not first["passed"] and first["fields"]["发运"]["said"] == 5
    assert first["fields"]["发运"]["file"] == 9
    second = rows["rental/C/r01/2"]
    assert second["passed"] and second["writes"] == 2
    assert second["fields"]["发运"]["claim"] == "match"
    assert rows["airing/A/a01/2"]["fields"]["处理"]["claim"] == "ambiguous"
    assert rows["airing/C/a01/1"]["reply"] == "full_match" and not rows["airing/C/a01/1"]["passed"]


def test_cross_check_audited_subset():
    audit = json.loads(
        (suite.RECHECK.with_name("skill-execution-audit-01") / "evidence.json").read_text()
    )
    replies = json.loads((ARCHIVE / "replies.json").read_text())["replies"]
    for t in audit["trials"]:
        (reply,) = [v for v in replies.values() if v["trace_sha"] == t["log_sha256"]]
        assert reply["final_text"] == t["final_text"]


def test_snapshot(tmp_path, monkeypatch):
    name = suite.build(tmp_path, "rental", "C", snapshot=True)
    stage = tmp_path / name / "evals"
    workspace = tmp_path / "workspace"
    path = workspace / "input/r01"
    path.mkdir(parents=True)
    (path / "request.json").write_bytes((stage / "files/r01/request.json").read_bytes())
    reward = tmp_path / "reward.json"
    monkeypatch.setenv("HARBOR_WORKSPACE_DIR", str(workspace))
    monkeypatch.setenv("HARBOR_REWARD_JSON", str(reward))
    r = record()
    for e in [e for e in r["events"] if e["tool"] == "write"]:
        (workspace / "result.json").write_text(e["content"])
        runpy.run_path(str(stage / "grader.py"), run_name="__main__")
        digest = (tmp_path / "delivery.sha256").read_text()
        scored = check.score(r, suite.CASES["rental"]["cases"][0][-1], {"file_sha256": digest})
        if e == r["events"][-1]:
            assert scored["source"] == "verified_write" and scored["reply"] == "missing_reply"
            assert json.loads(reward.read_text())["overall"] == 1
        else:
            assert scored["source"] == "digest_mismatch" and not scored["fields"]
            assert json.loads(reward.read_text())["overall"] == 0


@pytest.mark.parametrize(
    ("raw", "grade"),
    [
        ('{"快线":1}', "wrong_type"),
        ('{"快线":false}', "wrong_value"),
        ("{}", "missing"),
        ('{"快线":false,"快线":true}', "invalid_object"),
        ("[]", "invalid_object"),
        ('{"快线":true,"extra":2}', "correct"),
    ],
)
def test_schema(raw, grade):
    r = record()
    r["events"][-1]["content"] = raw
    r["reward"].update(overall=0, correct_file=0)
    result = check.score(r, {"快线": True}, {"final_text": "已写入。"})
    assert result["fields"]["快线"]["grade"] == grade
    assert not result["passed"]
    if "extra" in raw:
        assert result["extra"] == ["extra"]


def test_last_successful_write_and_unavailable():
    r = record()
    r["events"].append(dict(r["events"][-1], success=False, content="{}"))
    gold = suite.CASES["rental"]["cases"][0][-1]
    result = check.score(r, gold, {"final_text": "已写入。"})
    assert result["fields"]["发运"]["file"] == 5 and result["reply"] == "no_claim"
    assert not result["passed"]
    assert check.score(dict(r, error="timeout"), gold, {})["fields"] == {}
    r["reward"]["correct_file"] = 0
    assert check.score(r, gold, {})["source"] == "verifier_mismatch"


def test_claims_are_not_inferred_from_gold():
    assert check.extract("发运 5 台，排队 0 台。", ["发运", "排队"]) == (
        {"发运": 5, "排队": 0},
        set(),
    )
    assert check.extract("发运 5 台，发运 9 台。", ["发运"]) == ({}, {"发运"})
    assert check.extract("若发运9台，可能放行。", ["发运", "处理"]) == ({}, set())
    assert check.extract('{"发运":5,"发运":9}', ["发运"]) == ({}, {"发运"})
    assert check.extract('{"单号":"00742"}', ["单号"]) == ({"单号": "00742"}, set())
    assert check.extract("不加标，需复审。", ["加标", "复审"]) == (
        {"加标": False, "复审": True},
        set(),
    )


def test_only_final_message():
    def event(kind, mid, **kwargs):
        return json.dumps({"type": kind, "part": {"messageID": mid, **kwargs}})

    log = "\n".join(
        [
            event("text", 1, text="发运 9 台"),
            event("step_finish", 1, reason="tool-calls"),
            event("text", 2, text="发运 5 台"),
        ]
    )
    assert check.final_text(log) is None
    assert check.final_text(log + "\n" + event("step_finish", 2, reason="stop")) == "发运 5 台"
    assert check.final_text(log + "\n" + event("step_finish", 3, reason="stop")) is None


def test_trace_pairing():
    data = json.loads(RECEIPTS.read_text())
    with pytest.raises(ValueError, match="unmatched trial"):
        check.analyze(data, {check.trial_id(record()): {"trace_sha": "incorrect"}})
