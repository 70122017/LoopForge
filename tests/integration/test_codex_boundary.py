"""Offline only. Stop at the first changed request, without answering it."""

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.api.app.iteration_offline import Lane
from packages.evaluation.skill_bundle import parse
from scripts import codex_skillopt as old
from scripts import codex_skillopt_review as audit


def _consume(pending, stage, digest):
    # Only members of the same parallel reflection block may exchange order.
    for index, row in enumerate(pending):
        if row["stage"] != stage or (index and not stage.endswith("-analyst")):
            break
        if row["prompt_sha256"] == digest:
            return pending.pop(index)
    return None


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected CLI invocation or holdout access")

    monkeypatch.setattr(old.probe, "answer", forbidden)
    monkeypatch.setattr(old.data, "open_panel", forbidden)


@pytest.fixture
def archive(offline):
    # Verify the frozen inputs, all outputs and the original invocation ledger first.
    report = audit.replay()
    pending = audit.read(audit.ARCHIVE / "receipts.json")
    training = audit.read(audit.ARCHIVE / "training.json")
    assert report["attempts"] == 269 and len(pending) == report["sessions"] == 248
    return pending, training


def test_original_protocol_replays_every_turn_through_official_trainer(tmp_path, archive):
    pending, training = archive
    bundle, bindings, plan = old.prepare()

    def replay(n, stage, parts, prompt):
        row = _consume(pending, stage, old.probe.digest(prompt))
        assert row is not None, (n, stage)
        return row["thread_sha256"], row["usage"], row["answer"]

    # Serialize file lookups only. Independent upstream analysts can still race.
    with ThreadPoolExecutor(1) as pool:
        model = old.Subscription(tmp_path, pool, replay)
        lane = old.CodexLane(bundle, bindings, "skill", "skillopt", plan["settings"], model)
        lane.goal = plan["settings"]["goal"]
        result = asyncio.run(lane.search())
    assert not pending and len(model.threads) == 248
    for key in ("versions", "round_versions", "milestones", "calls", "reused"):
        assert result[key] == training[key]
    for key in ("trace", "current_origin", "best_origin", "recipe", "cross"):
        assert result["native"][key] == training["native"][key]
    # New receipts additionally identify the batch that each decision used.
    for new, frozen in zip(result["batches"], training["batches"], strict=True):
        assert {key: new[key] for key in frozen} == frozen
    for new, frozen in zip(result["steps"], training["steps"], strict=True):
        assert new["decision"] == frozen["decision"]
        assert new["development_progress"] == frozen["development_progress"]


@pytest.mark.parametrize(
    "original_goal, feedback, boundary, step",
    [(False, True, 29, 1), (False, False, 29, 1), (True, True, 61, 2), (True, False, None, None)],
)
def test_subscription_replay_stops_at_first_changed_reflection(
    tmp_path, archive, original_goal, feedback, boundary, step
):
    from scripts.codex_transport import Sessions

    pending, training = archive
    changes = [s["development_progress"]["by_case"] for s in training["steps"]]
    assert [len(rows) for rows in changes] == [0, 7, 7, 7]
    assert all("development_progress" not in str(e["messages"]) for e in training["edits"])
    bundle, bindings, plan = old.prepare()
    divergence = []

    def replay(ticket, prompt):
        assert not divergence
        assert old.probe.digest(prompt) == ticket["prompt_sha256"]
        stage = ticket["stage"]
        if stage in {"development", "validation"}:
            batch = training["batches"][ticket["batch"]]
            case = next(t for t in batch["trials"] if t["case"] == ticket["case"])
            assert stage == batch["partition"] and ticket["body_sha"] == batch["body_sha"]
            assert ticket["request_sha"] == case["request_sha"]
        elif stage in {"slow_update", "meta_skill"}:
            # These belong to the epoch transition. Meta may already see the
            # newly written slow skill rather than the ordinary step parent.
            (cross,) = (
                r
                for r in training["native"]["cross"]
                if r["phase"] == stage and r["step"] == ticket["round"]
            )
            assert ticket["body_sha"] == cross["parent_sha"]
            assert ticket["request_sha"] == cross["request_sha"]
            stage = f"edit-{ticket['round']}-{stage}"
        else:
            assert ticket["body_sha"] == training["steps"][ticket["round"] - 1]["parent_sha"]
            stage = f"edit-{ticket['round']}-{stage}"
        row = _consume(pending, stage, ticket["prompt_sha256"])
        if row is None:
            divergence.append((ticket, prompt))
            raise RuntimeError("end of matching archive")
        if ticket["stage"] in {"slow_update", "meta_skill"}:
            assert row["answer"] == cross["response"]
        elif stage.startswith("edit-"):
            assert any(
                e["round"] == ticket["round"]
                and e["stage"] == ticket["stage"]
                and e["request_sha"] == ticket["request_sha"]
                and e["response"] == row["answer"]
                for e in training["edits"]
            )
        return row["thread_sha256"], row["usage"], row["answer"]

    arm = {"id": "history", "engine": "skillopt", "target": "skill", "progress_feedback": feedback}
    sessions = Sessions(tmp_path, limit=320, reserve=0, invoke=replay, arms=[arm])
    lane = Lane(
        bundle,
        bindings,
        "skill",
        "skillopt",
        plan["settings"],
        sessions.model("skill", "skillopt", arm=arm),
        progress_feedback=feedback,
    )
    # The historical script suppressed both the shared goal and per-case changes.
    # A separate replay with just the old goal isolates the second difference.
    if original_goal:
        lane.goal = plan["settings"]["goal"]
    if boundary is None:
        result = asyncio.run(lane.search())
        assert not divergence and not pending
        assert sessions.summary()["completed"] == 248
        assert not sessions.meter("skill", arm["id"])["feedback_observed"]
        assert [s["development_progress"]["by_case"] for s in result["steps"]] == changes
        for key in ("versions", "milestones", "calls", "reused"):
            assert result[key] == training[key]
        assert result["native"]["trace"] == training["native"]["trace"]
        return
    with pytest.raises(RuntimeError):
        asyncio.run(lane.search())
    ((ticket, prompt),) = divergence
    assert (ticket["n"], ticket["round"], ticket["stage"]) == (boundary, step, "analyst")
    assert pending[0]["n"] == boundary and len(pending) == 248 - (boundary - 1)
    assert len(sessions.threads) == boundary - 1
    assert lane.sources[step][1]["development_progress"]["by_case"] == changes[step - 1]

    # Align against the corresponding old analyst without consuming its reply.
    if not original_goal:
        assert "开发目标" in lane.goal and "development_progress" in lane.goal
        clean = prompt.replace(lane.goal, plan["settings"]["goal"])
        assert clean != prompt
        assert old.probe.digest(clean) in {r["prompt_sha256"] for r in pending[:3]}
        assert all(r["stage"] == "edit-1-analyst" for r in pending[:3])
        return

    clean = re.sub(r"^development_progress .*\n", "", prompt, flags=re.MULTILINE)
    assert clean != prompt
    assert old.probe.digest(clean) in {r["prompt_sha256"] for r in pending[:2]}
    assert all(r["stage"] == "edit-2-analyst" for r in pending[:2])
    blocks = re.split(r"### Trajectory \d+ \(id=(\d+)\)\n", prompt)[1:]
    assert len(blocks) == 16
    for position, block in zip(blocks[::2], blocks[1::2], strict=True):
        uid = plan["partitions"]["train"][int(position)]
        notes = re.findall(r"^development_progress (.+)$", block, re.MULTILINE)
        assert [parse(note) for note in notes] == ([changes[1][uid]] if uid in changes[1] else [])
