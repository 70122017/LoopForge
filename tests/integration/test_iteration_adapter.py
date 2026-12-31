"""Regrade archived target replies. All editor calls use the local scenario scripts."""

import asyncio
import shutil
import socket
from copy import deepcopy

import pytest

from apps.api.app.iteration_offline import Lane, ScriptedModel, verify_trace
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse
from packages.optimizers.iteration_search import failure_reason
from scripts.iteration_offline import EXAMPLE, simulate, summary
from tests.site_replay import assert_same_deliveries

ARCHIVE = EXAMPLE.parents[1] / "docs/checkpoints/2026-12-29"


def read(path):
    return parse(path.read_text())


def lanes(training):
    return [run for arms in training.values() for run in arms.values()]


@pytest.fixture(scope="module", params=["iteration", "iteration-observatory"])
def replay(request, tmp_path_factory):
    pack = EXAMPLE.parent / request.param
    folder = ARCHIVE / (
        "iteration-offline-01" if pack == EXAMPLE else "iteration-transfer-01/iteration"
    )
    archived = summary(folder)
    assert archived == read(folder / "summary.json")
    old = read(folder / "training.json")
    # Pool only identical model requests with unambiguous answers across simulated lanes.
    replies = {}
    for lane in lanes(old):
        for batch in lane["batches"]:
            for row in batch["trials"]:
                assert replies.setdefault(row["request_sha"], row["answer"]) == row["answer"]
    out = tmp_path_factory.mktemp("p0") / pack.name
    scripted = ScriptedModel.answer
    seen = set()

    def answer(self, data):
        if (out / "opened.json").exists():
            return scripted(self, data)
        key = fingerprint(data)
        seen.add(key)
        return replies[key]

    def deny(*args, **kwargs):
        pytest.fail("unexpected network access")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(ScriptedModel, "answer", answer)
        preview = asyncio.run(simulate(pack))
        assert preview["seal"] != archived["preview"]["seal"]
        asyncio.run(simulate(pack, out, preview["seal"]))
    assert seen == set(replies)
    assert summary(out) == read(out / "summary.json")
    assert_same_deliveries(out, folder)
    return old, read(out / "training.json"), preview


def test_protocol_and_lineage(replay):
    old, new, preview = replay
    count = preview["partitions"]["train"]
    assert preview["development_per_round"] == count
    ids = new["prompt"]["direct"]["steps"][0]["development_ids"]
    assert len(set(ids)) == len(ids) == count
    for before, run in zip(lanes(old), lanes(new), strict=True):
        assert run["versions"] == before["versions"]
        assert run["milestones"] == before["milestones"]
        verify_trace(run, ids)
        for previous, step in zip(before["steps"], run["steps"], strict=True):
            for key in (
                "round",
                "parent",
                "parent_sha",
                "body_sha",
                "retained",
                "retained_sha",
                "validation",
            ):
                assert step[key] == previous[key]
            assert step["edit_stages"]
            assert step["cached_answers"] == (
                count
                if step["round"] == 3 or (step["round"] == 2 and run["engine"] != "skillopt")
                else 0
            )
        assert all(
            preview["goal"] in str(e["messages"])
            for e in run["edits"]
            if e["stage"] in ("analyst", "gepa", "direct")
        )
    for steps in zip(*(run["steps"] for run in lanes(new)), strict=True):
        # Same parents and exact replies here. Order of GEPA's rows can differ.
        assert len({step["feedback_sha"] for step in steps}) == 1


def test_progress_reuses_p0_calls_and_does_not_score_unseen_drafts(replay):
    _, new, preview = replay
    folder = (
        "iteration-offline-01"
        if preview["partitions"]["train"] == 3
        else "iteration-transfer-01/iteration"
    )
    baseline = read(ARCHIVE / "iteration-adapter-p0/audit.json")["cases"][folder]["lanes"]
    for target, arms in new.items():
        for engine, run in arms.items():
            prior = baseline[f"{target}-{engine}"]
            assert run["calls"] == {
                "target": prior["new_target_calls"],
                "optimizer": prior["edit_calls"],
            }
            first, second, third = [s["development_progress"] for s in run["steps"]]
            assert not first["by_case"]
            assert second["consecutive_failures"] == 1
            assert second["by_case"] == third["by_case"]
            assert second["first_repairs"] is None
            assert third["first_repairs"]["relapsed"] == 0
            if engine == "skillopt":
                assert run["steps"][1]["candidate_vs_parent"] is None
                assert run["final_development"] is None
            else:
                assert run["final_development"]["vs_original"]["net"] > 0


def test_native_history_and_rejected_edit(replay):
    old, new, _ = replay

    def groups(training):
        return next(
            e["detail"]["patterns"]
            for e in training["skill"]["skillopt"]["events"]
            if e["event"] == "history"
        )

    assert [p["pattern"] for p in groups(old)] == ["json_mismatch"]
    groups_now = groups(new)
    if len(new["skill"]["skillopt"]["steps"][0]["development_ids"]) == 6:
        assert sorted(sorted(p["task_ids"]) for p in groups_now) == [["0", "1"], ["2"]]
    messages = [
        e["messages"][1]
        for e in new["skill"]["skillopt"]["edits"]
        if e["stage"] == "analyst" and e["round"] == 3
    ]
    assert messages
    for msg in messages:
        history = msg.split("### Step 2")[0]
        assert all(p["pattern"] in history for p in groups_now)
        assert "REJECT" in msg and "Rejected edits (score withheld" in msg
    direct = new["skill"]["direct"]
    editor, raw = direct["edits"][2]["messages"]
    assert all(s not in editor for s in ("权限原文", "所有标题", "逐行原样", "受保护"))
    payload = parse(raw)
    assert payload["parent"] == direct["versions"]["1"]
    assert payload["history"][-1]["decision"] == "reject"
    assert all(
        "last_rejected_actual" in row and "correct_fields" in row for row in payload["development"]
    )


@pytest.mark.parametrize(
    "fault", ["parent", "proposal", "retained", "batch", "feedback", "message", "history", "final"]
)
def test_trace_tampering(replay, fault):
    _, new, _ = replay
    lane = deepcopy(new["skill"]["skillopt"])
    step = lane["steps"][2]
    ids = step["development_ids"].copy()
    if fault in {"parent", "proposal", "retained"}:
        step[fault] = 2
    elif fault == "batch":
        lane["batches"][step["development_batch"]]["trials"][0]["answer"] = "altered"
    elif fault == "feedback":
        lane["edits"][-1]["feedback_sha"] = "altered"
    elif fault == "message":
        lane["edits"][-1]["messages"][1] = "altered"
    elif fault == "history":
        event = next(e for e in lane["events"] if e["event"] == "history")
        event["detail"]["patterns"].clear()
    else:
        lane["milestones"]["final"] = 2
    with pytest.raises(ValueError):
        verify_trace(lane, ids)


def test_error_groups_do_not_use_values_or_split_on_field_colons():
    errors = [{"field": "a:b\nc", "status": "wrong_value"}, {"field": "d", "status": "missing"}]
    row = {"reason": "json_mismatch", "errors": errors, "correct_fields": ["x"]}
    prefix, details = failure_reason(row).split(":", 1)
    assert parse(details)["errors"] == errors and "\n" not in prefix
    assert failure_reason({**row, "errors": list(reversed(errors))}).split(":", 1)[0] == prefix
    assert failure_reason({**row, "errors": [errors[0]]}).split(":", 1)[0] != prefix


def test_incomplete_batch_fails_before_dispatch():
    lane = object.__new__(Lane)
    lane.train = ["a", "b", "c"]
    for ids in (["a", "b"], ["a", "b", "b"], ["a", "b", "v"]):
        with pytest.raises(ValueError, match="development sample"):
            lane.development("body", ids)


def test_perfect_sampling_is_not_an_edit(tmp_path):
    pack = shutil.copytree(EXAMPLE, tmp_path / "perfect")
    data = pack / "dataset.jsonl"
    rows = [parse(line) for line in data.read_text().splitlines()]
    for r in rows[:3]:
        r["expected"] = rows[0]["expected"]
    data.write_text("".join(encode(r) + "\n" for r in rows))
    out = tmp_path / "results"
    preview = asyncio.run(simulate(pack))
    asyncio.run(simulate(pack, out, preview["seal"]))
    lanes = read(out / "training.json")
    gepa = lanes["prompt"]["gepa"]
    assert not gepa["edits"] and gepa["milestones"]["final"] == 0
    assert all(
        len(s["development_ids"]) == 3 and not s["edit_stages"] and s["proposal"] is None
        for s in gepa["steps"]
    )
    skill = lanes["skill"]["skillopt"]
    assert all(s["edit_stages"] == ["analyst"] and s["decision"] == "skip" for s in skill["steps"])
