"""V2: old real observations and synthetic GEPA trajectories must remain separate."""

import json
import socket
from dataclasses import replace

import pytest

from packages.benchmark import gepa_skill_replay as replay
from packages.evaluation.branch_review import comparable_pairs, contrast, lineage, panel
from scripts.gepa_skill_v2 import Interrupted, LocalTrace, controlled

pytest.importorskip("gepa")


@pytest.fixture(scope="module", autouse=True)
def no_network():
    def deny(*args, **kwargs):
        pytest.fail("unexpected network attempt")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket, "getaddrinfo", deny)
        yield


@pytest.fixture(scope="module")
def archive():
    return replay.historical()


def test_physical_usage_and_alias(archive):
    assert archive["logical_trials_before_dedup"] == 1152
    assert archive["usage"] == {
        "calls": 1088,
        "input": 722132,
        "output": 26548,
        "seconds": 626.166,
        "micro_cny": 1656648,
    }
    assert archive["cached_input"] == 481782
    assert archive["elapsed_wall_s"] == 79.75
    rentals, airing = (archive["businesses"][n] for n in ("rental", "airing"))
    assert not rentals["aliases"]
    assert airing["aliases"] == {"direct-3": "direct-2"}
    assert "direct-3" not in airing["usage_by_body"]
    for g, size in ((rentals, 9), (airing, 8)):
        assert g["p0"]["complete"] and g["p0"]["valid"] == size * 64
        assert (
            sum(t["micro_cny"] for t in g["usage_by_body"].values())
            == g["p0"]["usage"]["micro_cny"]
        )
        assert all(t["calls"] == 64 for t in g["usage_by_body"].values())


@pytest.mark.parametrize(
    ("name", "stable", "union", "errors", "matches"),
    [("rental", 14, 15, 14, 1), ("airing", 9, 14, 17, 2)],
)
def test_history_is_not_same_round_gepa(archive, name, stable, union, errors, matches):
    g = archive["businesses"][name]
    assert len(g["pairs"]) == 28 and g["eligible_multicandidate_pairs"] == 0
    assert len(g["same_parent_batch_grader"]) == matches
    assert len(g["all_bodies_always_wrong"]) == 14
    arm = g["arms"]["official"]
    c = arm["descriptive_vs_seed"]
    assert c["max_stable_one_body"] == stable and c["stable_union"]["count"] == union
    assert c["unresolved_including_parent"]["count"] == errors
    assert arm["retained"]["trials"]["relapsed"] is None
    assert arm["retained"]["trials"]["with_followup"] == 0


def test_only_follow_actual_edges(archive):
    arms = archive["businesses"]["rental"]["arms"]
    for i in (2, 3, 4):
        attempt = arms["official"]["attempts"][f"official-{i}"]
        assert attempt["path"] == ["seed", "official-1", f"official-{i}"]
        assert attempt["trials"]["with_followup"] == 10
        assert attempt["trials"]["relapsed"]["items"] == [("Q15", 1), ("Q15", 2), ("Q20", 1)]
        assert attempt["fields"]["relapsed"]["count"] == 11
        assert attempt["trials"]["recovered_later"] is None
    assert arms["official"]["retained"]["path"] == ["seed", "official-1"]


def test_contrast_requires_clear_repeat_outcomes(archive):
    first, second = archive["businesses"]["airing"]["same_parent_batch_grader"]
    assert first["per_candidate"]["direct-1"]["exclusive_consistent_fixes"]["items"] == ["Q21"]
    assert first["per_candidate"]["official-1"]["exclusive_consistent_fixes"]["items"] == ["Q17"]
    assert second["per_candidate"]["direct-2"]["exclusive_fixed_trials"]["count"] == 9
    assert second["per_candidate"]["direct-2"]["exclusive_consistent_fixes"]["count"] == 4


def test_immutable_archive():
    with pytest.raises(ValueError, match="fingerprint"):
        replay.read(replay.study.ARCHIVE, "invalid")
    with pytest.raises(ValueError, match="incomplete"):
        replay.rebuild(replay.study.plan(), {"rows": []})


def test_controlled_duplicate_and_tied_best():
    sim = controlled()
    a, b, c = sim["rounds"]
    assert a["provenance"]["eligible"]
    assert b["provenance"]["differences"] == ["same_body"] and b["contrast"] is None
    assert b["decisions"] == {"2-0": "selected", "2-1": "duplicate:2-0"}
    assert c["decisions"] == {"3-0": "selected", "3-1": "rejected"}
    assert sim["calls"] == {"target": 64, "optimizer": 6}
    assert sim["validation"]["valid"] == 10 and sim["best_id"] == "2-0"
    assert sim["path_to_last_proposal"]["fields"]["recovered_later"]["items"] == [
        ("case-3", 1, "bin")
    ]
    assert sim["path_to_official_best"]["trials"]["lost_at_end"]["count"] == 1
    assert sim["recovery"]["prefix_successes"] == 15 and sim["recovery"]["new_successes"] == 55


@pytest.mark.parametrize("field", ["batch", "method", "feedback", "grader", "parent", "body"])
def test_attribution_requires_evidence(field):
    a = {k: k for k in ("batch", "method", "feedback", "grader", "parent", "body")}
    b = {**a, "body": "B"}
    assert comparable_pairs({"a": a, "b": b})[0]["eligible"]
    b.pop(field)
    assert not comparable_pairs({"a": a, "b": b})[0]["eligible"]


@pytest.mark.parametrize("offset", [0, 8, 9, 22, 32, 69])
def test_replay_at_multiple_boundaries(offset):
    trace = LocalTrace(interrupt=offset)
    with pytest.raises(Interrupted):
        trace.run()
    assert len(trace.rows) == offset
    resumed = LocalTrace(json.loads(json.dumps(trace.rows)))
    clean = LocalTrace()
    assert resumed.run().report() == clean.run().report()
    assert resumed.rows == clean.rows


@pytest.mark.parametrize("damage", ["request", "response", "order", "tail"])
def test_reject_corrupted_prefix(damage):
    trace = LocalTrace()
    trace.run()
    if damage == "order":
        trace.rows[8], trace.rows[9] = trace.rows[9], trace.rows[8]
    elif damage == "tail":
        trace.rows.append(trace.rows[0])
    else:
        trace.rows[7][damage] = "modified"
    with pytest.raises(ValueError, match="prefix"):
        LocalTrace(trace.rows).run()


def test_incomplete_data_cannot_look_like_repair():
    checked = LocalTrace().run().rounds[0].development
    with pytest.raises(ValueError, match="complete"):
        panel(replace(checked, observations=checked.observations[:-1]))
    scores = panel(checked)
    with pytest.raises(ValueError, match="distinct"):
        contrast(scores, "seed", ["1-0", "1-0"])
    with pytest.raises(ValueError, match="acyclic"):
        lineage(scores, ["seed", "1-0", "seed"])
    scores["1-0"].popitem()
    with pytest.raises(ValueError, match="unaligned"):
        contrast(scores, "seed", ["1-0", "1-1"])
