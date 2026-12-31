"""Join named adapters by identity. Each adapter owns its upstream selection semantics."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass


async def drain(jobs):
    """Do not close a client or a shared evidence store with calls in flight."""
    group = asyncio.gather(*jobs, return_exceptions=True)
    try:
        results = await asyncio.shield(group)
    except asyncio.CancelledError:
        await group
        raise
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


@dataclass(frozen=True)
class Limits:
    requests: int
    micro_cny: int

    def __post_init__(self):
        if any(type(v) is not int or v < 0 for v in (self.requests, self.micro_cny)):
            raise ValueError("invalid budget")

    def check(self, requests, micro_cny):
        if requests > self.requests or micro_cny > self.micro_cny:
            raise ValueError("budget exceeded")


@dataclass(frozen=True)
class Arm:
    name: str
    train: Callable[[], Awaitable[dict]]


async def run_arms(planned: Mapping, adapters: list[Arm], limits: Limits) -> dict[str, dict]:
    """No partial freeze. Prepaid transports enforce limits before dispatch, here we reconcile."""
    names = [a.name for a in adapters]
    if not names or len(names) != len(set(names)) or set(names) != set(planned):
        raise ValueError("optimizer adapters do not match plan")

    async def run(adapter):
        result = await adapter.train()
        costs = [row["cost"] for row in result["receipts"]]
        if any(type(c) is not int or c < 0 for c in costs):
            raise ValueError("invalid receipt cost")
        limits.check(len(costs) + len(result["retries"]), sum(costs))
        return adapter.name, result

    return dict(await drain(run(adapter) for adapter in adapters))
