"""Meter single-shot and tool-loop calls at the same boundary. No default network client."""

import json
import threading
import time
from dataclasses import dataclass

from .runner import Limits


@dataclass(frozen=True)
class Tariff:
    input_micro: int
    output_micro: int

    def cost(self, x, y):
        if any(type(t) is not int or t < 0 for t in (x, y, self.input_micro, self.output_micro)):
            raise ValueError("invalid usage")
        return self.input_micro * x + self.output_micro * y


class CallLedger:
    """Conservative reservation survives provider failures. Never append to an old run."""

    def __init__(self, path, limits: Limits, tariff: Tariff, max_output: int):
        if type(max_output) is not int or max_output <= 0:
            raise ValueError("invalid output cap")
        self.path = path
        self.limits = limits
        self.tariff = tariff
        self.max_output = max_output
        self.lock = threading.Lock()
        self.used = self.count = 0
        self.pending = {}
        path.touch(mode=0o600, exist_ok=False)

    def record(self, event):
        with self.path.open("a") as f:
            f.write(json.dumps(event) + "\n")

    def reserve(self, label, job, payload):
        if payload.get("max_tokens", self.max_output) != self.max_output:
            raise ValueError("unexpected output cap")
        size = len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode())
        amount = self.tariff.cost(size + 2048, self.max_output)
        with self.lock:
            self.limits.check(self.count + 1, self.used + amount)
            self.count += 1
            self.used += amount
            self.pending[self.count] = amount
            event = {"n": self.count, "label": label, "job": job, "reserved": amount}
            self.record(event)
            return event

    def settle(self, event, usage, elapsed):
        x, y = usage["prompt_tokens"], usage["completion_tokens"]
        cost = self.tariff.cost(x, y)
        with self.lock:
            n = event["n"]
            if n not in self.pending or self.pending[n] != event["reserved"]:
                raise ValueError("unknown or settled reservation")
            amount = self.pending.pop(n)
            self.used += cost - amount
            row = {"n": n, "input": x, "output": y, "cost": cost, "elapsed_ms": elapsed}
            self.record(row)
            if cost > amount or y > self.max_output:
                self.used = max(self.used, self.limits.micro_cny)
                raise ValueError("over reservation")
            return row

    def invoke(self, answer, label, job, payload):
        event = self.reserve(label, job, payload)
        start = time.monotonic()
        result = answer(payload)
        row = self.settle(event, result["usage"], round((time.monotonic() - start) * 1000))
        return result, row
