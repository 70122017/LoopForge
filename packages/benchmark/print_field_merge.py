"""Resume the archived second print step at Merge. Offline unless explicitly pinned."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import print_fields
from packages.benchmark import print_probe as first
from packages.benchmark import print_round2 as second
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers.skillopt_probes import ProposalTrials

OUT = first.OUT.with_name("print-field-merge-01")
ARCHIVE = first.ARCHIVE.with_name(OUT.name)
PREFIX = 800
REUSED = PREFIX - second.PREFIX
CAP = 500_000
LIMIT = 52


def history():
    data = json.loads(gzip.decompress((second.ARCHIVE / "receipts.json.gz").read_bytes()))
    require(data["plan"] == second.protocol(), "changed history")
    old = data["result"]
    require(not old["retries"] and old["receipts"][REUSED]["n"] == 801, "bad prefix")
    return old


def protocol():
    old = history()
    previews = load(print_fields.ARCHIVE / "summary.json")["previews"][2:]
    require([p["request"] for p in previews] == [801, 802, 803], "wrong previews")
    return {
        "previous": digest(second.protocol()),
        "replay": digest(second.original()["receipts"] + old["receipts"][:REUSED]),
        "prefix": PREFIX,
        "max_requests_including_retries": LIMIT,
        "peak_micro": CAP,
        "model": first.site.MODEL,
        "endpoint": first.site.ENDPOINT,
        "steps": [2],
        "change": "per-field trial evidence at Merge",
        "evidence": [p["preview_sha256"] for p in previews],
        "selection": "skillopt.evaluate_gate:hard",
        "acceptance": False,
    }


class ResumeTrials(ProposalTrials):
    def merge_context(self, stage, system):
        if self.run.current_round == 1:
            self.record.setdefault("sent_to", []).append(stage)
            return first.archived_context(self.record["trials"], system)
        return super().merge_context(stage, system)


class Trial(second.Trial):
    def __init__(self, path, spec, live=False, replay=None):
        require(not (live and replay is not None), "incompatible modes")
        base = history()["receipts"][:REUSED]
        # Always use the simulated transport for the entire frozen prefix.
        super().__init__(path, replay=base + (replay or []))
        self.spec, self.live, self.audit = spec, live, replay is not None
        self.frozen_cost = sum(r["cost"] for r in self.replay_rows[:PREFIX])
        self.cap = self.frozen_cost + CAP
        counts = Counter(r["role"] for r in self.replay_rows[:PREFIX])
        self.limits.update(
            max_target_calls=counts["target"] + 41 + 24, max_optimizer_calls=counts["optimizer"] + 8
        )
        # The bridge checks a full train batch before the third-step stop hook.
        # Enforce exactly one fresh answer per case at dispatch instead.
        self.answered = set()
        self.merges = []

    def scope(self, data, role, allowed):
        # The field evidence includes the frozen M4 witness. Allow its exact
        # occurrence in the verified evidence only. Keep validation excluded.
        if role == "optimizer" and len(self.rows) >= PREFIX:
            system, user = data["messages"]
            pre, sep, rest = user["content"].partition(first.GUIDANCE)
            if sep:
                i = len(self.merges)
                require(
                    i < 3 and digest(sep + rest) == self.spec["evidence"][i], "evidence mismatch"
                )
                (q,) = self.mixed
                require(q not in pre and rest.count(q) == 1, "mixed scope")
                user = {**user, "content": pre + sep + rest.replace(q, "M4")}
                data = {**data, "messages": [system, user]}
        return super().scope(data, role, allowed)

    async def send(self, arm, role, allowed, request, send):
        n = len(self.rows)
        if n < PREFIX:
            return await super().send(arm, role, allowed, request, send)
        data = json.loads(request.content)
        user = data["messages"][1]["content"]
        if n == PREFIX:
            require(
                self.used == self.frozen_cost
                and not self.retries
                and self.round == 2
                and role == "optimizer"
                and first.GUIDANCE in user
                and digest(self.replay_rows[:PREFIX]) == self.spec["replay"]
                and all(
                    a["content"] == b["content"] and a["request_sha256"] == b["request_sha256"]
                    for a, b in zip(self.rows, self.replay_rows[:PREFIX], strict=True)
                ),
                "prefix mismatch",
            )
            require(
                digest(data) != history()["receipts"][REUSED]["request_sha256"], "unchanged merge"
            )
            if "boundary" in self.spec:
                require(self.spec["boundary"] == digest(data), "changed first live payload")
            if not self.audit:
                self.replay_rows = None
                self.review = False
                if self.live:
                    self.mode = "live"
            print("800 matched, new #801", digest(data), flush=True)
        require(n - PREFIX < LIMIT - 2 and self.round == 2, "call limit")
        if role == "optimizer":
            require(
                "Trajectories" not in user and "Generate mixed development" not in user,
                "unexpected reflection",
            )
        else:
            name = self.qid[user]
            require(
                name not in self.answered and self.probing == (name == "M4"),
                "unexpected extra target",
            )
            self.answered.add(name)
        result = await super().send(arm, role, allowed, request, send)
        if role == "optimizer" and first.GUIDANCE in user:
            self.merges.append(n + 1)
        return result


async def run(path, spec, key=None, replay=None):
    meter = Trial(path, spec, bool(key), replay)
    start = time.monotonic()
    with patch.object(first, "ArchivedTrials", ResumeTrials):
        result = await first.search(meter, key)
    rows = meter.rows[PREFIX:]
    result.update(
        receipts=rows,
        retries=meter.retries,
        merges=meter.merges,
        stopped_before_third=meter.stopped,
        seconds=round(time.monotonic() - start, 2),
    )
    write(path / "search.json", result)
    require(
        meter.stopped
        and result["trace"]["training_complete"]
        and len(result["trace"]["attempts"]) == 2
        and meter.merges == [801, 802, 803],
        "incomplete step",
    )
    require(
        len(rows) + len(meter.retries) <= LIMIT
        and sum(r["cost"] for r in rows) == meter.used - meter.frozen_cost <= CAP,
        "budget",
    )
    return result


async def offline(path, spec, replay=None):
    async def deny(*args, **kwargs):
        raise AssertionError("network disabled")

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", deny):
        return await run(path, spec, replay=replay)


def main():
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="PLAN_SHA")
    args = parser.parse_args()
    first.site.check_skillopt()
    spec = protocol()
    with tempfile.TemporaryDirectory() as tmp:
        sim = asyncio.run(offline(Path(tmp) / "mock", spec))
    spec["boundary"] = sim["receipts"][0]["request_sha256"]
    print("offline", len(sim["receipts"]), sim["merges"], "plan", digest(spec), flush=True)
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
        actual = asyncio.run(run(OUT / "training", spec, key))
        print("new", len(actual["receipts"]), len(actual["retries"]), actual["retained"])


if __name__ == "__main__":
    main()
