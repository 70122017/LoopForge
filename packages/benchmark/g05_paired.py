"""One sealed, development-only G05a pair per task. Default mode is offline."""

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout

import httpx

from packages.benchmark.g05_claims import (
    EDIT,
    ENDPOINT,
    MODEL,
    TARGET,
    StopSearch,
    StudyMeter,
    require,
    save,
)
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.minutes_pilot import EXAMPLES, ROOT
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_evolution import EDITOR, DevCase, Task
from packages.optimizers.instruction_repair import BOUNDARY_EDITOR, PairedRepair

OUT = ROOT / "benchmark_runs/g05a-paired-01"
HASHES = {
    "venue": "cd0c2576fc35843fbe057ab00ad6381e56343bdb4cb086e71698f3cb171f80f1",
    "collection": "660a66d23b70b41d6ec244d12564d97185f9a8ca3defaa991cfb3c7dd8835a3d",
}
MAX_CALLS = 128
MAX_MICRO_CNY = 1_000_000


def material(name):
    require(name in HASHES, "unknown task")
    data = load(EXAMPLES / "g05_paired" / (name + ".json"))
    require(digest(data) == HASHES[name], "task changed")
    raw = data["task"]
    task = Task(
        **{
            **raw,
            "allowed_literals": tuple(raw["allowed_literals"]),
            "critical": tuple(raw["critical"]),
        }
    )
    dev = [
        DevCase(
            partition="dev",
            ident=f"D{i:02}",
            family=source,
            question=question,
            condition=kind,
            expected={"route": route, "count": count},
        )
        for i, (source, kind, question, route, count) in enumerate(data["rows"], 1)
    ]
    require(
        len(dev) == len({c.family for c in dev}) == len({c.question for c in dev}) == 12
        and all(
            c.expected["route"] in task.allowed_literals
            and type(c.expected["count"]) is int
            and str(c.expected["count"]) in c.question
            for c in dev
        ),
        "bad development set",
    )
    return task, dev


def protocol():
    return {
        "protocol": "g05a-paired-dev-v1",
        "partition": "dev",
        "order": list(HASHES),
        "materials": HASHES,
        "cases_per_task": 12,
        "enum_fields": ["route"],
        "target": TARGET,
        "editor": EDIT,
        "endpoint": ENDPOINT,
        "editor_hashes": [digest(EDITOR), digest(BOUNDARY_EDITOR)],
        "trigger": "first of C1,E2 with a whole-case fix and regression or critical loss",
        "arms": ["A", "B"],
        "proposals_per_arm": 1,
        "no_trigger": "stop, no substitution",
        "max_calls": MAX_CALLS,
        "max_micro_cny": MAX_MICRO_CNY,
        "per_task": 64,
        "sources": {
            f: digest((ROOT / f).read_bytes())
            for f in (
                "packages/optimizers/instruction_evolution.py",
                "packages/optimizers/instruction_repair.py",
                "packages/benchmark/finqa_g02_search.py",
                "packages/benchmark/g05_paired.py",
            )
        },
    }


def preview():
    tasks = {name: material(name) for name in HASHES}
    questions = [c.question for _, dev in tasks.values() for c in dev]
    require(len(questions) == len(set(questions)), "overlapping inputs")
    return {
        "settings": digest(protocol()),
        "tasks": list(tasks),
        "cases": len(questions),
        "max_requests": MAX_CALLS,
        "max_cny": MAX_MICRO_CNY / 1e6,
    }


class Channel:
    def __init__(self, http, meter, name, task, cases):
        self.http, self.meter, self.name = http, meter, name
        self.task, self.cases = task, cases
        self.packet = None

    async def chat(self, messages, *, tag, max_retries):
        require(tag in ("g05_edit", "g05_answer") and max_retries == 1, "invalid operation")
        require([m["role"] for m in messages] == ["system", "user"], "invalid roles")
        system, user = [m["content"] for m in messages]
        edit = tag == "g05_edit"
        if edit:
            packet = json.loads(user)
            require(
                system in (EDITOR, BOUNDARY_EDITOR)
                and packet["task_contract"] == self.task.contract
                and [(c["id"], c["question"], c["expected"]) for c in packet["cases"]]
                == [(c.ident, c.question, c.expected) for c in self.cases],
                "invalid development feedback",
            )
            if system == BOUNDARY_EDITOR:
                require(self.packet == user and packet["last_rejection"], "unpaired editor")
            self.packet = user
        else:
            require(
                user in {c.question for c in self.cases}
                and system.startswith(self.task.prefix)
                and system.endswith(self.task.suffix),
                "invalid target input",
            )
        body = {**(EDIT if edit else TARGET), "messages": messages}
        request = self.http.build_request("POST", ENDPOINT, json=body)
        response = await self.meter.send(
            self.name, "optimizer" if edit else "target", digest(body), request, self.http.send
        )
        result = response.json()
        require(result["model"] == MODEL, "unexpected model")
        usage = result["usage"]
        return LLMResponse(
            result["choices"][0]["message"]["content"],
            LLMUsage(usage["prompt_tokens"], usage["completion_tokens"], MODEL),
        )


def review(root):
    from packages.benchmark.finqa_g02_audit import read_receipts, usage

    settings = load(root / "protocol.json")
    require(settings == protocol(), "protocol changed")
    receipts = read_receipts(root, arms=tuple(HASHES), max_calls=MAX_CALLS, money=MAX_MICRO_CNY)
    runs = {}
    for name in HASHES:
        report = load(root / (name + ".json"))
        rows = [r for r in receipts if r["arm"] == name]
        require(
            report["complete"]
            and report["partition"] == "dev"
            and report["calls"] == len(rows) == len(report["receipts"]) <= 64,
            "incomplete task",
        )
        for rec, actual in zip(report["receipts"], rows, strict=True):
            require(
                rec["complete"]
                and rec["input_tokens"] == actual["input"]
                and rec["output_tokens"] == actual["output"]
                and rec["role"] == ("g05_edit" if actual["role"] == "optimizer" else "g05_answer"),
                "unmatched receipt",
            )
        for event in report["attempts"]:
            i = event["receipt_start"]
            require(
                rows[i]["request_sha256"] == digest({**EDIT, "messages": event["messages"]})
                and report["receipts"][i]["response_hash"] == digest(event["response"]),
                "editor record mismatch",
            )
        require(len(report["attempts"]) <= 4, "edit limit")
        if report["trigger"]:
            a, b = report["attempts"][-2:]
            require(
                a["messages"][1] == b["messages"][1]
                and a["messages"][0]["content"] == EDITOR
                and b["messages"][0]["content"] == BOUNDARY_EDITOR
                and a["parent"] == b["parent"] == report["parent"],
                "mismatched pair",
            )
        runs[name] = {
            "sha256": digest(report),
            "status": report["status"],
            "initial": report["versions"][report["original"]]["correct"],
            "parent": report["versions"][report["parent"]]["correct"],
            "attempts": [
                {
                    k: e[k]
                    for k in ("slot", "reason", "correct", "comparison", "cached", "diff")
                    if k in e
                }
                for e in report["attempts"]
            ],
            "arms": report["arms"],
            "usage": usage(rows),
        }
    summary = {
        "settings": digest(settings),
        "tasks": runs,
        "usage": usage(receipts),
        "receipt_hash": digest(receipts),
    }
    return summary


async def study(http, root, seal):
    require(preview()["settings"] == seal, "wrong protocol")
    root.mkdir(parents=True, mode=0o700, exist_ok=False)
    save(root / "protocol.json", protocol())
    meter = StudyMeter(root, "search")
    meter.limit_calls, meter.limit_micro_cny = MAX_CALLS, MAX_MICRO_CNY
    meter.per_arm = {"target": 60, "optimizer": 4}
    for name in HASHES:
        task, dev = material(name)
        client = Channel(http, meter, name, task, dev)
        run = PairedRepair(
            task,
            dev,
            proposer=client,
            target=client,
            enum_fields=("route",),
            max_calls=64,
            max_tokens=300_000,
        )
        report = await run.run()
        save(root / (name + ".json"), report)
        print(name, report["status"], report["calls"], flush=True)
    result = review(root)
    save(root / "summary.json", result)
    save(root / "seal.json", {"sha256": digest(result)})
    return result


def verify(root):
    result = review(root)
    require(
        load(root / "summary.json") == result
        and load(root / "seal.json") == {"sha256": digest(result)},
        "changed result",
    )
    return result


async def live(seal):
    require(preview()["settings"] == seal and not OUT.exists(), "wrong protocol or already started")
    from dotenv import dotenv_values

    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")), "missing key")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(65, connect=12),
    ) as http:
        return await study(http, OUT, seal)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--review", action="store_true")
    modes.add_argument("--live-128-requests-1-cny", metavar="PROTOCOL_SHA256")
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            if args.live_128_requests_1_cny:
                out = asyncio.run(live(args.live_128_requests_1_cny))
            else:
                out = verify(OUT) if args.review else preview()
        print(canonical(out))
    except Exception as exc:  # noqa: BLE001 - never print request headers or raw responses
        while exc.__cause__:
            exc = exc.__cause__
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None


if __name__ == "__main__":
    main()
