"""Run the paired reflection experiment behind a blocked HTTP transport."""

import asyncio

import httpx
import pytest

from packages.benchmark import basis_study, sar_study
from packages.benchmark import minibatch_study as study
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import load


def test_only_reflection_size_changes():
    spec = study.protocol()
    previous = basis_study.protocol()
    assert spec["arms"] == {"m8": 8, "m24": 24}
    assert spec["skill_update_mode"] == "patch"
    assert spec["skill_aware"] and not spec["failure_only"] and spec["development_basis"]
    assert (spec["max_requests"], spec["max_micro"]) == (2344, 15000000)
    for name, task in spec["tasks"].items():
        old = previous["tasks"][name]
        assert sar_study.training_task(task) == sar_study.training_task(old)
        assert not (
            {r["question"] for r in task["cases"].values() if r["partition"] == "locked_test"}
            & {r["question"] for r in old["cases"].values()}
        )
        assert task["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}


def test_pair_offline(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    from packages.benchmark import rewrite_study

    async def deny(*args, **kwargs):
        raise AssertionError("unexpected external call")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    simulate = rewrite_study.Trial.simulate

    def check_freeze(self, request, idx):
        if self.frozen:
            assert (tmp_path / "freeze.json").is_file()
            assert len(list(tmp_path.glob("*/*/search.json"))) == 4
        return simulate(self, request, idx)

    monkeypatch.setattr(rewrite_study.Trial, "simulate", check_freeze)
    spec = study.protocol()
    asyncio.run(study.conduct(tmp_path, spec, "offline", "mock"))
    report = study.review(tmp_path)
    for key, total in report["logical_total"].items():
        assert total - report["total"][key] == sum(
            g["shared"][key] for g in report["businesses"].values()
        )
    for name, group in report["businesses"].items():
        assert group["acceptance"]["paired"]
        assert group["shared"]["requests"] == 40
        assert group["acceptance"]["acceptance"]["requests"] == 40 * len(
            set(group["versions"].values())
        )
        runs = {}
        for arm, size in study.ARMS.items():
            dev = group["development"][arm]
            assert len(dev["reflection_steps"]) == 6
            for step in dev["reflection_steps"]:
                assert all(len(keys) <= size for _, keys in step["groups"])
                if size == 24:
                    assert step["merges"] <= 1
            runs[arm] = load(tmp_path / name / arm / "search.json")
        assert group["development"]["m8"]["initial"] == group["development"]["m24"]["initial"]
        runs["m24"]["trace"]["training_complete"] = False
        assert not study.freeze(spec["tasks"][name], runs)["screen"]["open_test"]
        runs["m24"]["receipts"][16]["content"] += "drift"
        with pytest.raises(StopSearch, match="different baseline"):
            study.verify_shared(runs)


def test_archived_pair_and_network_recovery(monkeypatch):
    import gzip
    import json

    pytest.importorskip("skillopt")
    from packages.benchmark.minibatch_evidence import render

    async def deny(*args, **kwargs):
        raise AssertionError("unexpected external call")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    report = study.review()
    assert report["total"]["requests"] == 2034 - 80 + 6 == 1960
    assert report["total"]["micro"] == 4994418 - 29204 - 30716 + 88476 == 5022974
    record = json.loads(gzip.decompress((study.EVIDENCE / "receipts.json.gz").read_bytes()))
    assert render(record) == (study.EVIDENCE / "review-clauses.tsv").read_text()
    course = record["results"]["course"]["search"]["m24"]
    note = course["trace"]["attempts"][0]["calls"][1]["appendix_notes"][0]
    assert "不取决于最终处理结果" in note
    assert note not in course["versions"]["1"]
    assert note in course["versions"][str(course["retained"])]
    for step in course["trace"]["attempts"][1:]:
        assert any(
            note in edit["target"] and status == "skipped_protected_region"
            for edit, status in zip(step["edits"], step["edit_statuses"], strict=True)
            if "target" in edit
        )
    for name, group in report["businesses"].items():
        for arm, score in group["acceptance"]["arms"].items():
            assert not score["passed"]
            assert len(score["decisions"]) == 6
            if name == "print":
                assert len(score["snapshot_followup"]["relapsed"]) == 2
                assert score["final"]["correct"] == {"m8": 19, "m24": 21}[arm]
                assert score["final"]["fields"] == {"m8": 4, "m24": 6}[arm]
