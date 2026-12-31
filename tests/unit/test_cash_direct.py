"""Offline fixtures for the incremental DeepSeek comparator. No network or keys."""

import asyncio
import json

import httpx
import pytest

from packages.benchmark import cash_direct as run
from packages.benchmark.finqa_g02_search import StopSearch


def test_frozen_source():
    old = run.source()
    plan = run.plan(old)
    for version, expected in (("original", [10, 6]), ("once", [8, 8])):
        scores = run.history_scores(plan, old, version)
        assert [run.count(scores, k) for k in "DV"] == expected
    assert run.protection(old["frozen"]["original"], old["frozen"]["once"])
    with pytest.raises(StopSearch):
        run.protection(old["frozen"]["original"], "无权限约定")
    assert not {r["question"] for r in old["plan"]["body"]["test_cases"][32:]} & {
        c["question"] for c in plan["cases"].values()
    }


@pytest.mark.parametrize("repeat", [True, False])
def test_frozen_flow(tmp_path, monkeypatch, repeat):
    pytest.importorskip("skillopt")
    old = run.source()
    p = run.plan(old)
    original = old["frozen"]["original"]
    once = old["frozen"]["once"]
    index = {c["question"]: i for i, c in p["cases"].items()}
    editors = []
    drafts = ["模拟" + str(i) + "\n" + original for i in range(3)]

    async def mock(self, request):
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        if system == p["editor"]:
            assert all((q in user) == i.startswith("D") for q, i in index.items())
            assert all(i not in user for i in index.values() if not i.startswith("D"))
            assert not (tmp_path / "freeze.json").exists()
            editors.append(user)
            if len(editors) % 2:
                content = "{"
            else:
                assert editors[-1] == editors[-2]
                content = run.canonical(
                    {"prompt": once if repeat else drafts[len(editors) // 2 - 1]}
                )
        else:
            ident = index[user]
            assert (tmp_path / "freeze.json").exists() == ident.startswith("N")
            content = p["cases"][ident]["expected_answer"]
            if ident == "D16" or (ident.startswith("V") and int(ident[1:]) > 10):
                content = "{}"
        return httpx.Response(
            200,
            request=request,
            json={
                "usage": {"prompt_tokens": 150, "completion_tokens": 10},
                "model": run.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    result = asyncio.run(run.conduct(run.DirectMeter(tmp_path, p), "mock", old))
    if repeat:
        assert result["stop"] == "identical"
        assert result["cutoff"] == 2
        assert result["costs"]["new_test"]["calls"] == 96
        assert result["frozen"]["direct"] == once
    else:
        assert [s["parent"] for s in result["steps"]] == [0, 1, 2, 2]
        assert result["frozen"]["direct"] == drafts[0]
        assert "last_rejected_actual" in editors[-1]
        assert result["costs"]["new_total"]["calls"] == 230
        assert result["costs"]["new_test"]["calls"] == 128
    replay = tmp_path / "replay"
    replay.mkdir()

    async def no_network(*args):
        raise AssertionError("replay used network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    assert (
        asyncio.run(run.conduct(run.DirectMeter(replay, p, result["receipts"]), "mock", old))
        == result
    )


def test_historical_error_attribution():
    old = run.source()
    for version, expected in [
        (
            "once",
            {
                "correct": 16,
                "flags_only": 11,
                "other_value": 3,
                "keys_and_value": 1,
                "keys_only": 1,
            },
        ),
        ("final_retained", {"correct": 31, "other_value": 1}),
    ]:
        answers = {
            r["messages"][1]["content"]: r["content"]
            for r in old["receipts"][184:]
            if r["messages"][0]["content"] == old["frozen"][version]
        }
        counts = run.Counter(
            run.diagnose(answers[c["question"]], c["expected_answer"])
            for c in old["plan"]["body"]["test_cases"][32:]
        )
        assert counts == expected


def test_holdout_and_feedback_boundaries(tmp_path):
    old = run.source()
    meter = run.DirectMeter(tmp_path, run.plan(old))

    async def check():
        with pytest.raises(StopSearch, match="not frozen"):
            await run.ask(
                meter,
                "mock",
                "direct",
                "target",
                old["frozen"]["once"],
                meter.p["cases"]["N01"]["question"],
            )
        second = run.DirectMeter(tmp_path, meter.p)
        with pytest.raises(StopSearch, match="feedback scope"):
            await run.ask(
                second,
                "mock",
                "direct",
                "optimizer",
                meter.p["editor"],
                run.PROTECTED + "".join(c["question"] for c in meter.p["cases"].values()),
            )

    asyncio.run(check())
    assert not list(tmp_path.iterdir())
