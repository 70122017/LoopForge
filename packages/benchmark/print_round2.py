"""Resume exactly at the print combination boundary. Default to network-free simulation."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path

from packages.benchmark import print_combination as boundary
from packages.benchmark import print_probe as first
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers.skillopt_combination import INSTRUCTIONS

OUT = first.OUT.with_name("print-round2-01")
ARCHIVE = first.ARCHIVE.with_name(OUT.name)
PREFIX = 509
MAX_CALLS = 600
CAP = 3_000_000


def original():
    record = json.loads(gzip.decompress((first.ARCHIVE / "receipts.json.gz").read_bytes()))
    require(record["plan"] == first.protocol(), "original plan drift")
    result = record["result"]
    require(
        len(result["receipts"]) == PREFIX
        and not result["retries"]
        and result["retained"] == 1
        and result["trace"]["attempts"][0]["decision"] == "accepted",
        "wrong parent",
    )
    return result


def protocol():
    previous = original()
    return {
        "previous_plan": digest(first.protocol()),
        "parent": digest(previous["versions"]["1"]),
        "replay": digest(previous["receipts"]),
        "replayed_count": PREFIX,
        "next_request": load(boundary.REPORT)["request_sha256"],
        "model": first.site.MODEL,
        "endpoint": first.site.ENDPOINT,
        "skillopt": first.site.SKILLOPT_VERSION,
        "seed": 17,
        "schedule": 6,
        "only_live_round": 2,
        "combination_feedback": True,
        "reuse_mixed": ["M4"],
        "max_requests_including_retries": MAX_CALLS,
        "peak_micro": CAP,
        "selection": "skillopt.evaluate_gate:hard",
        "acceptance": False,
    }


class Trial(first.Trial):
    def __init__(self, path, live=False, replay=None):
        require(not (live and replay is not None), "incompatible modes")
        self.old = original()
        prefix = self.old["receipts"]
        super().__init__(path, live, prefix if replay is None else prefix + replay)
        self.seed = 17
        self.review = replay is not None
        self.expected = load(boundary.REPORT)
        self.stopped = False
        self.prefix_cost = sum(x["cost"] for x in prefix)
        self.cap = self.prefix_cost + CAP
        calls = Counter(r["role"] for r in prefix)
        # The transport permits two extra identical transient retries across the study.
        self.limits.update(
            max_rounds=6,
            max_target_calls=calls["target"] + 560,
            max_optimizer_calls=calls["optimizer"] + 38,
        )

    def prepare(self, runner):
        budget = super().prepare(runner)
        start = budget.start_round

        def start_authorized_step():
            # Preserve the exact shuffle of the archived six-step schedule.
            # The ordinary gate and SAR flush finish before a third rollout can start.
            if self.round == 2:
                self.stopped = True
                raise first.bridge.StopSearch
            start()

        budget.start_round = start_authorized_step
        return budget

    async def send(self, arm, role, allowed, request, send):
        n = len(self.rows)
        if n < PREFIX:
            return await super().send(arm, role, allowed, request, send)
        require(self.round == 2 and not self.stopped, "outside round two")
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        if n == PREFIX:
            require(
                self.used == self.prefix_cost
                and self.mixed
                and list(self.mixed.values()) == ["M4"]
                and role == "optimizer"
                and digest(data) == self.expected["request_sha256"]
                and self.old["versions"]["1"] in user,
                "wrong continuation",
            )
            require(
                all(
                    r["content"] == old["content"] and r["request_sha256"] == old["request_sha256"]
                    for r, old in zip(self.rows, self.old["receipts"], strict=True)
                ),
                "changed prefix",
            )
            if not self.review:
                self.replay_rows = None
            print("509 matched, starting round 2", flush=True)
        if self.review:
            require(
                n < len(self.replay_rows) and digest(data) == self.replay_rows[n]["request_sha256"],
                f"resume replay drift at {n + 1}",
            )
        require(system not in (first.MIX, first.CHECK), "unexpected generation")
        if role == "target":
            phase = "probe" if self.probing else "candidate"
            require(not self.probing or not self.qid[user].startswith("V"), "validation probe")
        elif INSTRUCTIONS in user:
            payload = json.loads(user.split(INSTRUCTIONS + "\n", 1)[1].split("\n", 1)[0])
            require(payload == self.expected["feedback"], "feedback drift")
            phase = (
                "analyst"
                if "Trajectories" in user
                else "merge"
                if first.GUIDANCE in user
                else "ranking"
            )
        elif "## Selected Revise Suggestions" in user:
            phase = "rewrite"
        else:
            phase = "official"
        result = await first.site.Study.send(self, arm, role, allowed, request, send)
        self.rows[n]["phase"] = phase
        if role == "optimizer":
            print(n + 1, phase, flush=True)
        return result


async def run(path, key=None, replay=None):
    meter = Trial(path, bool(key), replay)
    start = time.monotonic()
    result = await first.search(meter, key)
    rows = meter.rows[PREFIX:]
    result.update(
        receipts=rows,
        retries=meter.retries,
        stopped_before_third=meter.stopped,
        seconds=round(time.monotonic() - start, 2),
    )
    if meter.stopped:
        result["stop"] = "authorized_round_2_complete"
    write(path / "search.json", result)
    require(
        len(rows) + len(meter.retries) <= MAX_CALLS
        and sum(x["cost"] for x in rows) == meter.used - meter.prefix_cost <= CAP,
        "budget mismatch",
    )
    tr = result["trace"]
    require(
        meter.stopped
        and tr["training_complete"]
        and len(tr["attempts"]) == 2
        and tr["selection"] == "skillopt.evaluate_gate:hard",
        "incomplete step",
    )
    step = tr["attempts"][1]
    require(
        step["parent_candidate_id"] == 1
        and result["versions"]["1"] == meter.old["versions"]["1"]
        and "analyst" in step["combination_feedback"]["sent_to"],
        "parent drift",
    )
    print(result["stop"], step["decision"], len(rows), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser()
    cmd = parser.add_mutually_exclusive_group()
    cmd.add_argument("--live", metavar="PLAN_SHA256")
    cmd.add_argument("--review", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    first.site.check_skillopt()
    spec = protocol()
    print("plan", digest(spec), flush=True)
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(spec) and not OUT.exists() and not ARCHIVE.exists(),
            "plan or repeat",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")), "missing key"
        )
        OUT.mkdir(mode=0o700, parents=True)
        write(OUT / "plan.json", spec)
        asyncio.run(run(OUT / "training", key))
        return
    with tempfile.TemporaryDirectory() as tmp:
        if args.review:
            data = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
            require(data["plan"] == spec, "wrong protocol")
            actual = data["result"]
        else:
            actual = asyncio.run(run(Path(tmp) / "simulation"))
        replay = asyncio.run(run(Path(tmp) / "replay", replay=actual["receipts"]))
        require(
            len(replay["receipts"]) == len(actual["receipts"])
            and all(actual[k] == replay[k] for k in ("versions", "retained", "trace", "stop")),
            "decision drift",
        )


if __name__ == "__main__":
    main()
