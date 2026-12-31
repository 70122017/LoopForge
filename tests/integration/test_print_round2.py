"""Exercise the resume boundary and local accounting without any model network."""

import asyncio
import gzip
import json

import httpx
import pytest

from packages.benchmark import print_round2 as run
from packages.benchmark import print_round2_review as review
from packages.benchmark.finqa_g02_search import StopSearch


def test_offline_continuation(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    sim = asyncio.run(run.run(tmp_path / "mock"))
    summary = review.audit(sim)
    assert summary["requests"] == len(sim["receipts"])
    assert summary["first"]["D"]["regressed"] == ["D03", "D21"]
    assert len(summary["first"]["D"]["fixed"]) == 9
    assert len(summary["first"]["D"]["lost_fields"]) == 6
    assert summary["feedback"]["working"]["still_regressed"] == ["D3", "D21"]
    assert sim["trace"]["attempts"][1]["parent_candidate_id"] == 1
    assert sim["receipts"][0]["n"] == 510
    assert sim["receipts"][0]["request_sha256"] == run.protocol()["next_request"]
    assert sim["stopped_before_third"]
    sim["receipts"][0]["step"] = 3
    with pytest.raises(StopSearch, match="wrong parent"):
        review.audit(sim)


def test_archived_second_step(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    record = json.loads(gzip.decompress((run.ARCHIVE / "receipts.json.gz").read_bytes()))
    assert record["plan"] == run.protocol()
    result = record["result"]
    archived = review.audit(result)
    assert archived == json.loads((run.ARCHIVE / "summary.json").read_text())
    rerun = asyncio.run(run.run(tmp_path / "replay", replay=result["receipts"]))
    for key in ("trace", "retained", "versions", "stop"):
        assert result[key] == rerun[key]
    assert len(result["receipts"]) == len(rerun["receipts"])
    assert (run.ARCHIVE / "retained.md").read_text() == rerun["versions"][str(result["retained"])]
    assert not archived["independent_acceptance"]


def test_transport_boundary_with_dummy_key(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    called = []

    class End(Exception):
        pass

    async def intercept(self, request):
        called.append(run.digest(json.loads(request.content)))
        raise End

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    with pytest.raises((StopSearch, End)):
        asyncio.run(run.run(tmp_path / "intercept", key="offline-intercept"))
    assert called == [run.protocol()["next_request"]]


def test_combination_vs_preserved_version():
    result = json.loads(gzip.decompress((run.ARCHIVE / "receipts.json.gz").read_bytes()))["result"]
    report = review.audit(result)
    assert report["requests"] == 338 and report["retries"] == 0
    assert report["peak_micro"] == 822554 and report["action"] == "reject"
    assert report["retained"] == 1
    assert all(s["net"] == 0 for s in report["retained_vs_first"].values())
    assert report["trial_status"] == {"measured": 11}
    assert all(not t["D03"] and not t["D21"] for t in report["trials"])
    follow = report["follow_up"]["D"]
    assert not follow["repaired_damage"] and follow["relapse"] == ["D11"]
    assert len(follow["preserved_repairs"]) == 8
    assert follow["recovered_fields"] == [["D09", "复核"], ["D12", "复核"]]
    assert report["candidate_vs_first"]["D"]["fixed"] == ["D02", "D07", "D09", "D12"]
    assert report["candidate_vs_first"]["V"]["fixed"] == ["V02"]
    assert report["candidate_vs_first"]["V"]["regressed"] == ["V12"]
    assert report["candidate_vs_first"]["V"]["lost_fields"] == [["V03", "复核"], ["V12", "复核"]]
    step = result["trace"]["attempts"][1]
    assert step["combination_feedback"]["sent_to"] == ["analyst"] * 4 + ["merge"] * 3
    for i in (4, 8):
        trial = step["verification"]["trials"][i]["development"]
        assert trial["fixed"] == ["D2", "D7"] and not trial["regressed"]
        assert all(field != "/复核" for _, field in trial["restored_checks"])
