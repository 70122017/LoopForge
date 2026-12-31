"""Only mock transport and local receipts. Never open the real run directory."""

import asyncio

import httpx
import pytest

from packages.benchmark import basis_study as study
from packages.benchmark import rewrite_study, sar_study
from packages.benchmark.materials import load


def test_only_feedback_changes_and_holdouts_are_new():
    prior, spec = rewrite_study.protocol(native=True), study.protocol()
    assert spec["arms"] == {"plain": False, "basis": True}
    assert spec["skill_update_mode"] == "patch"
    assert spec["skill_aware"] and not spec["failure_only"]
    assert (spec["max_requests"], spec["max_micro"]) == (2344, 15000000)
    for name, task in spec["tasks"].items():
        old = prior["tasks"][name]
        assert sar_study.training_task(task) == sar_study.training_task(old)
        assert not (
            {v["question"] for v in task["cases"].values() if v["partition"] == "locked_test"}
            & {v["question"] for v in old["cases"].values()}
        )
        assert task["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}


def test_real_transport_blocked_and_replay_traces_feedback(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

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
    for name, group in report["businesses"].items():
        assert group["acceptance"]["paired"]
        assert group["acceptance"]["acceptance"]["requests"] == 40 * len(
            set(group["versions"].values())
        )
        runs = {}
        for arm, enabled in study.ARMS.items():
            dev = group["development"][arm]
            assert len(dev["steps"]) == 6
            assert dev["failure_inputs"] and all(
                row["explained"] is enabled for row in dev["failure_inputs"]
            )
            runs[arm] = load(tmp_path / name / arm / "search.json")
        runs["basis"]["trace"]["training_complete"] = False
        assert not study.freeze(spec["tasks"][name], runs)["screen"]["open_test"]
