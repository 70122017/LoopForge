"""Project one trial to a public request, then meter the fixture event stream."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.adapters.protocol import AdapterRequest
from packages.loop_core.budget import BudgetConfig, BudgetTracker

from .materials import canonical, digest

WORKER = Path(__file__).with_name("worker.py")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


def request_for(frozen, version, case, repeat):
    # The worker has no use for grade, split, family, case ID or group identity.
    return AdapterRequest(
        run_id="simulation",
        case_id=case["input_sha256"],
        artifact_type="skill" if version["skill"] else "prompt",
        artifact_content=frozen["prompts"][version["prompt"]],
        input={
            "task": case["public"],
            "repeat": repeat,
            "tools": version["tools"],
            "skill": frozen["skills"].get(version["skill"]),
        },
        timeout_ms=frozen["config"]["timeout_ms"],
    )


def fixture_plan(req: AdapterRequest):
    # Run only the bundled trusted worker in an empty environment, never user code.
    payload = {**req.input, "prompt": req.artifact_content}
    with TemporaryDirectory(prefix="loopforge-trial-") as cwd:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(WORKER.resolve())],
            cwd=cwd,
            env={},
            input=canonical(payload).encode(),
            capture_output=True,
            timeout=5,
            check=True,
        )
    return json.loads(result.stdout)


class Meter:
    """Charge each simulated call before accepting its output. Wall time is virtual."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.elapsed_ms = 0
        self.calls = 0
        self.stopped = None
        self.budget = BudgetTracker(
            BudgetConfig(max_tokens=cfg["max_tokens"], max_seconds=cfg["max_seconds"]),
            clock=lambda: self.elapsed_ms / 1000,
        )

    def exhaust(self):
        if self.calls >= self.cfg["max_calls"]:
            return "max_calls"
        return self.budget.resource_exhaustion_reason()

    def consume(self, event, remaining_ms):
        self.stopped = self.exhaust()
        if remaining_ms <= 0 and not self.stopped:
            return None, "timeout"
        tokens = event["input_tokens"] + event["output_tokens"]
        if tokens > self.budget.remaining()["tokens"]:
            self.stopped = "max_tokens"
        if self.stopped:
            return None, "budget_exceeded"
        self.calls += 1
        self.budget.record_tokens(tokens)
        run_left = self.cfg["max_seconds"] * 1000 - self.elapsed_ms
        ms = min(event["elapsed_ms"], remaining_ms, run_left)
        self.elapsed_ms += ms
        if ms < event["elapsed_ms"]:
            if ms == run_left:
                self.stopped = "max_seconds"
            return {
                **event,
                "elapsed_ms": ms,
                "tool": None,
            }, "budget_exceeded" if self.stopped else "timeout"
        return event, "ok"


def execute(req, meter, planner=fixture_plan):
    response = {
        "status": "not_run",
        "reason": meter.stopped or meter.exhaust(),
        "answer": None,
        "events": [],
        "tool_calls": None,
        "latency_ms": 0,
        "calls": 0,
        **dict.fromkeys(TOKEN_FIELDS, 0),
        "tool_cost": None,
        "cost": None,
        "skill_mounted": False,
        "skill_read": None,
        "loaded_skill_sha256": None,
    }
    if response["reason"]:
        return response
    try:
        plan = planner(req)
    except subprocess.TimeoutExpired:
        return {**response, "status": "timeout", "reason": "fixture_watchdog"}
    response["tool_calls"] = []
    for event in plan["events"]:
        charged, status = meter.consume(event, req.timeout_ms - response["latency_ms"])
        if charged:
            response["calls"] += 1
            response["events"].append(charged)
            response["latency_ms"] += charged["elapsed_ms"]
            for k in TOKEN_FIELDS:
                response[k] += charged[k]
            if charged["tool"] is not None:
                response["tool_calls"].append(charged["tool"])
        if status != "ok":
            response.update(
                status=status if response["calls"] else "not_run", reason=meter.stopped or status
            )
            break
    else:
        response.update(status="ok", answer=plan["answer"])
    if response["calls"] and req.input["skill"]:
        response["skill_mounted"] = True
        response["skill_read"] = plan["skill_read"]
        if response["skill_read"]:
            response["loaded_skill_sha256"] = digest(req.input["skill"])
    return response
