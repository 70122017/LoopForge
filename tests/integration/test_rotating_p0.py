"""Offline only. Compare instrumented worker rollouts with the independent prior audit."""

import asyncio

import pytest

from packages.benchmark import rotating_p0
from packages.benchmark.materials import load


def test_archived_rotating_trials_and_v2_boundary():
    pytest.importorskip("skillopt")
    result = asyncio.run(rotating_p0.audit())
    assert result == load(rotating_p0.ARCHIVE / "retention-v2.json")
    paths = result["paths"]
    assert result["network_requests"] == 0
    assert sum(path["old_matches"] for path in paths.values()) == 5210
    assert all(len(path["snapshots"]) == 4 for path in paths.values())
    assert {k: v["first_changed"] for k, v in paths.items()} == {
        "rentalA": 325,
        "rentalB": 308,
        "airingA": 274,
        "airingB": 308,
    }
    _, second, third, fourth = paths["rentalB"]["snapshots"]
    assert "D30$" in second["new_losses"] and "D30" in third["history_examples"]
    assert third["selected"] == [0] and "D34$" in third["new_losses"]
    assert {"D23", "D63", "D34"} <= set(fourth["history_examples"])
    assert fourth["entry_missing"] == ["D23$", "D23/处理", "D63$", "D63/排队"]
    assert len(fourth["unobserved"]) == 16
    assert "D20$" in fourth["not_preserved"]
    assert "D45$" in paths["airingB"]["snapshots"][1]["not_preserved"]
    assert "D45" in paths["airingB"]["snapshots"][2]["history_examples"]
    assert not any(s["entry_missing"] for s in paths["airingB"]["snapshots"])
