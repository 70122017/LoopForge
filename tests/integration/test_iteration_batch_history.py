"""Exercise the default business path without network or a change to the trainer."""

import asyncio
import json
import shutil
import socket

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models as m
from apps.api.app.iteration_offline import Lane, ScriptedModel, verify_trace
from packages.evaluation.comparison import fingerprint
from scripts.iteration_offline import EXAMPLE, bind, load
from scripts.observatory_pilot_report import feedback_rounds


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


def lane_for(tmp_path, size=3):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    path = root / "dataset.jsonl"
    sample = json.loads(path.read_text().splitlines()[1])
    with path.open("a") as out:
        for n in range(size - 3):
            item = dict(sample, id=f"extra{n}", prompt=f"模拟第{n}号预约已逾期")
            print(json.dumps(item, ensure_ascii=False), file=out)
    bundle, spec = load(root)
    spec.update(skillopt_profile="official_defaults", rounds=8, target_limit=1200, edit_limit=200)
    spec["edits"] *= 3
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    with Session(engine) as db:
        _, runs = bind(db, bundle, spec)
        return Lane(bundle, runs["skill"][1], "skill", "skillopt", spec, ScriptedModel(spec))


def test_same_body_independent_observation_and_slow_rollout(tmp_path, monkeypatch):
    lane = lane_for(tmp_path)
    seed = lane.versions[0]
    lane.feedback(1, seed)
    first = lane.sources[1][1]
    assert first["development_progress"]["vs_original"]["original_correct"] == 1
    assert not first["development_progress"]["by_case"]
    monkeypatch.setattr(lane.model, "fresh_answer", lambda _: "{}", raising=False)
    lane.development(seed, fresh=True)
    lane.validation_scores(seed)
    second = lane.feedback(2, seed)
    progress = lane.sources[2][1]["development_progress"]
    assert progress["sources"]["q01"] == {"original": 0, "current": 3, "repeat": 0}
    assert progress["vs_original"]["original_correct"] == 1
    assert progress["same_body_as_original"]
    assert progress["same_body_repeat"]["harmed"] == 1
    assert progress["vs_previous"] is None and progress["consecutive_failures"] == 0
    change = second["q01"]["development_progress"]
    assert change["same_body_repeat"]["harmed"] and "harmed" not in change
    assert lane.sources[2][1]["cached_answers"] == 0
    monkeypatch.setattr(lane.model, "fresh_answer", lane.model.answer)
    lane.feedback(3, seed)
    third = lane.sources[3][1]["development_progress"]
    assert third["same_body_repeat"]["fixed"] == 1
    assert third["vs_original"]["net"] == 0
    assert third["sources"]["q01"] == {"original": 0, "current": 4, "repeat": 3}
    assert first["progress_sha"] == fingerprint(first["development_progress"])


def test_partial_overlap_no_substituted_baseline_or_cross_partition(tmp_path):
    lane = lane_for(tmp_path)
    seed = lane.versions[0]
    draft = lane.model.spec["edits"][0]
    lane.feedback(1, seed, ["q01", "q02"])
    lane.record(1, 0, draft, "accept", 1)
    lane.feedback(2, draft, ["q02", "q03"])
    lane.feedback(3, seed + "\n旧做法", ["q03", "q02"])
    progress = lane.sources[3][1]["development_progress"]
    assert progress["vs_original"]["comparable"] == 1
    assert progress["vs_previous"]["comparable"] == 2
    assert progress["first_repair_status"] == "measured"
    assert progress["first_repairs"] == {"fixed": 1, "relapsed": 1, "relapse_rate": 1}
    assert progress["by_case"]["q02"]["first_repair_relapsed"]
    assert "original" not in progress["sources"]["q03"]
    assert lane.history.candidate_comparison(0, fingerprint(draft))["comparable"] == 1
    assert lane.history.candidate_comparison(0, fingerprint(seed)) is None
    assert lane.progress("unevaluated", 3) is None
    with pytest.raises(ValueError):
        lane.feedback(4, seed, ["q04"])


def test_actual_eight_steps_across_shuffled_batches(tmp_path):
    lane = lane_for(tmp_path, 41)
    run = asyncio.run(lane.search())
    verify_trace(run, lane.train)
    steps = run["steps"]
    assert [len(s["development_ids"]) for s in steps] == [40, 1] * 4
    normal = {s["development_batch"] for s in steps}
    assert normal == set(lane.history.batches)
    assert normal.isdisjoint(c["batch"] for c in run["native"]["cross"] if "batch" in c)
    for n, step in enumerate(steps):
        progress = step["development_progress"]
        ids = step["development_ids"]
        assert set(progress["sources"]) == set(ids)
        assert set(progress["by_case"]) <= set(ids)
        assert progress["coverage"]["observed"] == len(ids)
        for uid, refs in progress["sources"].items():
            assert refs["current"] == step["development_batch"]
            for role, index in refs.items():
                assert index in normal and index <= refs["current"]
                batch = run["batches"][index]
                assert uid in [t["case"] for t in batch["trials"]]
                if role == "original":
                    assert batch["body_sha"] == steps[0]["parent_sha"]
            if n >= 2:
                assert "previous" in refs or "repeat" in refs
    # The first epoch visits each case only once, and its last case never saw the seed.
    assert steps[1]["development_progress"]["vs_original"] is None
    assert steps[2]["development_progress"]["first_repair_status"] == "no_paired_ordinary_rollouts"
    assert feedback_rounds(run) == [3, 4, 5, 6, 7, 8]
    assert any(
        "development_progress" in e["messages"][1]
        and ("gained_fields" in e["messages"][1] or "lost_fields" in e["messages"][1])
        for e in run["edits"]
        if e["stage"] == "analyst"
    )
    step = steps[-1]
    progress = step["development_progress"]
    progress["sources"][step["development_ids"][0]]["original"] = next(
        c["batch"] for c in run["native"]["cross"] if "batch" in c
    )
    step["progress_sha"] = fingerprint(progress)
    with pytest.raises(ValueError, match="invalid development sources"):
        verify_trace(run, lane.train)
