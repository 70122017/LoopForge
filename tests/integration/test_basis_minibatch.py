"""Offline checks for print receipt fidelity and controlled re-batching."""

import asyncio

import httpx
import pytest

from packages.benchmark import basis_minibatch as audit
from packages.benchmark.materials import load

pytest.importorskip("skillopt")


@pytest.fixture(scope="module")
def report():
    from skillopt.optimizer import skill_aware

    from packages.optimizers.skillopt_worker import LoopForgeEnv

    def deny(*args, **kwargs):
        raise AssertionError("unexpected external request")

    previous = dict(skill_aware._RUNTIME)
    with pytest.MonkeyPatch.context() as block:
        block.setattr(httpx.HTTPTransport, "handle_request", deny)
        block.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
        result = asyncio.run(audit.diagnose())
    assert dict(skill_aware._RUNTIME) == previous
    assert LoopForgeEnv.minibatch_size == 8
    assert result == load(audit.REPORT)
    return result["print"]


@pytest.mark.parametrize(
    "arm,receipts,parsed,merges,failed",
    [("plain", 447, 59, 13, [19, 13, 5, 9, 6, 4]), ("basis", 426, 57, 16, [19, 9, 9, 9, 10, 6])],
)
def test_recorded_steps_and_independent_fixtures(report, arm, receipts, parsed, merges, failed):
    run = report[arm]
    steps = run["steps"]
    assert run["replayed"] == receipts
    assert [s["step"] for s in steps] == list(range(1, 7))
    real = [s["actual_8"] for s in steps]
    assert sum(len(s["merge_receipts"]) for s in real) == merges
    assert sum(sum(s["parsed_edits"]) for s in real) == parsed
    assert sum(s["merged"] for s in real) == 27
    assert sum(s["applied"] for s in real) == 18
    for count, step in zip(failed, steps, strict=True):
        small, large = step["fixture_8"], step["fixture_24"]
        assert len(small["groups"]) == len(step["actual_8"]["analysts"]) == 4
        assert all(len(g["cases"]) <= 8 for g in small["groups"])
        assert small["edit_capacity"] == small["retained_fixture_edits"] == 16
        assert large["edit_capacity"] == large["retained_fixture_edits"] == 8
        assert large["merge_stages"] == ["final"]
        for group, source, n in zip(
            large["groups"], ["failure", "success"], [count, 24 - count], strict=True
        ):
            assert group["source"] == source
            assert len(group["cases"]) == n
            assert group["cases"] == [
                k for g in small["groups"] if g["source"] == source for k in g["cases"]
            ]


def test_first_failure_changes_before_the_conflicting_merge(report):
    first = report["basis"]["steps"][0]
    assert first["actual_8"]["analysts"] == [41, 42, 43, 44]
    assert first["actual_8"]["parsed_edits"] == [3] * 4
    assert first["actual_8"]["merge_receipts"] == [45, 46]
    old, new = first["fixture_8"], first["fixture_24"]
    assert old["merge_stages"] == ["failure", "final"]
    assert [len(g["cases"]) for g in old["groups"]] == [8, 8, 3, 5]
    assert old["groups"][-1] == new["groups"][-1]
    assert [g["text_bytes"] for g in new["groups"]] == [20641, 6118]
    assert report["basis"]["steps"][1]["actual_8"]["applied"] == 6
    assert report["plain"]["steps"][0]["actual_8"]["parsed_edits"] == [2, 2, 0, 3]
    assert len(report["plain"]["steps"][3]["fixture_8"]["merge_stages"]) == 3
    assert len(report["plain"]["steps"][3]["actual_8"]["merge_receipts"]) == 2


@pytest.mark.parametrize("arm,counts", [("plain", [23, 41]), ("basis", [17, 22])])
def test_visibility_is_limited_by_whole_case_outcome(report, arm, counts):
    pairs = report[arm]["same_analyst_steps"]
    assert len(pairs) == 15
    assert [sum(len(p[size]) for p in pairs.values()) for size in ("8", "24")] == counts
    assert pairs["D21/D22"] == {"8": [], "24": []}
    for pair in ("D09/D11", "D11/D12"):
        assert 1 not in pairs[pair]["8"] and 1 in pairs[pair]["24"]
    assert 1 in pairs["D22/D23"]["8"]
