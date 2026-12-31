import json

import httpx
import pytest

from packages.adapters.protocol import AdapterRequest
from packages.benchmark import finqa_g02_acceptance as gate
from packages.benchmark.finqa_g02_search import ENDPOINT, StopSearch
from packages.loop_core.llm_client import LLMConfig

PROMPTS = {arm: f"Frozen prompt {arm}" for arm in "ABCD"}
ROWS = [
    {
        "pre_text": [],
        "post_text": [],
        "table": [],
        "qa": {"question": str(i), "answer": "private-reference"},
    }
    for i in range(60)
]


def body(index=0, arm="A"):
    data = gate.exp.pilot.body(ROWS[index])
    data["temperature"] = 0.0
    data["messages"][0]["content"] = PROMPTS[arm]
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["role", "order", "prompt", "answer", "budget"])
async def test_deny_out_of_scope_before_send(tmp_path, reason):
    meter = gate.AcceptanceMeter(tmp_path, gate.request_plan(ROWS, PROMPTS))
    data = body(int(reason == "order"))
    role = "optimizer" if reason == "role" else "target"
    if reason == "prompt":
        data["messages"][0]["content"] += " edited"
    if reason == "answer":
        data["messages"][1]["content"] += "private-reference"
    if reason == "budget":
        meter.used = 1_999_999
    with pytest.raises(StopSearch):
        await meter.send(
            None,
            role,
            None,
            httpx.Request("POST", ENDPOINT, json=data),
            lambda _: pytest.fail("unexpected HTTP call"),
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_four_frozen_arms_through_real_adapter_offline(tmp_path, monkeypatch):
    async def reply(self, request):
        assert b"private-reference" not in request.content
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 100, "completion_tokens": 5},
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    plan = gate.request_plan(ROWS, PROMPTS)
    meter = gate.AcceptanceMeter(tmp_path, plan)
    runner = gate.guarded_runner(None, meter, None, None)
    cfg = LLMConfig(
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com",
        api_key="offline",
        json_output=True,
        thinking_disabled=True,
        max_tokens=192,
    )
    adapter = runner._create_adapter(None, cfg)
    try:
        for arm, prompt in PROMPTS.items():
            for i in range(60):
                question = body(i, arm)["messages"][1]["content"]
                req = AdapterRequest("0", str(i), "prompt", prompt, {"question": question})
                assert (await adapter.execute(req)).answer == "{}"
        with pytest.raises(StopSearch):
            await adapter.execute(req)
    finally:
        await adapter.llm.close()
    cohort = {
        "acceptance_budget": {
            "calls": {"target": 240},
            "retries_included": 0,
            "tokens_used": 240 * 105,
        }
    }
    costs = gate.reconcile(tmp_path, plan, cohort)
    assert costs["total"]["requests"] == 240
    assert all(cost["requests"] == 60 for cost in costs["arms"].values())
    assert "private-reference" not in json.dumps(plan)


def test_no_accidental_release_or_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "OUT", tmp_path / "attempt")
    monkeypatch.setattr(gate, "prepare", lambda: ({}, []))
    monkeypatch.setattr(gate.exp.pilot, "credentials", lambda: pytest.fail("key access"))
    monkeypatch.setattr(gate.logging, "disable", lambda _: None)
    gate.main([])
    with pytest.raises(SystemExit):
        gate.main(["--release-once"])
    gate.OUT.mkdir()
    with pytest.raises(SystemExit):
        gate.main(["--release-once", "--confirm-240-requests-2-cny"])


def test_formula_diagnostic_never_replaces_the_answer():
    from packages.benchmark.finqa_g02_acceptance_audit import rescore

    outcomes, stats = rescore(['{"answer":3,"expression":"2+2"}', '{"answer":4}'], ["4", "4"])
    assert outcomes == {(1, 1): False, (2, 1): True}
    assert stats == {
        "correct": 1,
        "expression_correct": 1,
        "expression_unavailable": 1,
        "incorrect_answer_with_correct_expression": 1,
    }


def test_acceptance_archive_is_paired_and_conserves_usage():
    saved = gate.load(gate.ARCHIVE.with_name("finqa-g02-acceptance.json"))
    assert saved["search_sha256"] == gate.digest(gate.ARCHIVE.read_bytes())
    assert saved["retries"] == 0 and saved["usage"]["total"]["requests"] == 240
    for key in ("requests", "input", "output", "cached"):
        assert sum(r[key] for r in saved["usage"]["arms"].values()) == saved["usage"]["total"][key]
    assert saved["usage"]["total"]["peak_uncached_cny"] <= 2
    for label, pair in saved["pairs"].items():
        new, old = (saved["arms"][a] for a in label.split("-"))
        assert pair["paired"] == saved["planned_per_arm"] == 60
        assert pair["missing"] == 0 and pair["families"] == 36
        assert new["correct"] == pair["kept"] + pair["fixed"]
        assert old["correct"] == pair["kept"] + pair["regressed"]
        assert len({r["case_id"] for r in pair["changes"]}) == pair["fixed"] + pair["regressed"]
        if label.endswith("-A"):
            assert pair["regressed"] > 0 and new["recommendation"] == "keep_baseline"
