"""G05a-6: equivalent renderings, repeated D, one gated comparison on unused L. Offline by default."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import Counter
from contextlib import redirect_stdout
from itertools import product
from pathlib import Path

import httpx

from packages.benchmark import g05_claims
from packages.benchmark import g05_history_screen as policy
from packages.benchmark import g05_live as base
from packages.benchmark import g05_minimal as study
from packages.benchmark import g05_minimal_trial as previous
from packages.benchmark.g05_claims import StopSearch, messages, require
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers import (
    instruction_evolution,
    instruction_minimal,
)
from packages.optimizers import instruction_wording as wording
from packages.optimizers.instruction_evolution import Version, compare, grade

OUT = base.ROOT / "benchmark_runs/g05a-wording-01"
ARCHIVE = policy.CHECKPOINTS / "2026-12-22/g05a-minimal.json"
PARENT = "b6c4b4ed969ddb8fbe9e20c49b25eff9d96513b50ed9c3945c47364f15b923cd"
ARMS = ("M", *wording.STYLES)
REPEATS = 3
LIMIT, MICRO = 192, 500_000
# V is the wire's validation slot. Only the previously unsent L questions can fill it.
CAPS = {"D": 144, "V": 48}


def region(text):
    task = base.TASK
    block = text.removeprefix(task.prefix).removesuffix(task.suffix)
    require(task.render(block) == text and 0 < len(block) <= task.max_chars, "changed envelope")
    return block


def equivalent(texts):
    """Check the actual system messages, not just the renderer's input."""
    require(tuple(texts) == ARMS and len(set(texts.values())) == 4, "invalid versions")
    require(digest(texts["M"].encode()) == previous.HASHES["M"], "changed baseline")
    rules = study.parse_custody(region(texts["M"]))
    require(study.render_custody(rules) == region(texts["M"]), "unsupported baseline")
    fields = base.VOCAB.facts
    states = [dict(zip(fields, v, strict=True)) for v in product(*fields.values())]
    require(len(states) == 768, "domain changed")
    targets = [rules.decide(row) for row in states]
    counts = {"M": 0}
    for style in wording.STYLES:
        parsed = wording.parse(region(texts[style]), study.ACTIONS, style)
        counts[style] = sum(parsed.decide(row) != y for row, y in zip(states, targets, strict=True))
        require(parsed == rules and not counts[style], "changed conditions or priority")
    return {"states": len(states), "disagreements_vs_M": counts, "route_digest": digest(targets)}


def freeze():
    prior = load(ARCHIVE)
    require(
        digest(prior) == PARENT
        and prior["result"]["validation"] is None
        and prior["protocol"]["probe_hash"] == digest(previous.probes()),
        "not the frozen unsent probes",
    )
    baseline = prior["frozen"]["M"]
    rules = study.parse_custody(region(baseline))
    texts = {"M": baseline}
    for style in wording.STYLES:
        texts[style] = base.TASK.render(wording.render(rules, study.ACTIONS, style))
    require(
        base.MODEL == "deepseek-flash"
        and base.ENDPOINT == "https://api.deepseek.com/chat/completions"
        and base.TARGET == prior["protocol"]["target"],
        "provider or settings changed",
    )
    config = {
        "study": OUT.name,
        "parent": PARENT,
        "endpoint": base.ENDPOINT,
        "target": base.TARGET,
        "materials": {name: digest(base.checked(name)) for name in ("D.json", "D-keys.json")},
        "L": prior["protocol"]["probe_hash"],
        "audit": equivalent(texts),
        "instructions": {k: digest(v.encode()) for k, v in texts.items()},
        "editable_chars": {k: len(region(v)) for k, v in texts.items()},
        "requests": LIMIT,
        "caps": CAPS,
        "micro_cny": MICRO,
        "repeats": REPEATS,
        "gate": "36/36 and D11 more often correct than concurrent M. Shortest editable characters, then steps/table/json.",
        "validation": "One winner vs M on L01-L24, once. Paired whole answers, critical losses, complete pairs and register recall. No reselection.",
        "sources": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                *(
                    Path(m.__file__)
                    for m in (
                        base,
                        previous,
                        study,
                        policy,
                        g05_claims,
                        instruction_evolution,
                        instruction_minimal,
                        wording,
                    )
                ),
            )
        },
    }
    return config, texts


class Wire(base.Wire):
    """Add a tighter cap and require exact, ordered messages, including intentional repeats."""

    def __init__(self, root, http):
        super().__init__(root, http)
        self.pending = []
        self.phase = "D"

    async def batch(self, stage, arm, role, requests):
        n = len(requests)
        require(
            stage == self.phase
            and arm == "frozen"
            and role == "g05_answer"
            and self.pending[:n] == [digest(m) for m in requests],
            "outside frozen schedule",
        )
        require(
            len(self.rows) + n <= LIMIT and self.counts[stage] + n <= CAPS[stage], "request cap"
        )
        reserve = sum(
            2 * (len(canonical({**base.TARGET, "messages": m}).encode()) + 2048)
            + 8 * base.TARGET["max_tokens"]
            for m in requests
        )
        require(self.spent + reserve <= MICRO, "CNY cap")
        replies = await super().batch(stage, arm, role, requests)
        del self.pending[:n]
        return replies


def schedule(texts, rows, arms, repeats):
    jobs = []
    for rep in range(repeats):
        for i, row in enumerate(rows):
            offset = (i + rep) % len(arms)
            for arm in arms[offset:] + arms[:offset]:
                jobs.append((rep, arm, row["id"], messages(texts[arm], row["question"])))
    return jobs


async def evaluate(wire, texts, winner=None):
    dev = winner is None
    stage = "D" if dev else "V"
    rows = base.checked("D.json") if dev else previous.probes()
    arms = ARMS if dev else ("M", winner)
    repeats = REPEATS if dev else 1
    jobs = schedule(texts, rows, arms, repeats)
    wire.pending = [digest(m) for _, _, _, m in jobs]
    require(
        len(jobs) == CAPS[stage] and set(Counter(wire.pending).values()) == {repeats},
        "invalid schedule",
    )
    wire.record(f"schedule-{stage}.json", list(wire.pending))
    answers = await wire.answers(stage, "frozen", [m for _, _, _, m in jobs])
    require(not wire.pending, "missing replies")
    # L labels are constructed only after all validation requests have finished.
    keys = (
        base.checked("D-keys.json")
        if dev
        else {
            r["id"]: {"route": policy.route(r["facts"]), "count": r["facts"]["批数"]} for r in rows
        }
    )
    versions = {a: [Version(region(texts[a]), texts[a], {}) for _ in range(repeats)] for a in arms}
    for (rep, arm, ident, _), raw in zip(jobs, answers, strict=True):
        versions[arm][rep].rows[ident] = grade(raw, keys[ident])
    require(
        all(v.rows.keys() == keys.keys() for group in versions.values() for v in group),
        "incomplete grading",
    )
    if dev:
        scores = {a: [v.correct for v in group] for a, group in versions.items()}
        hits = {
            a: {i: sum(v.rows[i]["passed"] for v in group) for i in keys}
            for a, group in versions.items()
        }
        eligible = [
            a
            for a in wording.STYLES
            if scores[a] == [12] * REPEATS and hits[a]["D11"] > hits["M"]["D11"]
        ]
        return {
            "scores": scores,
            "correct_by_id": hits,
            "rows": {a: [v.rows for v in group] for a, group in versions.items()},
            "vs_M": {
                a: [
                    compare(m, v, base.TASK.critical)
                    for m, v in zip(versions["M"], versions[a], strict=True)
                ]
                for a in wording.STYLES
            },
            "eligible": eligible,
            "winner": min(eligible, key=lambda a: len(region(texts[a])), default=None),
        }
    final = {a: group[0] for a, group in versions.items()}
    positive = [i for i, key in keys.items() if key["route"] == "register"]
    return {
        "correct": {a: v.correct for a, v in final.items()},
        "rows": {a: v.rows for a, v in final.items()},
        "keys": keys,
        "register_ids": positive,
        "register_correct": {
            a: sum("route" not in v.rows[i]["wrong"] for i in positive) for a, v in final.items()
        },
        "complete_pairs": {
            a: sum(
                v.rows[x["id"]]["passed"] and v.rows[y["id"]]["passed"]
                for x, y in zip(rows[::2], rows[1::2], strict=True)
            )
            for a, v in final.items()
        },
        "paired": base.pair(final["M"], final[winner], rows),
    }


async def conduct(root, http=None, *, expected=None):
    config, texts = freeze()
    require(expected is None or expected == digest(config), "protocol changed")
    wire = Wire(root, http)
    wire.record("protocol.json", config)
    wire.record("frozen.json", texts)
    dev = await evaluate(wire, texts)
    wire.record("development.json", dev)
    validation = None
    if winner := dev["winner"]:
        wire.phase = "V"
        validation = await evaluate(wire, texts, winner)
    require(
        len(wire.rows)
        == len(list(root.glob("receipt-*.json")))
        == len(list(root.glob("attempt-*.json")))
        == (LIMIT if winner else CAPS["D"]),
        "incomplete receipts",
    )
    require((root / "schedule-V.json").exists() == bool(winner), "unexpected validation")
    result = {
        "protocol": digest(config),
        "development": digest(dev),
        "dev": dev["scores"],
        "D11": {a: h["D11"] for a, h in dev["correct_by_id"].items()},
        "eligible": dev["eligible"],
        "winner": winner,
        "validation": validation,
        "usage": base.usage(wire.rows),
        "ledger": digest(wire.rows),
    }
    wire.record("result.json", result)
    wire.record("seal.json", {"sha256": digest(result)})
    return result


async def execute(args):
    if args.review:
        result = await conduct(OUT)
    else:
        config, _ = freeze()
        if args.live is None:
            return {
                "protocol": digest(config),
                "external_requests": 0,
                "calls": LIMIT,
                "max_cny": MICRO / 1e6,
                "audit": config["audit"],
                "chars": config["editable_chars"],
            }
        require(
            args.live == digest(config) and not OUT.exists(), "wrong protocol or already started"
        )
        from dotenv import dotenv_values

        key = (
            dotenv_values(base.ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project key",
        )
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + key},
            trust_env=False,
            follow_redirects=False,
            timeout=90,
        ) as client:
            OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
            result = await conduct(OUT, client, expected=args.live)
        require(digest(result) == digest(await conduct(OUT)), "replay failed")
    return {
        **{k: result[k] for k in ("dev", "D11", "eligible", "winner", "usage")},
        "validation": result["validation"] and result["validation"]["correct"],
        "seal": digest(result),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", metavar="PROTOCOL_HASH")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("--confirm-192-requests-050-cny", action="store_true")
    args = parser.parse_args()
    if (args.live is not None) != args.confirm_192_requests_050_cny:
        parser.error("live mode requires matching caps")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            response = asyncio.run(execute(args))
        print(canonical(response))
    except Exception as exc:  # noqa: BLE001 - never print provider responses
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None
