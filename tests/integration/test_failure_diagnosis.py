"""Historical Failure Only paths, no provider, no held-out cases."""

import asyncio
from collections import Counter

import httpx
import pytest

from packages.benchmark import failure_diagnosis as review
from packages.benchmark.materials import load


def test_reproduce_offline(monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("no provider allowed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    report = asyncio.run(review.diagnose())
    assert report == load(review.REPORT)
    assert review.table(report) == review.TABLE.read_text()
    assert sum(r["receipts"] for r in report.values()) == 1541
    counts = Counter()
    for r in report.values():
        counts.update(r["prior_outcomes"])
        assert r["totals"]["prior_residual_working_errors"] == r["totals"]["prior_residual_paired"]
        assert r["totals"]["selected"] == r["totals"]["applied"]
    assert counts == {
        "fixed": 19,
        "still_right": 4,
        "never": 18,
        "rejected_only": 2,
        "lost_after_accept": 5,
    }


def test_rejection_and_invalid_response_are_distinct():
    r = load(review.REPORT)["course-on"]
    for step in r["steps"][2:4]:
        assert step["candidate"] is None
        assert step["calls"][0]["issue"]["code"] == "invalid_json"
        assert step["decision"] == "skip_no_patches"
    last = r["steps"][-1]
    assert last["validation"]["fixed"] == ["V04", "V16"]
    assert last["validation"]["regressed"] == ["V07", "V13", "V14", "V15"]
    for key in ("D17/复核", "D24/复核"):
        assert r["fields"][key]["correct_candidates"] == [6]
        assert key in last["kept_errors"] and key not in last["candidate_errors"]


def test_working_note_is_not_the_candidate():
    d = load(review.REPORT)
    for arm in ("print-off", "print-on"):
        step = d[arm]["steps"][1]
        assert "D21/复核" in step["parent_to_working"]["lost"]
        assert "D21/复核" not in step["working_to_candidate"]["lost"]
        assert "补印" in step["working_appendix"]
        assert any(["D21", "D22", ["复核"]] in c.get("pairs", []) for c in step["calls"])
    s = d["print-on"]["steps"][1]
    assert s["calls"][0]["matches"][1] == [1] and 1 in s["selected"]
    assert s["calls"][0]["proposals"][1]["content"] == s["pool"][1]["content"]


def test_quantity_rule_and_output_are_distinct():
    import gzip
    import json

    with gzip.open(review.ROOT / "receipts.json.gz") as stream:
        data = json.load(stream)
    task = data["plan"]["tasks"]["print"]
    assert json.loads(task["cases"]["D18"]["expected_answer"])["合格"] == 13
    for r in data["results"]["print"]["search"].values():
        versions = r["versions"]
        assert len(versions) == 6
        for version in versions.values():
            assert "合格量 = 已印数 − 不合格件数 + 已修复合格件数" in version
            answers = [
                x
                for x in r["receipts"]
                if x["case"] == "D18" and x["system_sha"] == review.digest(version)
            ]
            assert len(answers) == 1
            assert json.loads(answers[0]["content"])["合格"] == 12


def test_merger_and_ranking_examples():
    d = load(review.REPORT)
    first = d["print-on"]["steps"][0]
    assert first["calls"][1]["receipt"] == 42
    assert "动作需要补印且订单为加急" in first["calls"][1]["proposals"][2]["content"]
    assert "订单可执行（非停止、非等签）且为加急" in first["pool"][2]["content"]
    assert 2 in first["selected"]
    fourth = d["course-off"]["steps"][3]
    assert fourth["calls"][0]["receipt"] == 257
    assert fourth["calls"][0]["matches"] == [[0], [1]]
    assert fourth["selected"] == [2, 3]
