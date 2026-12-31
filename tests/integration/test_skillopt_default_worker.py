"""Offline checks of the business worker and its real upstream bootstrap."""

import json

import pytest

from packages.optimizers import skillopt_runtime as runtime

pinned = pytest.mark.skipif(not runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source")


def job(**changes):
    return {
        "profile": "official_defaults",
        "content": "Return an instruction.",
        "train_count": 41,
        "validation_count": 3,
        "seed": 42,
        "rounds": 8,
        "official_gate": True,
        "historical_replay": False,
        "audit_evidence": True,
        **changes,
    }


async def forbid(event):
    pytest.fail(f"unexpected worker callback: {event['event']}")


@pytest.mark.asyncio
async def test_missing_or_untrusted_archive_fails_before_model_io(tmp_path, monkeypatch):
    archive = tmp_path / "missing.zip"
    monkeypatch.setattr(runtime, "ARCHIVE", archive)
    with pytest.raises(ValueError, match="缺少固定版本"):
        await runtime.train(job(), forbid)
    archive.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="校验失败"):
        await runtime.train(job(), forbid)


@pinned
@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [("lr_scheduler", "constant"), ("use_meta_skill", 1)])
async def test_cli_blocks_changed_baseline_before_first_rollout(tmp_path, monkeypatch, key, value):
    data = json.loads(runtime.DEFAULTS.read_text())
    data["config"]["common"][key] = value
    modified = tmp_path / "modified.json"
    modified.write_text(json.dumps(data))
    monkeypatch.setattr(runtime, "DEFAULTS", modified)
    with pytest.raises(ValueError, match=key):
        await runtime.train(job(), forbid)


@pinned
@pytest.mark.asyncio
async def test_step_mismatch_stops_before_first_rollout():
    with pytest.raises(ValueError, match="rounds"):
        await runtime.train(job(rounds=4), forbid)


@pinned
@pytest.mark.asyncio
async def test_multi_batch_trajectory_and_final_slow_promotion():
    # Keep the ordinary candidates tied and let only the last slow update improve.
    # The trainer must have the chance to promote it after the ordinary gates.
    paired = {}
    documents = []
    analyst_calls = []
    slow_calls = []
    meta_calls = []
    inputs = []
    step = 0

    async def serve(event):
        nonlocal step
        if event["event"] == "rollout":
            part, positions = event["partition"], event["positions"]
            if part == "validation":
                inputs.append(event["content"])
                score = int("memory-4" in event["content"])
                return [{"id": str(i), "hard": score, "soft": float(score)} for i in positions]
            assert part in {"train", "rollout_prev", "rollout_curr"}
            step = event["step"]
            if part != "train":
                paired.setdefault(step, []).append(positions)
            return [
                {
                    "id": str(i),
                    "hard": i % 2,
                    "soft": float(i % 2),
                    "fail_reason": "fixture",
                    "task_type": "instruction",
                    "task_description": "fixture",
                    "conversation": [
                        {"role": "user", "content": f"question-{i}"},
                        {"role": "assistant", "content": f"{part}-{i}"},
                    ],
                }
                for i in positions
            ]
        if event["event"] == "slow_document":
            documents.append(event)
        if event["event"] != "chat":
            return True
        stage = event["stage"]
        epoch = (step + 1) // 2
        if stage == "slow_update":
            slow_calls.append(epoch)
            for i in paired[step][0]:
                assert f"Task {i}: question-{i}\n" in event["user"]
                assert f"answer: rollout_prev-{i}\n" in event["user"]
                assert f"answer: rollout_curr-{i}" in event["user"]
            return json.dumps({"slow_update_content": f"memory-{epoch}"})
        if stage == "meta_skill":
            meta_calls.append(epoch)
            return json.dumps({"meta_skill_content": f"teacher-{epoch}"})
        if stage == "analyst":
            analyst_calls.append(step)
            if epoch >= 3:
                assert f"teacher-{epoch - 1}" in event["user"]
        edits = [{"op": "append", "content": "fixture"}]
        if stage == "merge":
            return json.dumps({"edits": edits})
        assert stage == "analyst"
        return json.dumps({"patch": {"edits": edits}})

    result = await runtime.train(job(), serve)
    assert result["steps"] == result["rejected"] == 8
    assert result["best"] == 8
    assert result["current_origin"] == result["best_origin"] == "slow_update_epoch_04"
    assert result["best_content"] == inputs[-1] == result["current_content"]
    assert result["trace"]["final_selection_hard"] == 1
    assert len(analyst_calls) == 28
    assert [doc["kind"] for doc in documents] == ["placeholder"] + ["proposal"] * 3
    assert sorted(paired) == [4, 6, 8]
    for left, right in paired.values():
        assert left == right and len(set(left)) == 20
    assert slow_calls == meta_calls == [2, 3, 4]
    epochs = result["trace"]["epochs"]
    assert [row["meta_used"] for row in epochs] == [False, False, True, True]
    assert [row["slow_pairs"] for row in epochs] == [0, 20, 20, 20]
    assert [row["edit_budget"] for row in epochs] == [[4, 4], [3, 3], [3, 2], [2, 2]]
    for row in epochs:
        full, tail = row["batches"]
        assert len(full) == 40 and sorted(full + tail) == list(range(41))
