import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.evaluation.graders import Grader
from packages.loop_core.llm_client import LLMResponse
from packages.optimizers.search_value import (
    Case,
    OfflineGate,
    direct_decision,
    rewrite_once,
)

GRADER = Grader(kind="numeric")
TRAIN = [Case(i, "train", f"firm{i}", f"Q{i}", str(i)) for i in (1, 2, 3)]
ANSWERS = {1: "1", 2: "0", 3: "0"}
LOCKED = [replace(c, partition="locked_test") for c in TRAIN]
VERSIONS = {"P0": "original", "S": "new", "G1": "original", "GK": "better"}
SETTINGS = {"grader": GRADER.model_dump(), "model": "mock"}


@pytest.mark.asyncio
async def test_one_edit_only_gets_training_failures():
    client = AsyncMock()
    client.chat.return_value = LLMResponse("edited")
    assert await rewrite_once(client, "p", "goal", TRAIN, ANSWERS, GRADER) == ("edited", 2)
    client.chat.assert_awaited_once()
    payload = json.loads(client.chat.call_args.args[0][1]["content"])
    assert [f["question"] for f in payload["failures"]] == ["Q2", "Q3"]
    assert await rewrite_once(client, "p", "goal", TRAIN, {i: str(i) for i in ANSWERS}, GRADER) == (
        "p",
        0,
    )
    client.chat.assert_awaited_once()


@pytest.mark.parametrize("bad", ["validation", "locked_test", "missing", "other", "oversize"])
@pytest.mark.asyncio
async def test_bad_feedback_fails_before_call(bad):
    cases = list(TRAIN)
    answers = dict(ANSWERS)
    if bad in ("validation", "locked_test"):
        cases[0] = replace(cases[0], partition=bad)
    elif bad == "missing":
        del answers[1]
    elif bad == "other":
        answers[4] = "extra"
    client = AsyncMock()
    with pytest.raises(ValueError):
        await rewrite_once(
            client, "p", "goal", cases, answers, GRADER, max_bytes=1 if bad == "oversize" else 64000
        )
    client.chat.assert_not_called()


@pytest.mark.asyncio
async def test_direct_rejects_truncation_and_regressions():
    client = AsyncMock()
    client.chat.return_value = LLMResponse("incomplete", finish_reason="length")
    with pytest.raises(ValueError):
        await rewrite_once(client, "p", "goal", TRAIN, ANSWERS, GRADER)
    old = {1: 1, 2: 0, 3: 0}
    assert direct_decision(old, {1: 0, 2: 1, 3: 1}) == "regression"
    assert direct_decision(old, old) == "insufficient_gain"
    assert direct_decision(old, {1: 1, 2: 1, 3: 0}) == "accepted"
    with pytest.raises(ValueError):
        direct_decision(old, {1: 1})


@pytest.mark.asyncio
async def test_frozen_gate_pairs_and_counts_identical_outputs_once():
    gate = OfflineGate(VERSIONS, LOCKED, SETTINGS)

    async def answer(prompt, question):
        return (question[-1] if prompt == "better" else "1", 5)

    counted = AsyncMock(side_effect=answer)
    report = await gate.run(VERSIONS, LOCKED, SETTINGS, counted, GRADER, max_calls=9)
    assert report["calls"] == counted.await_count == 9
    assert report["units"] == 45 and report["by_arm"]["G1"]["shared_with"] == "P0"
    assert report["pairs"]["GK-G1"]["fixed"] == 2
    assert report["pairs"]["S-P0"]["fixed"] == 0
    with pytest.raises(ValueError):
        await gate.run(VERSIONS, LOCKED, SETTINGS, counted, GRADER, max_calls=9)
    assert counted.await_count == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["version", "family", "model", "budget", "grader"])
async def test_gate_checks_identity_and_budget_before_opening(bad):
    gate = OfflineGate(VERSIONS, LOCKED, SETTINGS)
    versions, cases, settings = dict(VERSIONS), list(LOCKED), dict(SETTINGS)
    if bad == "version":
        versions["GK"] = "changed"
    elif bad == "family":
        cases[0] = replace(cases[0], family="other")
    elif bad == "model":
        settings["model"] = "changed"
    grader = Grader(kind="exact") if bad == "grader" else GRADER
    answer = AsyncMock()
    with pytest.raises(ValueError):
        await gate.run(
            versions, cases, settings, answer, grader, max_calls=8 if bad == "budget" else 9
        )
    answer.assert_not_called()


@pytest.mark.asyncio
async def test_partial_result_never_reopens():
    gate = OfflineGate(VERSIONS, LOCKED, SETTINGS)
    answer = AsyncMock(side_effect=[("1", 2), (None, 0)])
    for _ in range(2):
        with pytest.raises(ValueError):
            await gate.run(VERSIONS, LOCKED, SETTINGS, answer, GRADER, max_calls=9)
    assert answer.await_count == 2
