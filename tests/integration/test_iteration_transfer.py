"""New business pack and real local tool receipts. No live endpoint or sandbox required."""

import asyncio
import shutil
import socket

import pytest

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import Bundle, encode, lines, parse
from scripts import iteration_transfer as bridge
from scripts.iteration_offline import simulate, summary
from scripts.skill_eval import load
from tests.site_replay import assert_same_deliveries

PACK = bridge.PACK
ARCHIVE = bridge.ROOT / "docs/checkpoints/2026-12-29/iteration-transfer-01"
TRAIN = ARCHIVE / "iteration"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or sandbox")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(bridge, "launch", blocked)


def schedule(values):
    """Independent label check. Neither the scripted model nor the optimizer imports this."""
    wet, wind, sight, urgent, window, calibration, requested = map(int, values.split("/"))
    frames = min(requested, max(0, window - calibration - 5) // 10)
    if wet or wind >= 12:
        action, frames = "封闭", 0
    elif not frames or (sight < 5 and not urgent):
        action, frames = "暂缓", 0
    else:
        action = "执行"
    return {"处置": action, "曝光帧": frames, "开顶": frames > 0, "拍摄分钟": frames * 10}


def test_independent_labels_and_separation():
    seen = set()
    for path in (PACK, PACK / "agent"):
        for row in lines(path / "dataset.jsonl"):
            values = row["input"]["观测参数"]
            assert values not in seen
            seen.add(values)
            if row["should_trigger"]:
                expected = schedule(values)
            else:
                _, wind, _, _, window, calibration, requested = map(int, values.split("/"))
                expected = {
                    "检修记录": {"风速": wind, "校准分钟": calibration},
                    "历史稽核": {"申请帧数": requested, "窗口分钟": window},
                }[row["family"]]
            assert fingerprint(row["expected"]) == fingerprint(expected)
    assert len(seen) == 29


def test_four_lanes_reproduce_from_pack(tmp_path):
    preview = asyncio.run(simulate(PACK))
    assert preview["partitions"] == {"train": 6, "validation": 6, "locked_test": 10}
    out = tmp_path / "fresh"
    asyncio.run(simulate(PACK, out, preview["seal"]))
    actual = summary(out)
    archived = load(TRAIN / "summary.json")
    assert summary(TRAIN) == archived
    assert actual == load(out / "summary.json")
    assert_same_deliveries(out, TRAIN)
    assert actual["preview"]["development_per_round"] == 6
    assert actual["targets"]["prompt"]["gepa"]["calls"]["target"] == 42
    assert archived["targets"]["prompt"]["gepa"]["calls"]["target"] == 33
    training = load(out / "training.json")
    hidden = [
        r["input"]["观测参数"]
        for r in lines(PACK / "dataset.jsonl")
        if load(PACK / "simulation.json")["families"][r["family"]] != "train"
    ]
    for target, engines in preview["routes"].items():
        for name in engines:
            lane = training[target][name]
            assert not any(t in encode(lane["edits"]) for t in hidden)
            assert [s["retained"] for s in lane["steps"]] == [1, 1, 3]
            assert actual["targets"][target][name]["passed"] == {
                "original": 12,
                "first": 16,
                "second": 16,
                "final": 20,
            }
    _, docs = bridge.documents(PACK, out)
    assert docs["original"] == Bundle(PACK).skill
    assert docs["original"].split("\n---\n")[0] == docs["final"].split("\n---\n")[0]


def test_archived_delivery_is_separate_from_routing_and_reply():
    report = bridge.replay(PACK, TRAIN, ARCHIVE)
    assert report["sandbox_attempts"] == 56 and report["independent_cases"] == 7
    assert report["external_calls"] == report["micro_cny"] == 0
    assert report["skill_final_vs_original"]["fixed"] == 2
    assert {c["case"] for c in report["changes"]} == {"s01"}
    for name, run in report["runs"].items():
        assert run["valid"] == 28 and run["local_gateway_calls"] == 122
        baseline, enabled = run["arms"]["C"], run["arms"]["D"]
        assert baseline["routing"] is None and baseline["business"]["passed"] == 8
        assert enabled["business"]["passed"] == (8 if name == "original" else 10)
        route = enabled["routing"]
        assert route["loaded"] == 8 and route["verified_loads"] == 10
        assert route["false_trigger"] == route["missed"] == route["not_triggered"] == 2
        rows = {
            t["grade"]["key"]["case"]: t
            for t in run["trials"]
            if t["grade"]["key"]["candidate"] == "D"
        }
        assert rows["s02"]["grade"]["fields"]["开顶"] == "wrong_type"
        assert rows["s02"]["delivery"]["status"] == "full_match"
        assert rows["s03"]["grade"]["passed"] and not rows["s07"]["grade"]["passed"]
        for uid in ("s03", "s07"):
            assert rows[uid]["delivery"]["status"] == "conflict"
        assert rows["s04"]["route"]["outcome"] == "missed"
        assert rows["s05"]["route"]["outcome"] == "false_trigger"
        assert rows["s06"]["route"]["outcome"] == "not_triggered"


@pytest.mark.parametrize(
    "fault", ["missing", "body", "snapshot", "reply", "official", "mix", "trace"]
)
def test_bad_evidence_blocks_report(tmp_path, fault):
    archive = shutil.copytree(ARCHIVE, tmp_path / "archive")
    final = archive / "final"
    path = final / ("replies.json" if fault in ("snapshot", "reply") else "agent.json")
    data = load(path)
    if fault == "missing":
        data["records"].pop()
    elif fault == "body":
        next(e for r in data["records"] for e in r["events"] if e["tool"] == "skill")[
            "body_verified"
        ] = False
    elif fault == "official":
        data["records"][0]["reward"].update(overall=1, correct_file=1)
    elif fault == "mix":
        data = load(archive / "original/agent.json")
    elif fault == "trace":
        data["records"][0]["trace_sha"] = data["records"][1]["trace_sha"]
    elif fault == "snapshot":
        next(iter(data.values()))["file_sha256"] = "0" * 64
    else:
        next(iter(data.values()))["final_text"] = "{}"
    path.write_text(encode(data))
    with pytest.raises(ValueError):
        bridge.replay(PACK, TRAIN, archive)


def test_cross_partition_execution_rejected(tmp_path):
    pack = shutil.copytree(PACK, tmp_path / "pack")
    data = pack / "agent/dataset.jsonl"
    rows = list(lines(data))
    rows[0]["input"] = next(iter(lines(PACK / "dataset.jsonl")))["input"]
    data.write_text("\n".join(map(encode, rows)))
    with pytest.raises(ValueError, match="reused"):
        bridge.prepare(pack, TRAIN, tmp_path)


def test_scripted_change_requires_observed_tool_output():
    from scripts.iteration_sandbox import probe
    from scripts.skill_sandbox import Fixture

    uid = "s01"
    fixture = Fixture.model_validate(next(iter(lines(PACK / "agent/fixture.jsonl"))))
    overrides = load(PACK / "agent/overrides.json")
    marker = overrides[uid]["when_loaded"]
    tools = [
        {"function": {"name": name, "parameters": {"properties": {key: {"enum": [value]}}}}}
        for name, key, value in (
            ("read", "filePath", "input/s01/request.json"),
            ("skill", "name", "night-scheduler"),
        )
    ]
    for role in ("system", "user", "tool"):
        payload = {
            "tools": tools,
            "messages": [
                {"role": "assistant", "tool_calls": [{}, {}]},
                {"role": role, "content": marker},
            ],
        }
        msg = probe(payload, {uid: fixture}, overrides)["choices"][0]["message"]
        fn = msg["tool_calls"][0]["function"]
        assert fn["name"] == "write"
        assert parse(fn["arguments"])["content"] == (
            encode(overrides[uid]["file"]) if role == "tool" else fixture.answer
        )
