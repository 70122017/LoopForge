"""Offline invariants for the single-variable SAR rewrite comparison."""

import asyncio

import httpx
import pytest

from packages.benchmark import evidence_study as study
from packages.benchmark import minibatch_study, rewrite_study, sar_study
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import load


def test_plan_is_paired_and_unseen():
    spec = study.protocol()
    prior = minibatch_study.protocol()
    assert spec["arms"] == ["official", "evidence_v1"]
    assert spec["variable"] == "skillopt_prompt_profile"
    assert spec["skill_update_mode"] == "rewrite_from_suggestions"
    assert spec["skill_aware"] and not spec["failure_only"] and not spec["development_basis"]
    assert spec["minibatch_size"] == 8 and spec["steps"] == 6
    assert (spec["max_requests"], spec["max_micro"]) == (2344, 15000000)
    for name, task in spec["tasks"].items():
        old = prior["tasks"][name]
        assert sar_study.training_task(task) == sar_study.training_task(old)
        assert task["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}
        holdout = {v["question"] for k, v in task["cases"].items() if k.startswith("T")}
        assert len(holdout) == 40
        assert holdout.isdisjoint(r["question"] for r in old["cases"].values())


def test_compare_and_freeze(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    simulate = rewrite_study.Trial.simulate

    def frozen_only(self, request, idx):
        if self.frozen:
            assert (tmp_path / "freeze.json").is_file()
            assert len(list(tmp_path.glob("*/*/search.json"))) == 4
        return simulate(self, request, idx)

    monkeypatch.setattr(rewrite_study.Trial, "simulate", frozen_only)
    spec = study.protocol()
    asyncio.run(study.conduct(tmp_path, spec, "offline", "mock"))
    report = study.review(tmp_path)
    for k, v in report["logical_total"].items():
        assert v - report["total"][k] == sum(b["shared"][k] for b in report["businesses"].values())
    for name, b in report["businesses"].items():
        assert b["shared"]["requests"] == 40
        assert b["acceptance"]["paired"]
        assert b["acceptance"]["acceptance"]["requests"] == 40 * len(set(b["versions"].values()))
        runs = {arm: load(tmp_path / name / arm / "search.json") for arm in study.ARMS}
        for arm in study.ARMS:
            assert len(b["development"][arm]["steps"]) == 6
            assert b["development"][arm]["stages"]["rewrite"] == 6
        task = spec["tasks"][name]
        runs["official"]["trace"]["training_complete"] = False
        assert not study.freeze(task, runs)["screen"]["open_test"]
        runs["evidence_v1"]["trace"]["skillopt_prompt_profile"] = "official"
        with pytest.raises(StopSearch, match="configuration drift"):
            study.freeze(task, runs)
        runs["evidence_v1"]["receipts"][0]["content"] += "drift"
        with pytest.raises(StopSearch, match="different baseline"):
            study.freeze(task, runs)


def test_frozen_results_replay_offline(monkeypatch):
    pytest.importorskip("skillopt")

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    report = study.review()
    assert report["total"]["requests"] == 2015
    assert report["total"]["micro"] == 6385226
    for name, expected in (("course", (22, 17, 32, 24, 25)), ("print", (3, 14, 23, 4, 5))):
        group = report["businesses"][name]
        test = group["acceptance"]
        assert test["paired"] and test["acceptance"]["requests"] == 200
        scores = [test["original"]]
        for arm in study.ARMS:
            row = test["arms"][arm]
            scores.extend([row["first"]["correct"], row["final"]["correct"]])
            assert not row["passed"]
            assert len(row["decisions"]) == 6
            assert row["after_first"]["gain"] == scores[-1] - scores[-2]
            assert row["final"]["gain"] == len(row["final"]["fixed"]) - len(
                row["final"]["regressed"]
            )
        assert tuple(scores) == expected
