"""Offline simulations and archived receipts. Never contact a provider."""

import asyncio
import gzip
import json

import httpx
import pytest

from packages.benchmark import sar_cases, sar_review
from packages.benchmark import sar_study as study
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import digest, load
from packages.loop_core.budget import ResourceBudgetExhausted

PLAN = "ce8acc84afba10defec47011071182122ce0d864539a5c1a3e7b4a904d5c32b9"


def test_archived_holdout_excludes_blocked_pair():
    with gzip.open(study.EVIDENCE / "receipts.json.gz") as stream:
        record = json.load(stream)
    report = sar_review.audit(record)
    assert report == load(study.EVIDENCE / "summary.json")
    assert report["total"]["requests"] == 1514
    course = report["businesses"]["course"]
    assert course["paired"] and course["sar_vs_ordinary"]["gain"] == 1
    assert course["arms"]["sar"]["after_first"]["lost"] == {"T19": ["通知"]}
    assert not course["arms"]["sar"]["passed"]
    printing = report["businesses"]["print"]
    assert printing["arms"]["ordinary"]["uses_original"]
    assert not printing["paired"] and printing["sar_vs_ordinary"] is None
    assert printing["contrasts"]["exact_pack"]["versions"]["sar-final"]["field_correct"] == 1


def test_frozen_inputs():
    spec = study.protocol()
    assert digest(spec) == PLAN
    for name, t in spec["tasks"].items():
        assert t["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}
        for checks in t["audit"]["coverage"].values():
            assert min(checks.values()) >= 1
        rows = study.training_task(t)["cases"]
        assert list(rows) == [
            f"{prefix}{i:02}" for prefix, n in [("D", 24), ("V", 16)] for i in range(1, n + 1)
        ]
        t["cases"]["T01"]["family_id"] = rows["D01"]["family_id"]
        with pytest.raises(StopSearch, match="family overlap"):
            sar_cases.audit(name, t["cases"])


def test_scope_and_prepaid_budget(tmp_path):
    task = study.protocol()["tasks"]["print"]
    q = lambda i: task["cases"][i]["question"]
    m = study.Trial(
        tmp_path / "trial", study.training_task(task), "ordinary", "mock", asyncio.Semaphore(1)
    )
    with pytest.raises(StopSearch, match="wrong target"):
        m.scope(study.site.post(task["seed"], q("T01")), "target", {q("T01")})
    payload = study.site.post(task["seed"], q("V01"))
    payload.update(temperature=0.7, max_tokens=4096)
    with pytest.raises(StopSearch, match="leak"):
        m.scope(payload, "optimizer", set())
    m.cap = 1
    with pytest.raises(ResourceBudgetExhausted):
        asyncio.run(m.target_batch([q("D01")], lambda s: study.site.post(task["seed"], s), None, 1))
    assert not m.rows
    with pytest.raises(StopSearch, match="missing arm"):
        study.freeze(task, {})


def test_four_frozen_paths_before_one_test_per_text(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("unexpected network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    original = study.site.acceptance

    async def check(m, *args, **kwargs):
        assert set(load(tmp_path / "freeze.json")) == {"course", "print"}
        assert len(list(tmp_path.glob("*/*/search.json"))) == 4
        return await original(m, *args, **kwargs)

    monkeypatch.setattr(study.site, "acceptance", check)
    spec = study.protocol()
    results = asyncio.run(study.conduct(tmp_path, spec, "offline", "mock"))
    record = sar_review.collect(tmp_path)
    report = sar_review.audit(record)
    assert all(v["paired"] for v in report["businesses"].values())
    assert report["total"]["requests"] == 2 * (448 + 328 + 200)
    record["results"]["course"]["test"]["receipts"][0]["request_sha256"] = "tampered"
    with pytest.raises(StopSearch, match="test drift"):
        sar_review.audit(record)
    for name, r in results.items():
        assert r["acceptance"]["requests"] == 200
        assert r["arms"]["ordinary"]["appendix_refresh_targets"] == 0
        assert r["arms"]["sar"]["appendix_refresh_targets"] == 120
        for arm in study.ARMS:
            assert r["arms"][arm]["after_first"]["gain"] == 1
            assert r["arms"][arm]["final"]["gain"] == 2
        data = {a: load(tmp_path / name / a / "search.json") for a in study.ARMS}
        frozen = study.freeze(spec["tasks"][name], data)
        assert frozen == load(tmp_path / "freeze.json")[name]
        assert "提醒6" not in frozen["sar-final"]
        assert "提醒1" in frozen["sar-final"]
        data["sar"]["stop"] = "budget_exhausted:CNY"
        with pytest.raises(StopSearch, match="incomplete"):
            study.freeze(spec["tasks"][name], data)
