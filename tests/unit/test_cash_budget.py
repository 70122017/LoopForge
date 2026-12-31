"""Synthetic transport only, including cost boundary and replay checks."""

import asyncio
import json

import httpx
import pytest

from packages.benchmark import cash_budget as bench


def test_continuation(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    old, prior, p = inputs = bench.prepare()
    assert bench.direct.history_scores(p, old, "original") == prior["train_validation"][0]
    assert p["search_ceiling"] - p["previous_search"] == 182870
    editors = []
    cases = {c["question"]: i for i, c in p["cases"].items()}

    async def mock(self, request):
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        if system == p["editor"]:
            assert all((q in user) == i.startswith("D") for q, i in cases.items())
            assert prior["texts"][3] in user and prior["texts"][4] not in user
            assert "last_rejected_actual" in user
            editors.append(user)
            content = json.dumps({"prompt": f"模拟{len(editors)}\n" + prior["texts"][0]})
            n_in, n_out = 4000, 900
        else:
            ident = cases[user]
            assert (tmp_path / "freeze.json").exists() == ident.startswith("B")
            content = "{}" if not ident.startswith("B") else p["cases"][ident]["expected_answer"]
            n_in, n_out = 650, 30
        return httpx.Response(
            200,
            request=request,
            json={
                "usage": {"prompt_tokens": n_in, "completion_tokens": n_out},
                "model": p["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    r = asyncio.run(bench.run(tmp_path, "offline", inputs))
    assert len(editors) == 2 and r["retained"] == 3
    assert r["stop"].startswith("remaining search budget")
    assert r["costs"]["direct"]["micro_cny"] == 232430 + 2 * (15200 + 32 * 1540)
    assert r["costs"]["new_test"]["calls"] == 96
    replay = tmp_path / "replay"
    replay.mkdir()

    async def forbid(*args):
        raise AssertionError("live on replay")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    assert asyncio.run(bench.run(replay, "offline", inputs, r["receipts"])) == r


def test_official_at_direct_spend():
    """After-the-fact accounting only. Compare the last fully evaluated retained text."""
    pytest.importorskip("skillopt")
    from packages.benchmark.cash_review import review

    old, _, p = bench.prepare()
    archive = bench.load(bench.ARCHIVE)
    assert (
        bench.digest(archive) == "08fbdf579a40dc05f2c5afcc1f25c9ff86bcdb31f0af47182f5e5a5753729dda"
    )
    steps = review(old)["steps"]
    spent = archive["costs"]["direct"]["micro_cny"]
    search = old["receipts"][32:151]
    balances = []
    for step in steps:
        if not step["candidate"]:
            continue
        text = old["versions"][str(step["candidate"])]
        calls = [
            index
            for index, r in enumerate(search, 1)
            if r["role"] == "target" and r["messages"][0]["content"] == text
        ]
        assert len(calls) == 32
        balances.append(bench.direct.usage(search[: calls[-1]])["micro_cny"])
    assert balances[1] == 236466 <= spent < balances[2] == 369978
    assert spent <= p["search_ceiling"]
    assert old["versions"][str(steps[1]["retained"])] == archive["frozen"]["skillopt"]
    assert archive["acceptance"]["direct"] == archive["acceptance"]["four_rounds"]
    assert archive["costs"]["new_test"]["calls"] == 96
    assert archive["totals"] == {"original": 15, "direct": 23, "four_rounds": 23, "skillopt": 31}
