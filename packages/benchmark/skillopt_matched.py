"""Four matched development batches. No optimizer extensions. Offline unless explicitly pinned."""

import argparse
import asyncio
import json
import logging
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import skillopt_value_review as audit
from packages.benchmark import skillopt_value_study as value
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import ROOT, require, write

joint = value.joint
base = joint.base
site = base.site
OUT = ROOT / "benchmark_runs/skillopt-matched-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skillopt-matched-01"
ARMS = ("official", "direct")


class Meter(value.OfficialMeter):
    training_requests = 600
    train_cap = 3000000
    test_requests = 224

    async def send(self, arm, role, allowed, request, send):
        pos = len(self.rows)
        response = await super().send(arm, role, allowed, request, send)
        if role == "optimizer":
            # Retain the actual request body, never HTTP headers.
            self.rows[pos]["editor_input"] = json.loads(request.content)
        return response


def batches(task):
    pool = list(task["cases"])
    return [[pool[i] for i in batch] for batch in base.batches()]


def exposure(task, arm, run):
    """Recount evidence in actual direct inputs and official reflection calls."""
    seen = {i: [] for i in range(1, 5)}
    answers = {}
    for row in run["receipts"]:
        if row["role"] != "optimizer":
            if row["case"].startswith("D"):
                answers[row["case"]] = row["content"]
            continue
        body = row["editor_input"]
        require(digest(body) == row["request_sha256"], "editor payload drift")
        text = body["messages"][1]["content"]
        if arm == "direct":
            dev = json.loads(text.rsplit("## 本轮开发结果\n", 1)[1])
            for item in dev:
                k = item["id"]
                c = task["cases"][k]
                require(
                    c["partition"] == "train"
                    and item["question"] == c["question"]
                    and item["reference"] == c["expected_answer"]
                    and item["actual"] == answers[k]
                    and "last_rejected_actual" not in item,
                    "direct exposure",
                )
                seen[row["step"]].append(k)
        else:
            for k, c in task["cases"].items():
                if "Task: " + c["question"] in text:
                    require(
                        c["partition"] == "train"
                        and c["expected_answer"] in text
                        and "[user] " + c["question"] + "\n[assistant] " + answers[k] in text,
                        "official exposure",
                    )
                    seen[row["step"]].append(k)
    for step, keys in enumerate(batches(task), 1):
        require(
            Counter(seen[step]) == Counter(keys),
            f"{arm} step {step} evidence mismatch {seen[step]}",
        )
    return [sorted(s) for s in seen.values()]


def freeze(t, group):
    task = base.training(t, "B")
    a, b = group["official"], group["direct"]
    require(joint.review.check_sharing(group, arms=ARMS, fork_at_rewrite=False) == 28, "seed")
    require(not any("soft_scores" in x for x in a["trace"]["batches"]), "field soft score")
    require(exposure(task, "direct", b) == exposure(task, "official", a), "different questions")
    return {
        "original": t["seed"],
        **audit.official_snapshots(t, a),
        **value.direct_texts(task, b, matched=True),
    }


class Experiment:
    VERSIONS = ARMS

    def __init__(self, mock=False):
        self.mock = mock

    def plan(self):
        spec = joint.plan()
        spec.update(
            mode="matched-mock" if self.mock else "matched",
            tasks={n: joint.task(n, variant=3 if self.mock else 9) for n in spec["tasks"]},
            train=dict.fromkeys(ARMS, 64),
            arms={
                "official": {
                    "update_mode": "rewrite_from_suggestions",
                    "gate_appendix": True,
                    "repeat_mode": "off",
                    "history": False,
                    "verify_suggestions": False,
                },
                "direct": {"editor": value.paired.EDITOR},
            },
            editor={"official": "rewrite_from_suggestions", "direct": "direct full revision"},
            comparison="Current 16 D only for both editors, own history, whole-JSON scoring, all released D for regression, official hard gate.",
            shared="12 V and first 16 D seed answers charged to each path, independently trained thereafter.",
            training_cap=[Meter.training_requests, Meter.train_cap],
            test_cap=[224, 1000000],
            max_calls=2848,
            max_micro=14000000,
        )
        for n, t in spec["tasks"].items():
            dev = {k: v for k, v in t["cases"].items() if k.startswith("D")}
            prior = ARCHIVE.with_name("skillopt-diagnostic-01")
            require(dev == json.loads((prior / "dev.json").read_text())[n], "development drift")
            require(
                t["seed"]
                == (ARCHIVE.with_name("skillopt-three-01") / f"{n}-original.txt").read_text(),
                "original drift",
            )
            require(
                len({c["question"] for c in t["cases"].values()}) == 108
                and all(
                    len(
                        {
                            x["partition"]
                            for x in t["cases"].values()
                            if x["family_id"] == c["family_id"]
                        }
                    )
                    == 1
                    for c in t["cases"].values()
                ),
                "split",
            )
        return spec

    def assess(self, record):
        spec = self.plan()
        require(spec == record["plan"], "plan drift")
        totals = Counter()
        businesses = {}
        for n, t in spec["tasks"].items():
            group = record["results"][n]
            frozen = freeze(t, group)
            require(record["frozen"][n] == frozen, "freeze drift")
            scored, test_usage = audit.score_test(t, group["test"], frozen, spec["test_cap"])
            totals.update(test_usage)
            official = audit.base.review_path(
                n, t, "B", group["official"], verify_suggestions=False
            )
            arms = {
                "official": joint.review.frozen_metrics(
                    official, t, "official", group["official"], frozen, scored
                ),
                "direct": audit.direct_report(group["direct"], frozen, scored),
            }
            for a, r in arms.items():
                u = r["usage"]
                require(
                    u["logical"] <= spec["training_cap"][0]
                    and u["cap_micro"] <= spec["training_cap"][1],
                    "training cap",
                )
                totals.update(u)
                r["development_deltas"] = audit.training_deltas(t, group[a], r["training"])
            businesses[n] = {
                "arms": arms,
                "shared": 28,
                "test_usage": test_usage,
                "matched_development": batches(base.training(t, "B")),
                "official_vs_direct": audit.compare(
                    scored[digest(frozen["direct-final"])], scored[digest(frozen["official-final"])]
                ),
            }
        require(
            totals["logical"] <= spec["max_calls"] and totals["cap_micro"] <= spec["max_micro"],
            "budget",
        )
        return {
            "businesses": businesses,
            "total": dict(totals),
            "elapsed_seconds": record["elapsed_seconds"],
        }


async def execute(exp, path, p, key=None):
    require(p == exp.plan() and exp.mock == (not key), "plan drift")
    joint.runtime.source_bytes()
    path.mkdir(parents=True)
    write(path / "plan.json", p)
    mode = "mock" if exp.mock else "live"
    key = key or "offline"
    slots = asyncio.Semaphore(20)
    frozen = {}

    async def business(n, t):
        task = base.training(t, "B")
        owner = Meter(path / n / "official", task, "B", mode, slots)
        direct = Meter(path / n / "direct", task, "B", mode, slots)
        owner.label = n + "-official"
        direct.label = n + "-direct"

        async def official():
            try:
                return await base.train(owner, key, **p["arms"]["official"])
            finally:
                owner.ready.set()

        a, b = await site.drain([official(), value.direct(direct, key, owner, matched=True)])
        frozen[n] = freeze(t, {"official": a, "direct": b})

    await site.drain(business(n, t) for n, t in p["tasks"].items())
    require(len(frozen) == 2, "missing freeze")
    write(path / "freeze.json", frozen)
    print("Frozen", digest(frozen), flush=True)

    async def test(n):
        m = Meter(path / n / "test", p["tasks"][n], "test", mode, slots, frozen=frozen[n])
        m.cap = p["test_cap"][1]
        result = await site.acceptance(m, key, size=32)
        require(not m.retries and len(m.rows) <= 224 and m.used <= m.cap, "acceptance")
        write(m.directory / "test.json", result)

    await site.drain(test(n) for n in frozen)


def report(exp, path, folder):
    total = value.archive(exp, path, folder)["total"]
    audit.export_decisions(folder)
    require(audit.export(folder) == total, "export mismatch")
    print(total)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--mock", action="store_true")
    group.add_argument("--live-plan-sha")
    group.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    exp = Experiment(args.mock)
    p = exp.plan()
    print(p["mode"], digest(p), flush=True)
    if args.mock:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", joint.prior.replay.deny),
        ):
            path = Path(tmp)
            asyncio.run(execute(exp, path / "mock", p))
            report(exp, path / "mock", path / "archive")
    if args.live_plan_sha:
        from dotenv import dotenv_values

        require(
            args.live_plan_sha == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "already started or plan drift",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
        require(bool(key), "missing key")
        asyncio.run(execute(exp, OUT, p, key))
    if args.verify or args.live_plan_sha:
        report(exp, OUT, ARCHIVE)
