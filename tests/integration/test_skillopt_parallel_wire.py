"""Offline, using the real private SkillOpt pipes and no provider."""

import asyncio
import json
from pathlib import Path

import pytest

from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers import skillopt_runtime as runtime
from tests.integration.test_skillopt_default_worker import job

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"),
]


@pytest.fixture
def round_trip(monkeypatch):
    """Drive the worker's request function with distinct echoes and force a stage boundary."""
    original = runtime.worker_args

    def script(root, pinned, **kw):
        source, worker = original(root, pinned, **kw)[-2:]
        return [
            "-c",
            """
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

sys.path[:0] = sys.argv[1:]
import skillopt_worker as worker
import skillopt_defaults

def run(job, loader, request, trace_patch):
    def one(i):
        return request("chat", stage="analyst", user=i, system="echo")
    with ThreadPoolExecutor(16) as pool:
        echoes = list(pool.map(one, range(5)))
    final = request("chat", stage="merge", system="merge", user=echoes)
    return {"result": final}

skillopt_defaults.run = run
with redirect_stdout(sys.stderr):
    worker.main()
""",
            source,
            str(Path(worker).parent),
        ]

    monkeypatch.setattr(runtime, "worker_args", script)


async def test_out_of_order_analyst_responses_remain_paired(round_trip):
    order, replied = [], []
    signals = [asyncio.Event() for _ in range(5)]

    async def handle(event):
        assert set(event) == {"event", "stage", "user", "system"}
        if event["stage"] == "merge":
            assert replied == order[::-1]
            return event["user"]
        i = len(order)
        order.append(event["user"])
        if i:
            await asyncio.sleep(0)
        if i < 4:
            await asyncio.wait_for(signals[i].wait(), timeout=2)
        if i:
            signals[i - 1].set()
        replied.append(event["user"])
        return f"result {event['user']}"

    result = await runtime.train(job(parallel_analysts=True), handle)
    assert result["result"] == [f"result {i}" for i in range(5)]


async def test_failure_settles_other_dispatched_calls_without_merge(round_trip):
    started, settled = [], []
    limit = asyncio.Event()

    async def handle(event):
        assert event["stage"] == "analyst"
        if len(started) == 4:
            limit.set()
            raise ResourceBudgetExhausted("max_optimizer_calls")
        started.append(event["user"])
        await asyncio.wait_for(limit.wait(), timeout=2)
        await asyncio.sleep(0.01)
        settled.append(event["user"])
        return "already charged"

    with pytest.raises(ResourceBudgetExhausted, match="max_optimizer_calls"):
        await runtime.train(job(parallel_analysts=True), handle)
    assert len(settled) == 4 and sorted(settled) == sorted(started)


async def test_bad_reply_id_wakes_all_waiters(round_trip, monkeypatch):
    send = runtime._send
    submitted = 0
    barrier = asyncio.Event()

    async def invalid_first_reply(proc, msg):
        if "_analyst_id" in msg:
            if msg["_analyst_id"] != 1:  # No more usable replies after this fault.
                return
            msg = dict(msg, _analyst_id=99)
        await send(proc, msg)

    async def handle(event):
        nonlocal submitted
        assert event["stage"] == "analyst"
        submitted += 1
        if submitted == 5:
            barrier.set()
        await barrier.wait()
        return "reply"

    monkeypatch.setattr(runtime, "_send", invalid_first_reply)
    with pytest.raises(RuntimeError, match="训练器异常退出"):
        await asyncio.wait_for(runtime.train(job(parallel_analysts=True), handle), timeout=4)


@pytest.mark.parametrize("parallel", [False, True])
async def test_official_worker_preserves_phase_order(parallel):
    in_flight = peak = 0
    calls = []
    paired = asyncio.Event()

    async def handle(event):
        nonlocal in_flight, peak
        stage = event.get("stage")
        if stage != "analyst":
            assert in_flight == 0
        if event["event"] == "rollout":
            part = event["partition"]
            if part == "validation":
                return [{"id": str(i), "hard": 1, "soft": 1.0} for i in event["positions"]]
            return [
                {
                    "id": str(i),
                    "hard": i,
                    "soft": float(i),
                    "task_description": "check",
                    "task_type": "instruction",
                    "fail_reason": "example",
                    "conversation": [
                        {"role": "user", "content": f"question-{i}"},
                        {"role": "assistant", "content": f"answer-{i}"},
                    ],
                }
                for i in event["positions"]
            ]
        if stage == "analyst":
            calls.append(event["user"])
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == 2:
                paired.set()
            if parallel:
                await asyncio.wait_for(paired.wait(), timeout=2)
            await asyncio.sleep(0)
            in_flight -= 1
            return json.dumps({"patch": {"edits": []}})
        if stage in {"slow_update", "meta_skill"}:
            return json.dumps({stage + "_content": "no change"})
        if stage == "merge":
            return json.dumps({"edits": []})
        assert event["event"] != "chat"
        return True

    result = await runtime.train(job(train_count=2, rounds=4, parallel_analysts=parallel), handle)
    assert peak == (2 if parallel else 1)
    assert len(calls) == 8
    assert result["steps"] == 4
