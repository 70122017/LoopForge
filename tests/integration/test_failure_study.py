"""Offline checks for the frozen Failure Only experiment."""

import asyncio
from copy import deepcopy

import httpx
import pytest

from packages.benchmark import failure_review as review
from packages.benchmark import failure_study as study
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import digest

PLAN = "20d2597cfbe2dd92e97cb649900b1b882cd78cb560cc315ef6689867a5cb9966"


def test_fixed_tasks():
    plan = study.protocol()
    assert digest(plan) == PLAN
    for name, task in plan["tasks"].items():
        old = study.base.protocol()["tasks"][name]
        assert study.base.training_task(task) == study.base.training_task(old)
        assert len(task["prior"]) == {"course": 5, "print": 19}[name]
        assert {r["question"] for i, r in task["cases"].items() if i.startswith("T")}.isdisjoint(
            r["question"] for r in old["cases"].values()
        )
        assert task["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}


def test_no_screen_on_tie_or_increased_harm():
    start = {"D01": ["通知"], "D02": [], "D03": []}
    item = {
        "initial": start,
        "final": {"D01": [], "D02": [], "D03": []},
        "eligible": True,
        "change": {"initial": 1, "correct": 2},
        "prior_remaining": ["D01/通知"],
    }
    dev = {"off": item, "on": deepcopy(item)}
    assert not study.screen(dev)["open_test"]
    dev["on"]["prior_remaining"] = []
    assert study.screen(dev)["open_test"]
    dev["on"]["final"]["D02"] = ["复核"]
    assert not study.screen(dev)["open_test"]
    dev["on"]["final"]["D02"] = []
    dev["off"]["eligible"] = False
    assert not study.screen(dev)["open_test"]


def test_freeze_before_conditional_acceptance(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("unexpected network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    simulate = study.Trial.simulate

    def tie_on_print(self, request, idx):
        if self.directory.parent.name == "print":
            return study.base.Trial.simulate(self, request, idx)
        return simulate(self, request, idx)

    monkeypatch.setattr(study.Trial, "simulate", tie_on_print)
    frozen = asyncio.run(study.conduct(tmp_path, study.protocol(), "offline", "mock"))
    assert frozen["course"]["screen"]["open_test"]
    assert not (tmp_path / "print" / "test").exists()
    record = review.collect(tmp_path)
    assert len(record["plan"]["tasks"]["print"]["cases"]) == 40
    report = review.audit(record)
    assert report["businesses"]["course"]["acceptance"]["paired"]
    assert "acceptance" not in report["businesses"]["print"]
    record["results"]["print"]["frozen"]["screen"]["open_test"] = True
    with pytest.raises(StopSearch):
        review.audit(record)


def test_archived_study_and_real_no_patch_steps():
    import gzip
    import json

    record = json.loads(gzip.decompress((study.EVIDENCE / "receipts.json.gz").read_bytes()))
    summary = review.audit(record)
    assert digest(summary) == digest(study.load(study.EVIDENCE / "summary.json"))
    assert summary["total"]["requests"] == 1741
    course = summary["businesses"]["course"]
    assert not course["screen"]["open_test"]
    assert len(record["plan"]["tasks"]["course"]["cases"]) == 40
    assert (
        sum(
            s["decision"] == "skip_no_patches" and s["edits"] == 0
            for s in course["development"]["on"]["steps"]
        )
        == 2
    )
    final = summary["businesses"]["print"]["acceptance"]
    assert final["acceptance"]["requests"] == 200
    assert [final["arms"][a]["final"]["correct"] for a in study.ARMS] == [17, 15]
    assert not any(v["passed"] for v in final["arms"].values())
    record["results"]["print"]["test"]["receipts"][0]["request_sha256"] = "tampered"
    with pytest.raises(StopSearch, match="test drift"):
        review.audit(record)
