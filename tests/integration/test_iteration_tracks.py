"""Offline replay of version identities, including forced and skipped slow updates."""

import asyncio
import socket
from copy import deepcopy

import pytest

from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_tracks import track_hashes, track_versions, tracked_milestones
from tests.integration.test_iteration_batch_history import lane_for


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


def test_two_batches_per_epoch_only_switch_parent_at_boundary(tmp_path):
    run = asyncio.run(lane_for(tmp_path, 41).search())
    before = fingerprint(run)
    rows = track_versions(run)
    hashes = track_hashes(run)
    marks = tracked_milestones(run)
    assert len(rows) == 8 and len(marks) == 24
    for i, (row, step) in enumerate(zip(rows, run["steps"], strict=True), 1):
        assert row["ordinary"] == step["retained"]
        if i % 2:
            assert row["working"] == row["ordinary"]
        elif i == 2:
            assert row["working"] == "slow_update_placeholder_epoch_01"
        else:
            assert row["working"] == f"slow_update_epoch_{i // 2:02d}"
        if i < len(rows):
            assert row["best"] == step["incumbent"]
            assert row["working"] == run["steps"][i]["parent"]
            assert hashes[i - 1]["working"] == run["steps"][i]["parent_sha"]
    assert marks["working_8"] == run["native"]["current_origin"]
    assert marks["best_8"] == run["milestones"]["final"]
    assert fingerprint(run) == before


def test_final_promotion_is_not_backdated_to_document_birth(tmp_path, monkeypatch):
    lane = lane_for(tmp_path)
    edit, answer = lane.model.edit, lane.model.answer

    def no_proposal(step, stage, messages, parent):
        if stage == "analyst":
            return '{"patch":{"edits":[]}}'
        if stage == "slow_update":
            return '{"slow_update_content":""}'
        return edit(step, stage, messages, parent)

    def improve_after_placeholder(request):
        request = deepcopy(request)
        msg = request["messages"][0]
        if "SLOW_UPDATE_START" in msg["content"]:
            old = lane.model.rule(msg["content"])
            msg["content"] = msg["content"].replace(old, lane.model.spec["edits"][2])
        return answer(request)

    monkeypatch.setattr(lane.model, "edit", no_proposal)
    monkeypatch.setattr(lane.model, "answer", improve_after_placeholder)
    run = asyncio.run(lane.search())
    placeholder = "slow_update_placeholder_epoch_01"
    rows = track_versions(run)
    assert [r["ordinary"] for r in rows] == [0] + [placeholder] * 3
    assert [r["best"] for r in rows] == [0, 0, 0, placeholder]
    assert [r["working"] for r in rows] == [placeholder] * 4
    assert run["milestones"]["first"] == placeholder and run["first_round"] == 4
    run["first_round"] = 1
    with pytest.raises(ValueError):
        track_versions(run)


def test_rejected_and_skipped_edits_and_tampered_evidence(tmp_path):
    run = asyncio.run(lane_for(tmp_path).search())
    rows = track_versions(run)
    assert run["steps"][1]["decision"] == "reject" and run["steps"][-1]["decision"] == "skip"
    assert rows[1] == {
        "round": 2,
        "ordinary": "slow_update_placeholder_epoch_01",
        "best": 1,
        "working": "slow_update_epoch_02",
    }
    run["round_versions"] = rows
    run["milestones"].update(tracked_milestones(run), third=3)
    assert track_versions(run) == rows
    for key in ("first", "second", "third", "final", "best_1", "working_1", "ordinary_2"):
        bad = deepcopy(run)
        bad["milestones"][key] = 0
        with pytest.raises(ValueError):
            track_versions(bad)
    bad = deepcopy(run)
    bad["milestones"].pop("best_2")
    with pytest.raises(ValueError):
        track_versions(bad)
    bad = deepcopy(run)
    bad["round_versions"][1]["working"] = 1
    with pytest.raises(ValueError):
        track_versions(bad)
    for path, value in (
        (("steps", 1, "round"), 3),
        (("steps", 1, "incumbent"), 2),
        (("steps", 0, "body_sha"), "forged"),
        (("native", "origins", "step_0001"), 2),
        (("native", "current_origin"), "step_0003"),
        (("native", "best_origin"), "step_0002"),
        (("native", "trace", "epochs", 1, "steps"), [3]),
        (("versions", "slow_update_epoch_04"), "forged"),
        (("versions", "99"), "unattributed"),
    ):
        bad = deepcopy(run)
        target = bad
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
        with pytest.raises(ValueError):
            track_hashes(bad)
    # A replacement parent is still wrong if its own digest is supplied.
    bad = deepcopy(run)
    bad["steps"][2].update(parent=1, parent_sha=fingerprint(run["versions"]["1"]))
    with pytest.raises(ValueError):
        track_versions(bad)
    for kind, key, value in (
        ("slow_document", "kind", "proposal"),
        ("slow_document", "parent_origin", "initial_skill"),
        ("gate", "action", "reject"),
        ("edits", "step", 2),
    ):
        bad = deepcopy(run)
        event = next(e for e in bad["events"] if e["event"] == kind)
        event["detail"][key] = value
        event["sha"] = fingerprint(event["detail"])
        with pytest.raises(ValueError):
            track_versions(bad)


@pytest.mark.parametrize("engine", ["direct", "skillopt", "gepa"])
def test_legacy_pool_identity_is_distinct_from_ordinal_and_body(engine):
    versions = {"0": "seed", "1": "winner", "2": "rejected", "3": "winner"}
    steps = []
    for i, parent, retained in ((1, 0, 1), (2, 1, 1), (3, 1, 3)):
        steps.append(
            {
                "round": i,
                "proposal": i,
                "parent": parent,
                "parent_sha": fingerprint(versions[str(parent)]),
                "body_sha": fingerprint(versions[str(i)]),
                "retained": retained,
                "retained_sha": fingerprint(versions[str(retained)]),
                "decision": "reject" if i == 2 else "accept_new_best",
            }
        )
    native = {}
    if engine == "gepa":
        native.update(pool=[0, 1, 3], best_idx=2)
        steps[0]["pool_index"], steps[2]["pool_index"] = 1, 2
    run = {
        "engine": engine,
        "versions": versions,
        "steps": steps,
        "native": native,
        "milestones": {"original": 0, "first": 1, "second": 1, "final": 3},
    }
    hashes = track_hashes(run)
    assert [r["best"] for r in track_versions(run)] == [1, 1, 3]
    assert hashes[0]["best"] == hashes[2]["best"]
    if engine == "gepa":
        assert hashes[-1]["working"] is None
        native.clear()
        assert all(r["best"] is None for r in track_versions(run))
    run["milestones"]["first"] = 3
    with pytest.raises(ValueError):
        track_versions(run)
