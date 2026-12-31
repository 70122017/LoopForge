"""Offline repeatability checks using the recorded JSON scores only."""

import json

import pytest

from packages.benchmark import skillopt_offline as offline


def test_repeats_fail_closed_before_reducer():
    one = {"A": ("receipt", {"whole": 1})}
    for other in (
        {},
        {"A": ("changed", {"whole": 1})},
        {"A": ("receipt", {"whole": 0.4})},
        {"A": ("receipt", {"whole": 0, "/f": 0})},
    ):
        with pytest.raises(ValueError):
            offline.repeat_scores([one, other])


@pytest.mark.skipif(
    not (offline.INSPECT.is_file() and offline.runtime.ARCHIVE.is_file()),
    reason="requires isolated Inspect AI and pinned SkillOpt",
)
def test_recorded_pairs():
    report = offline.audit()
    assert json.loads(json.dumps(report)) == json.loads(
        (offline.ROOT / "docs/checkpoints/2026-12-28/skillopt-offline.json").read_text()
    )
    samples = report["originals"]["samples"]
    assert report["originals"]["epochs"] == 3
    assert len(samples) == 56
    assert {k for k, v in samples.items() if "whole" in v["varying"]} == {
        "airing/D08",
        "airing/V02",
        "rental/D13",
        "rental/V05",
    }
    assert sum(any(k.startswith("/") for k in v["varying"]) for v in samples.values()) == 12
    assert all(s["means"]["whole"] == pytest.approx(sum(s["whole"]) / 3) for s in samples.values())
    rows = report["historical_pairs"]
    assert len(rows) == 16
    assert sum(r["post_gate_change"] for r in rows) == 8
    changed = [r for r in rows if r["official"] == "reject" and r["post_gate_change"]]
    assert len(changed) == 7 and sum(r["inherited_next"] for r in changed) == 5
    accepted = [r for r in rows if r["official"] != "reject"]
    assert len(accepted) == 5
    assert sum(bool(r["lost_fields"]) for r in accepted) == 4
    assert sum(len(r["lost_fields"]) for r in accepted) == 18
    assert all(not r["fixed_pair"]["hard"]["regressions"] for r in accepted)
    assert sum(bool(r["fixed_pair"]["mixed"]["regressions"]) for r in accepted) == 4
