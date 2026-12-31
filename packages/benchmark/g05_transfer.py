"""Frozen venue prompts. One interleaved repeatability and transfer run, no edits."""

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter
from contextlib import redirect_stdout
from itertools import combinations

import httpx

from packages.benchmark import g05_paired as development
from packages.benchmark.g05_claims import (
    ENDPOINT,
    TARGET,
    Channel,
    StopSearch,
    StudyMeter,
    messages,
    require,
    save,
)
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.minutes_pilot import EXAMPLES, ROOT
from packages.optimizers.instruction_evolution import grade

OUT = ROOT / "benchmark_runs/g05a-transfer-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-21/g05a-paired/results.json"
DATA = EXAMPLES / "g05_paired/venue_transfer.json"
ARCHIVE_HASH = "07bf907199d81171144b594dc2e1fec8eeefd1b679acd625a0f162d3f691019a"
DATA_HASH = "42cf4a11f60d5fdee4b887c94cafd618bc1a850667149c0cec076598eb5d4042"
ARMS = ("P0", "C1", "A2", "B2")
LIMIT = 144
MONEY = 1_000_000


def materials():
    archive, rows = load(ARCHIVE), load(DATA)
    require(digest(archive) == ARCHIVE_HASH and digest(rows) == DATA_HASH, "changed input")
    versions = archive["examples"]["venue"]["variants"]
    texts = {a: versions[a]["text"] for a in ARMS}
    task, dev = development.material("venue")
    require(
        all(digest(t.encode()) == versions[a]["hash"] for a, t in texts.items())
        and len(set(texts.values())) == 4
        and texts["P0"] == task.render(task.editable),
        "unfrozen prompt",
    )
    old = next(c for c in dev if c.ident == "D10")
    require(
        len(rows) == len({r[0] for r in rows}) == len({r[2] for r in rows}) == 24
        and not {r[2] for r in rows}.intersection(c.question for c in dev)
        and all(
            r[3] in task.allowed_literals
            and type(r[4]) is int
            and str(r[4]) in r[2]
            and not r[0].startswith("R")
            for r in rows
        ),
        "invalid transfer inputs",
    )
    fresh = sorted(rows, key=lambda r: digest(["g05a-transfer-01", r[0]]))
    cases = {}
    for i in range(12):
        # Spread exact replicas over the entire run, without adding a nonce to the request.
        cases[f"R{i + 1:02}"] = ("D10", old.question, old.expected)
        for ident, group, q, route, count in fresh[2 * i : 2 * i + 2]:
            cases[ident] = (group, q, {"route": route, "count": count})
    return texts, cases


def plan():
    texts, cases = materials()
    jobs = []
    for index, (ident, (_, q, _)) in enumerate(cases.items()):
        shift = index % len(ARMS)
        for arm in ARMS[shift:] + ARMS[:shift]:
            msg = messages(texts[arm], q)
            jobs.append((ident, arm, msg, digest({**TARGET, "messages": msg})))
    require(len(jobs) == LIMIT, "incomplete schedule")
    config = {
        "protocol": "g05a-transfer-v1",
        "archive": ARCHIVE_HASH,
        "questions": DATA_HASH,
        "prompts": {k: digest(v.encode()) for k, v in texts.items()},
        "target": TARGET,
        "endpoint": ENDPOINT,
        "max_requests": LIMIT,
        "max_micro_cny": MONEY,
        "repeat": "D10 x 12 per arm, separately graded",
        "new": "24 per arm, route AND count",
        "schedule": [[ident, arm, key] for ident, arm, _, key in jobs],
        "sources": {
            name: digest((ROOT / name).read_bytes())
            for name in (
                "packages/benchmark/g05_transfer.py",
                "packages/benchmark/g05_claims.py",
                "packages/benchmark/finqa_g02_search.py",
                "packages/optimizers/instruction_evolution.py",
            )
        },
    }
    return config, cases, jobs


def score(cases, answers):
    repeat = [i for i, c in cases.items() if c[0] == "D10"]
    fresh = sorted(set(cases) - set(repeat))
    groups = sorted({cases[i][0] for i in fresh})
    graded = {a: {i: grade(answers[a][i], c[2]) for i, c in cases.items()} for a in ARMS}
    report = {}
    for a, rows in graded.items():
        repeats = Counter(canonical(rows[i]["actual"]) for i in repeat)
        wrong = [i for i in fresh if not rows[i]["passed"]]
        report[a] = {
            "d10_correct": sum(rows[i]["passed"] for i in repeat),
            "d10_outputs": dict(repeats),
            "d10_modal_count": max(repeats.values()),
            "fresh_correct": len(fresh) - len(wrong),
            "wrong": wrong,
            "by_group": {
                g: [
                    sum(rows[i]["passed"] for i in fresh if cases[i][0] == g),
                    sum(cases[i][0] == g for i in fresh),
                ]
                for g in groups
            },
            "field_errors": dict(Counter(k for i in wrong for k in rows[i]["wrong"])),
            "format_errors": sum(rows[i]["format_error"] for i in fresh),
        }
    paired = {}
    for before, after in combinations(ARMS, 2):
        old, new = (set(report[a]["wrong"]) for a in (before, after))
        paired[f"{after}_vs_{before}"] = {
            "fixed": sorted(old - new),
            "regressed": sorted(new - old),
        }
    return {"arms": report, "paired_new_only": paired}


def audit(root):
    from packages.benchmark.finqa_g02_audit import read_receipts, usage

    config, cases, jobs = plan()
    require(load(root / "protocol.json") == config, "protocol changed")
    ledger = read_receipts(root, arms=ARMS, max_calls=LIMIT, money=MONEY)
    raw = [json.loads(s) for s in (root / "answers.jsonl").read_text().splitlines()]
    require(len(raw) == len(ledger) == LIMIT, "incomplete experiment")
    answers = {a: {} for a in ARMS}
    for (ident, arm, _, key), rec, row in zip(jobs, ledger, raw, strict=True):
        require(
            row["id"] == ident
            and row["arm"] == arm == rec["arm"]
            and rec["role"] == "target"
            and rec["request_sha256"] == key == row["request_sha256"]
            and ident not in answers[arm],
            "answer mismatch",
        )
        answers[arm][ident] = row["content"]
    return {
        "protocol_hash": digest(config),
        "receipt_hash": digest(ledger),
        "answers_hash": digest(raw),
        "usage": usage(ledger),
        "per_arm_usage": {a: usage([r for r in ledger if r["arm"] == a]) for a in ARMS},
        **score(cases, answers),
    }


def verify(root):
    result = audit(root)
    require(
        load(root / "summary.json") == result
        and load(root / "seal.json") == {"sha256": digest(result)},
        "result changed",
    )
    return result


async def study(http, root, expected):
    config, _, jobs = plan()
    require(expected == digest(config), "unconfirmed protocol")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    save(root / "protocol.json", config)
    meter = StudyMeter(root, "acceptance")
    meter.limit_calls, meter.limit_micro_cny = LIMIT, MONEY
    meter.per_arm = {"target": 36, "optimizer": 0}
    clients = {
        a: Channel(http, meter, a, schedule=[k for _, arm, _, k in jobs if arm == a]) for a in ARMS
    }
    with (root / "answers.jsonl").open("x", encoding="utf-8") as stream:
        for ident, arm, msg, key in jobs:
            reply = await clients[arm].chat(msg, tag="g05_answer", max_retries=1)
            stream.write(
                canonical(
                    {"id": ident, "arm": arm, "request_sha256": key, "content": reply.content}
                )
                + "\n"
            )
            stream.flush()
    result = audit(root)
    save(root / "summary.json", result)
    save(root / "seal.json", {"sha256": digest(result)})
    return result


async def live(expected):
    require(not OUT.exists() and expected == digest(plan()[0]), "wrong protocol or already started")
    from dotenv import dotenv_values

    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(key.startswith("sk-") and not key.startswith(("sk-your-", "sk-proj-")), "missing key")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(65, connect=12),
    ) as http:
        return await study(http, OUT, expected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--review", action="store_true")
    modes.add_argument("--live-144-requests-1-cny", metavar="PROTOCOL_SHA256")
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            if args.live_144_requests_1_cny:
                out = asyncio.run(live(args.live_144_requests_1_cny))
            elif args.review:
                out = verify(OUT)
            else:
                config, _, jobs = plan()
                out = {
                    "settings": digest(config),
                    "requests": len(jobs),
                    "cny_limit": MONEY / 1e6,
                    "distinct_requests": len({j[3] for j in jobs}),
                    "arms": ARMS,
                }
        print(canonical(out))
    except Exception as exc:  # noqa: BLE001 - never expose request headers
        while exc.__cause__:
            exc = exc.__cause__
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None


if __name__ == "__main__":
    main()
