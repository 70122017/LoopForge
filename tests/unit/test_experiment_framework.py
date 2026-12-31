"""Shared experiment controls. Offline only."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from packages.experiments.runner import Arm, Limits, run_arms
from packages.experiments.transport import CallLedger, Tariff


def test_names_and_barrier():
    done = []

    async def train(name):
        await asyncio.sleep(0)
        done.append(name)
        return {"name": name, "receipts": [{"cost": 2}], "retries": [{}]}

    def arm(name):
        return Arm(name, lambda: train(name))

    def collect(names, limits=None):
        limits = limits or Limits(2, 2)
        return asyncio.run(run_arms({"a": {}, "b": {}}, [arm(n) for n in names], limits))

    for names in (["a"], ["b", "b"], ["a", "x"]):
        with pytest.raises(ValueError, match="adapters"):
            collect(names)
    assert not done
    assert collect(["b", "a"])["a"]["name"] == "a"
    for limits in (Limits(1, 2), Limits(2, 1)):
        with pytest.raises(ValueError, match="budget"):
            collect(["a", "b"], limits)
    assert len(done) == 6


def test_error_waits_for_other_arms():
    done = []

    async def fail():
        raise RuntimeError("training")

    async def slower():
        await asyncio.sleep(0.01)
        done.append("settled")
        return {"receipts": [], "retries": []}

    with pytest.raises(RuntimeError, match="training"):
        asyncio.run(run_arms({"a": 0, "b": 0}, [Arm("a", fail), Arm("b", slower)], Limits(1, 1)))
    assert done == ["settled"]


def test_concurrent_budget_and_reconciliation(tmp_path):
    path = tmp_path / "calls"
    ledger = CallLedger(path, Limits(10, 5000), Tariff(2, 8), 10)

    def reserve(_):
        try:
            return ledger.reserve("a", "task", {})
        except ValueError:
            return None

    with ThreadPoolExecutor(4) as pool:
        (event,) = filter(None, pool.map(reserve, range(10)))
    usage = {"prompt_tokens": 10, "completion_tokens": 4}
    assert ledger.settle(event, usage, 1)["cost"] == 52
    assert ledger.used == 52
    with pytest.raises(ValueError, match="settled"):
        ledger.settle(event, usage, 2)
    with pytest.raises(FileExistsError):
        CallLedger(path, Limits(10, 5000), Tariff(2, 8), 10)
    assert ledger.used == 52


def test_timeout_keeps_reservation_and_blocks_overrun(tmp_path):
    ledger = CallLedger(tmp_path / "log", Limits(1, 10000), Tariff(2, 8), 10)
    sent = []

    def timeout(_):
        sent.append(1)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        ledger.invoke(timeout, "a", "one", {})
    with pytest.raises(ValueError, match="budget"):
        ledger.invoke(timeout, "a", "two", {})
    assert sent == [1] and ledger.used > 0 and ledger.pending


@pytest.mark.parametrize("x", [True, -1, 1.5])
def test_invalid_usage(x):
    with pytest.raises(ValueError):
        Tariff(2, 8).cost(x, 2)
