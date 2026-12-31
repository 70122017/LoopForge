"""Verify the isolated #801 continuation without any provider access."""

import asyncio
import gzip
import json

import httpx
import pytest

from packages.benchmark import print_field_merge as run
from packages.benchmark import print_field_merge_review as review
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import load


def archived():
    return json.loads(gzip.decompress((run.ARCHIVE / "receipts.json.gz").read_bytes()))


def test_new_branch_matches_archive_and_excludes_prefix_cost():
    pytest.importorskip("skillopt")
    data = archived()
    report = review.verify(data["plan"], data["result"])
    assert report == load(run.ARCHIVE / "summary.json")
    assert report["replayed"] == 800 and report["requests"] == 47
    assert report["retries"] == 0 and report["peak_micro"] == 189054
    assert report["action"] == "reject" and report["retained"] == 1
    assert all(x["net"] == 0 for x in report["retained_vs_first"].values())
    assert report["follow_up"]["D"]["repaired_damage"] == []
    assert len(report["follow_up"]["D"]["preserved_repairs"]) == 9
    change = report["candidate_vs_first"]
    assert change["D"]["fixed"] == ["D02", "D07", "D09"]
    assert not change["D"]["regressed"] and not change["D"]["lost_fields"]
    assert change["V"]["fixed"] == ["V02"] and change["V"]["regressed"] == ["V12"]
    diff = report["new_vs_previous"]
    assert diff["D"]["fixed"] == ["D11"] and diff["D"]["regressed"] == ["D12"]
    assert diff["V"]["net"] == 0 and len(diff["V"]["lost_fields"]) == 3


def test_first_outbound_payload_is_new_failure_merge(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    spec = archived()["plan"]
    calls = []

    class Boundary(Exception):
        pass

    async def inspect(self, request):
        data = json.loads(request.content)
        calls.append(run.digest(data))
        summary, trials = map(json.loads, data["messages"][1]["content"].split("\n")[-2:])
        assert summary["scope"] == "failure" and len(trials) == 4
        assert "D3" in summary["development"]["never_fixed"]["fields"]["/复核"]
        assert set(summary["mixed_provisional"]["examples"]) == {"M4"}
        raise Boundary

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", inspect)
    with pytest.raises((Boundary, StopSearch)):
        asyncio.run(run.run(tmp_path / "intercept", spec, key="offline-intercept"))
    assert calls == [spec["boundary"]]


def test_corrupt_pinned_evidence_cannot_continue(tmp_path):
    pytest.importorskip("skillopt")
    spec = run.protocol()
    spec["evidence"][0] = "bad"
    with pytest.raises(StopSearch, match="evidence mismatch"):
        asyncio.run(run.offline(tmp_path / "bad", spec))
