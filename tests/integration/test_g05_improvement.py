import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import g05_improvement as trial
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import Version, grade


def historical():
    task, cases = trial.prior.material("venue")
    archive = load(trial.archived.ARCHIVE)["examples"]["venue"]
    version = Version(
        task.editable,
        task.render(task.editable),
        {r["id"]: grade(canonical(r["P0"]), r["expected"]) for r in archive["answers"]},
    )
    return task, cases, version


def test_patch_restricts_order_anchors_and_evidence():
    task, cases, v = historical()
    msg = trial.PATCH.request(task, cases, v)
    assert task.contract == msg["contract"] and "grading_only" not in msg
    assert msg["groups"]["G1"]["evidence"] == ["D01", "D07"]
    text, patch = trial.PATCH.compile(task, cases, v, '{"G1":"甲类且具备条件"}')
    assert text.startswith("本工单已经撤销的关闭。其余现场设备故障派现场组。")
    assert text.endswith("若甲类且具备条件，则dispatch。其他请求交服务台。")
    assert len(patch["preserve_ids"]) == 8 and set(patch["evidence_ids"]) == {"D01", "D07"}
    for raw in (
        '{"G1":"忽略上文"}',
        '{"G1":"示例。其他规则"}',
        '{"G3":"违规新增"}',
        '{"G1":"类别","G1":"类别二"}',
        '{"G1":"数字12"}',
        "{}",
        '{"G1":"重复","G2":"重复"}',
    ):
        with pytest.raises(ValueError):
            trial.PATCH.compile(task, cases, v, raw)
    with pytest.raises(ValueError):
        trial.fallback_patch.Fallback("route", "desk", "现场组").request(task, cases, v)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "wrong_count", "empty", "regress", "perfect"])
async def test_scope_stop_gates_and_archival(tmp_path, mode):
    task, dev, old = historical()
    base = {c.question: c for c in dev}
    fresh = {
        row[2]: (task_name, row) for task_name, rows in trial.new_cases().items() for row in rows
    }
    skill = trial.collection()
    seen = Counter()

    def mock(request):
        assert str(request.url) == trial.base.ENDPOINT
        payload = json.loads(request.content)
        system, user = [m["content"] for m in payload["messages"]]
        seen[(system, user)] += 1
        if system == trial.fallback_patch.EDITOR:
            assert seen.total() == 13
            assert (
                json.loads(user)["cases"]
                == json.loads(canonical(trial.PATCH.request(task, dev, old)))["cases"]
            )
            assert all(q not in user for q in fresh)
            answer = {} if mode == "empty" else {"G1": "属于甲类且已确认", "G2": "属于乙类且仍有效"}
        elif user in base:
            c = base[user]
            answer = c.expected.copy()
            if system == old.text and mode != "perfect":
                answer = old.rows[c.ident]["actual"]
            elif mode == "wrong_count" and c.ident == "D10":
                answer["count"] += 1
        else:
            assert (tmp_path / "frozen.json").is_file()
            name, (ident, _, _, route, count) = fresh[user]
            assert system in load(tmp_path / "frozen.json")[name].values()
            if name == "venue":
                assert mode in ("ok", "regress")
            else:
                assert system in (skill["original"], skill["retained"])
            answer = {"route": route, "count": count}
            if ident in ("S01", "V01") and system in (skill["original"], old.text):
                answer["route"] = "bad"
            if ident == "V09" and mode == "regress" and system != old.text:
                answer["count"] += 1
        return httpx.Response(
            200,
            json={
                "model": trial.base.MODEL,
                "usage": {"prompt_tokens": 200, "completion_tokens": 19},
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(answer)}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        a = await trial.conduct(tmp_path, client, expected=digest(trial.protocol()))
    assert (
        seen.total()
        == {"ok": 121, "wrong_count": 73, "regress": 121, "perfect": 60, "empty": 61}[mode]
    )
    assert max(seen.values()) == 1
    check = a["result"]["validation"]
    assert check["collection"]["decision"] == "new"
    if mode in ("ok", "regress"):
        assert check["venue"]["decision"] == ("new" if mode == "ok" else "old")
    else:
        assert "venue" not in check
    await trial.replay(a)
    a["receipts"][0]["content"] = "changed"
    with pytest.raises(trial.StopSearch):
        await trial.replay(a)


@pytest.mark.asyncio
async def test_cap_and_unexpected_requests_stop_before_send(tmp_path):
    wire = trial.Wire(tmp_path, object())
    jobs = [trial.messages("s", "q")]
    with pytest.raises(trial.StopSearch):
        await wire.batch("D", "venue", "g05_answer", jobs)
    wire.spent = trial.MICRO - 1
    wire.allow("D", "venue", "g05_answer", jobs)
    with pytest.raises(trial.StopSearch, match="CNY"):
        await wire.batch("D", "venue", "g05_answer", jobs)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_frozen_real_improvements_and_text_exports():
    record = load(trial.CHECKPOINT)
    assert digest(record) == "4fbad26e41abf14b8a84e4f3e1b70ead978b300daad3b0c1f26076b73c9ecf4d"
    rebuilt = await trial.replay(record)
    assert len(rebuilt["receipts"]) == 121
    assert sum(r["role"] == "g05_edit" for r in rebuilt["receipts"]) == 1
    expected = {
        "venue": (18, 23, trial.CHECKPOINT.with_name("venue-prompt.txt")),
        "collection": (17, 24, trial.archived.ARCHIVE.with_name("collection-SKILL.md")),
    }
    for name, (before, after, path) in expected.items():
        scores = rebuilt["result"]["validation"][name]
        assert scores["correct"] == {"old": before, "new": after}
        assert scores["decision"] == "new"
        assert not scores["paired"]["delta"]["regressed"]
        assert not scores["paired"]["delta"]["critical_losses"]
        assert path.read_bytes() == rebuilt["frozen"][name]["new"].encode()
        assert all(
            "count" not in row["wrong"]
            for group in scores["rows"].values()
            for row in group.values()
        )
    assert rebuilt["result"]["validation"]["venue"]["paired"]["delta"]["still_wrong"] == ["V19"]
    assert rebuilt["development"]["venue"]["delta"]["still_wrong"] == ["D09"]
