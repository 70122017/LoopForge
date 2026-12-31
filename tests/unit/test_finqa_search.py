import json

import httpx
import pytest

from packages.benchmark import finqa_g02_search as search


def request(question="eligible", url=search.ENDPOINT):
    return httpx.Request(
        "POST",
        url,
        json={
            "model": "deepseek-flash",
            "temperature": 0,
            "max_tokens": 192,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "prompt"},
                {"role": "user", "content": question},
            ],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["locked", "endpoint", "cost", "calls", "arm"])
async def test_deny_before_network(tmp_path, case):
    meter = search.Meter(tmp_path)
    req = request()
    if case == "locked":
        req = request("not-eligible")
    if case == "endpoint":
        req = request(url="https://offline.invalid")
    if case == "cost":
        meter.used = search.LIMIT_MICRO_CNY - 1
    if case == "calls":
        meter.calls["all", "target"] = 570
    if case == "arm":
        meter.calls["C", "target"] = 180
    with pytest.raises(search.StopSearch):
        await meter.send("C", "target", {"eligible"}, req, lambda _: pytest.fail("network"))
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_shared_ledger_stops_on_missing_usage(tmp_path):
    meter = search.Meter(tmp_path)

    async def respond(req):
        return httpx.Response(
            200,
            json={
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 30,
                    "prompt_cache_hit_tokens": 60,
                },
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            },
        )

    async def missing(req):
        return httpx.Response(200, json={})

    for arm in "BC":
        await meter.send(arm, "target", {"eligible"}, request(), respond)
    assert meter.used == 880 and meter.calls.total() == 2
    with pytest.raises(search.StopSearch):
        await meter.send("D", "optimizer", set(), request(), missing)
    with pytest.raises(search.StopSearch):
        await meter.send("D", "optimizer", set(), request(), lambda _: pytest.fail("retry"))
    assert meter.calls.total() == 3 and meter.used > 880
    lines = (tmp_path / "usage.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[-1])["cumulative_micro_cny"] == 880
    assert "eligible" not in str(lines)


def test_no_implicit_launch(monkeypatch):
    monkeypatch.setattr(search.exp, "preflight_search", dict)
    monkeypatch.setattr(search.exp.pilot, "credentials", lambda: pytest.fail("credential"))
    assert search.main([]) is None
    with pytest.raises(SystemExit):
        search.main(["--live-search"])


def test_checkpoint_is_validation_only_and_paired():
    from packages.benchmark.materials import load

    saved = load(search.exp.pilot.ROOT / "docs/checkpoints/2026-12-21/finqa-g02-search.json")
    arms = saved["arms"]
    assert saved["locked_executions"] == 0
    assert len({row["validation_request_set_sha256"] for row in arms.values()}) == 1
    assert arms["C"]["training_schedule"] == arms["D"]["training_schedule"]
    for arm in arms.values():
        assert arm["selected_passed"] == arm["original_passed"] + len(arm["fixed"]) - len(
            arm["regressed"]
        )
        assert arm["usage"]["target"] + arm["usage"]["optimizer"] == arm["usage"]["requests"]
        assert [c["id"] for c in arm["candidates"] if c["selected"]] == [arm["winner"]]
    assert sum(a["usage"]["requests"] for a in arms.values()) == saved["usage"]["requests"]


@pytest.mark.asyncio
async def test_receipts_check_attempts_and_cost(tmp_path):
    from packages.benchmark.finqa_g02_audit import read_receipts, usage

    async def respond(req):
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 30,
                    "prompt_cache_hit_tokens": 60,
                },
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            },
        )

    meter = search.Meter(tmp_path)
    await meter.send("B", "target", {"eligible"}, request(), respond)
    totals = usage(read_receipts(tmp_path))
    assert totals["peak_uncached_cny"] == 0.00044
    assert totals["peak_with_cache_cny"] == 0.0003224
    (tmp_path / "attempt-002.json").touch()
    with pytest.raises(ValueError, match="incomplete ledger"):
        read_receipts(tmp_path)
