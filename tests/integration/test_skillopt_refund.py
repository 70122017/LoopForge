"""Recheck the real stage-two receipts. These tests must never contact a model."""

import json
from itertools import product

import httpx
import pytest

from packages.benchmark import skillopt_refund as trial
from packages.benchmark.materials import digest, load

RECORD_HASH = "139e2306ec2b4057f1e9e5b42410f0de92bdc1a316ba2dec2036505626b4996d"


def test_each_refund_output_against_frozen_reference():
    record = load(trial.ARCHIVE)
    assert digest(record) == RECORD_HASH
    plan = record["protocol"]
    assert plan == trial.protocol() and not plan["acceptance"]
    assert len(plan["cases"]) == 12
    assert set(trial.DEV + trial.VAL) == set(
        product(("大额", "小额"), ("齐全", "缺失"), ("邮件", "短信", "无"))
    )
    calls = record["receipts"]
    targets = [r for r in calls if r["role"] == "target"]
    assert len(targets) == 24 and len(calls) == 27
    result = record["result"]
    assert sum(c["input"] + c["output"] for c in calls) == result["tokens"] == 9450
    assert (
        sum(2 * c["input"] + 8 * c["output"] for c in calls)
        == result["peak_uncached_micro_cny"]
        == 27798
    )
    # Independently inspect both raw answers per condition, including right fields on wrong rows.
    misses = {}
    seen = set()
    for batch in result["trace"]["batches"]:
        for case_id, execution_id in zip(batch["case_ids"], batch["execution_ids"], strict=True):
            case = plan["cases"][case_id - 1]
            label = case["label"]
            assert (label, batch["candidate_id"]) not in seen
            seen.add((label, batch["candidate_id"]))
            actual = json.loads(targets[execution_id - 1]["content"])
            expected = json.loads(case["expected_answer"])
            assert set(actual) == set(expected) and type(actual["通知"]) is bool
            if batch["candidate_id"] is None:
                if actual != expected:
                    misses[label] = {key for key in expected if actual[key] != expected[key]}
            else:
                assert actual == expected
    assert len(seen) == 24
    assert misses == {
        "D1": {"去向"},
        "D3": {"通知"},
        "D6": {"通知"},
        "V1": {"去向"},
        "V2": {"通知"},
        "V4": {"去向", "通知"},
    }
    assert result["retained"] == 1 and result["stop"] == "target_reached"
    candidate = trial.ARCHIVE.with_name("skillopt-refund-candidate.txt").read_text(encoding="utf-8")
    assert candidate == result["versions"]["1"]
    assert candidate.split("## 输出格式")[1] == trial.SEED.split("## 输出格式")[1]


@pytest.mark.asyncio
async def test_refund_replay_reconstructs_exact_requests_without_network(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("attempted a model request during replay")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    result = await trial.review(load(trial.ARCHIVE))
    [attempt] = result["trace"]["attempts"]
    assert [call["stage"] for call in attempt["calls"]] == ["analyst", "analyst", "merge"]
    assert attempt["validation"]["fixed"] == [7, 8, 10]
    for split in ("development", "validation"):
        assert not attempt[split]["regressed"] and not attempt[split]["lost_checks"]


def test_refund_rejects_validation_context_before_send(tmp_path):
    meter = trial.RefundMeter(tmp_path)
    data = {
        "messages": [
            {"role": "system", "content": trial.SEED},
            {"role": "user", "content": "仅给出建议 " + trial.protocol()["cases"][6]["question"]},
        ],
        "temperature": 0.7,
        "max_tokens": 2048,
        "response_format": {"type": "json_object"},
    }
    with pytest.raises(trial.StopSearch, match="out-of-scope"):
        meter.check_scope("refund", "optimizer", set(), data)
