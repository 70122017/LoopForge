"""Offline boundary replay of the measured print combination. Never answer request 510."""

import asyncio
import gzip
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import print_probe as trial
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_combination import INSTRUCTIONS

REPORT = trial.ARCHIVE.with_name("print-combination-01.json")


class Boundary(Exception):
    """The first prompt without an archived answer."""


class Replay(trial.Trial):
    def __init__(self, path, live, replay):
        require(not live and len(replay) == 509, "offline prefix required")
        super().__init__(path, False, replay)
        # The archived one-step seed 19 and six-step seed 17 both start with batch 20.
        self.seed = 17
        self.limits["max_rounds"] = 6

    async def send(self, arm, role, allowed, request, send):
        if len(self.rows) == len(self.replay_rows):
            data = json.loads(request.content)
            self.scope(data, role, allowed)
            require(
                self.round == 2
                and role == "optimizer"
                and all(
                    a["content"] == b["content"] and a["request_sha256"] == b["request_sha256"]
                    for a, b in zip(self.rows, self.replay_rows, strict=True)
                ),
                "unexpected boundary",
            )
            raise Boundary(data)
        return await super().send(arm, role, allowed, request, send)


async def offline():
    record = json.loads(gzip.decompress((trial.ARCHIVE / "receipts.json.gz").read_bytes()))
    require(record["plan"] == trial.protocol(), "plan mismatch")
    result = record["result"]

    async def deny(*args, **kwargs):
        raise AssertionError("No network for boundary replay")

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(trial, "Trial", Replay),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", deny),
    ):
        try:
            await trial.run(Path(tmp) / "training", replay=result["receipts"])
        except Boundary as stop:
            request = stop.args[0]
        else:
            raise AssertionError("round two was not reached")
    system, user = [m["content"] for m in request["messages"]]
    require(
        "analysis" in system and "Trajectories" in user and result["versions"]["1"] in user,
        "wrong phase or parent",
    )
    _, marker, body = user.partition(INSTRUCTIONS + "\n")
    require(marker and body, "missing feedback")
    payload = json.loads(body.split("\n", 1)[0])
    review = payload["previous_combination"]
    current = payload["current_development"]
    step = result["trace"]["attempts"][0]
    stats = step["verification"]["merged"]["development"]
    require(
        review["selection"] == "accepted"
        and review["regressed"] == stats["regressed"]
        and review["fixed"] == stats["fixed"]
        and current["still_regressed"] == stats["regressed"]
        and current["still_lost"] == [pair for pair in stats["lost_checks"] if pair[1] != "$"],
        "loss mismatch",
    )
    task = trial.source()[0]
    for case in review["counterexamples"]:
        key = f"D{int(case['case'][1:]):02}"
        c = task["cases"][key]
        before, after = [
            r["content"]
            for r in result["receipts"]
            if r["case"] == key and r["phase"] in ("replayed", "candidate")
        ]
        require(
            (case["question"], case["expected"], case["before"], case["after"])
            == (c["question"], c["expected_answer"], before, after),
            "incorrect evidence",
        )
    require(
        all(
            m["question"] not in user
            for m in result["trace"]["proposal_verification"]["mixed_cases"]
        ),
        "provisional example leaked",
    )
    return {
        "matched_requests": len(result["receipts"]),
        "new_model_requests": 0,
        "boundary": "round 2 first analyst input, unanswered",
        "request_sha256": digest(request),
        "feedback": payload,
    }


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    audit = asyncio.run(offline())
    if REPORT.exists():
        require(json.loads(REPORT.read_text()) == audit, "archived feedback mismatch")
    else:
        trial.write(REPORT, audit)
    print(audit["boundary"], audit["request_sha256"])
