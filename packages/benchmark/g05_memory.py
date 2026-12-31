"""Paired G05a continuation. Default is local. One live run, no retries or old V/T inputs."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from packages.benchmark import g05_live as base
from packages.benchmark import g05_rules as local
from packages.benchmark.g05_claims import StopSearch, messages, require
from packages.benchmark.g05_live_audit import ARCHIVE, SEAL
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_evolution import Version, grade
from packages.optimizers.instruction_memory import MEMORY_EDITOR, MemoryEvolution
from packages.optimizers.instruction_repair import BOUNDARY_EDITOR

OUT = base.ROOT / "benchmark_runs/g05a-memory-01"
DATA = base.DATA.parent / "g05_memory"
PROBE_HASH = "4a1fc69d7c24005e06e5158d4409c5412ce524b3a7f5c36d5d81bec2877da3db"
KEY_HASH = "7227b5a42c9213082b91cee1a9b347243db3fea89a50a76a253600532f229684"
CAPS = {"D": 78, "V": 60}
LIMIT, MICRO = 138, 1_000_000
SLOTS = ("R2", "E2", "M2", "R3", "E3", "M3")
LABELS = ("P0", "E1", "R3", "E3", "M3")


def probes():
    rows = load(DATA / "probes.json")
    require(digest(rows) == PROBE_HASH and len(rows) == 12, "changed probes")
    require(
        len({r["id"] for r in rows}) == len({r["question"] for r in rows}) == 12, "duplicate probes"
    )
    return rows


def seed():
    """Recover only the original D inputs, first patch and two D answer sheets by request hash."""
    archive = load(ARCHIVE)
    result = archive["result"]
    require(
        digest(result) == SEAL and digest(archive["receipts"]) == result["ledger_hash"],
        "changed previous study",
    )
    require(digest(archive["frozen"]) == result["freeze_hash"], "changed snapshots")
    first = archive["initial_feedback"]
    require(
        digest({"role": "user", "content": canonical(first)}) == result["initial_feedback_hash"],
        "changed first feedback",
    )
    cases = base.dev_cases()
    require(
        [(r["id"], r["question"], r["expected"]) for r in first["cases"]]
        == [(c.ident, c.question, c.expected) for c in cases],
        "changed D",
    )
    dev = {r["body"]: r for r in archive["receipts"] if r["stage"] == "D"}
    initial = messages(BOUNDARY_EDITOR, canonical(first))
    edit = dev[digest({**base.EDIT_SETTINGS, "messages": initial})]
    require(edit["arm"] == "B" and edit["role"] == "g05_edit", "missing original edit")
    cache = {}
    for label in ("P0", "B.E1"):
        text = archive["frozen"]["texts"][label]
        region = text.removeprefix(base.TASK.prefix).removesuffix(base.TASK.suffix)
        require(
            base.TASK.render(region) == text and digest(text.encode()) == result["versions"][label],
            "wrong archived text",
        )
        rows = {}
        for c in cases:
            key = digest({**base.TARGET, "messages": messages(text, c.question)})
            rows[c.ident] = grade(dev[key]["content"], c.expected)
        cache[region] = Version(region, text, rows)
    original, child = cache.values()
    require(
        original.region == base.TASK.editable
        and base.compare(original, child, base.TASK.critical)
        == result["methods"]["B"]["attempts"][0]["comparison"],
        "wrong seed grades",
    )
    return first, edit, cache


def protocol():
    first, edit, cache = seed()
    require(
        base.ENDPOINT == "https://api.deepseek.com/chat/completions"
        and base.MODEL == "deepseek-flash",
        "wrong endpoint or model",
    )
    require(
        not {r["question"] for r in probes()} & {r["question"] for r in first["cases"]},
        "overlapping questions",
    )
    return {
        "name": "g05a-memory-v1",
        "source_seal": SEAL,
        "first_edit": edit["body"],
        "seed_versions": [v.key for v in cache.values()],
        "probes": PROBE_HASH,
        "keys": KEY_HASH,
        "model": base.MODEL,
        "endpoint": base.ENDPOINT,
        "target": base.TARGET,
        "editor": base.EDIT_SETTINGS,
        "caps": CAPS,
        "calls": LIMIT,
        "micro_cny": MICRO,
        "slots": list(SLOTS),
        "labels": list(LABELS),
        "design": "Fixed archived C1. Stop a branch on perfect D. Rotate the deduplicated frozen texts on 12 fresh probes once. Never select with probe results.",
        "sources": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                Path(base.__file__),
                *(
                    base.ROOT / "packages" / "optimizers" / ("instruction_" + name + ".py")
                    for name in ("evolution", "memory", "repair", "rules")
                ),
            )
        },
    }


class BudgetWire(base.Wire):
    """Apply this study's smaller caps in addition to the existing batch/receipt checks."""

    async def batch(self, stage, arm, role, requests):
        edit = role == "g05_edit"
        require(role in ("g05_edit", "g05_answer") and stage in CAPS, "invalid role/stage")
        require(
            (stage == "D" and arm in SLOTS) or (stage == "V" and arm == "frozen" and not edit),
            "invalid arm",
        )
        require(
            len(self.rows) + len(requests) <= LIMIT
            and self.counts[stage] + len(requests) <= CAPS[stage]
            and self.counts["edit"] + int(edit) <= 6,
            "memory request cap",
        )
        settings = base.EDIT_SETTINGS if edit else base.TARGET
        reserve = sum(
            2 * (len(canonical({**settings, "messages": msg}).encode()) + 2048)
            + 8 * settings["max_tokens"]
            for msg in requests
        )
        require(self.spent + reserve <= MICRO, "memory CNY cap")
        return await super().batch(stage, arm, role, requests)


class Continuation(MemoryEvolution):
    """Reuse a verified first step. The following three branches see only their own history."""

    def __init__(self, wire):
        super().__init__(
            base.TASK,
            base.dev_cases(),
            vocabulary=base.VOCAB,
            extract=base.extract,
            proposer=self,
            target=self,
            max_calls=7,
            max_tokens=250000,
        )
        self.wire = wire
        self.initial, self.recorded, self.cache = seed()
        self.first_key = list(self.cache.values())[1].key

    def _edit_request(self, slot, parent, rejected):
        if slot == "C1" or slot.startswith("R"):
            require(parent.region == self.task.editable, "incorrect original")
            packet = json.loads(canonical(self.initial))
            packet["focus"]["strategy"] = ("最常见错误", "相邻例外", "剩余错误")[int(slot[-1]) - 1]
            return BOUNDARY_EDITOR, packet
        return super()._edit_request(slot, parent, rejected)

    async def chat(self, messages, *, tag, max_retries):
        slot = self.history[-1]["slot"]
        expected = MEMORY_EDITOR if slot.startswith("M") else BOUNDARY_EDITOR
        require(
            tag == "g05_edit" and max_retries == 1 and messages[0]["content"] == expected,
            "editor scope",
        )
        packet = json.loads(messages[1]["content"])
        require(
            [(c["id"], c["question"], c["expected"]) for c in packet["cases"]]
            == [(c.ident, c.question, c.expected) for c in self.cases],
            "editor material",
        )
        require(("memory" in packet) == slot.startswith("M"), "branch leak")
        if slot == "C1":
            rec = self.recorded
            require(
                digest({**base.EDIT_SETTINGS, "messages": messages}) == rec["body"],
                "unmatched archived request",
            )
        else:
            (rec,) = await self.wire.batch("D", slot, tag, [messages])
        return LLMResponse(rec["content"], LLMUsage(rec["input"], rec["output"], base.MODEL))

    async def _evaluate(self, region):
        if region not in self.cache:
            slot = self.history[-1]["slot"]
            require(slot in SLOTS, "uncached baseline")
            text = self.task.render(region)
            responses = await self.wire.answers(
                "D", slot, [messages(text, c.question) for c in self.cases]
            )
            rows = {
                c.ident: grade(raw, c.expected)
                for c, raw in zip(self.cases, responses, strict=True)
            }
            self.cache[region] = Version(region, text, rows)
        return self.cache[region]

    async def run(self):
        report = await super().run()
        require(report["versions"]["E1"]["hash"] == self.first_key, "first step did not replay")
        report["attempts"][0]["archived"] = True
        report["editor_calls_including_archive"] = report.pop("calls")
        report["editor_tokens_including_archive"] = report.pop("tokens")
        return report


async def assess(wire, frozen):
    rows = probes()
    texts = list(dict.fromkeys(v["text"] for v in frozen.values()))
    jobs = []
    for i, row in enumerate(rows):
        start = i % len(texts)
        for text in texts[start:] + texts[:start]:
            jobs.append((row["id"], text, messages(text, row["question"])))
    wire.record("schedule.json", [digest({**base.TARGET, "messages": m}) for _, _, m in jobs])
    answers = await wire.answers("V", "frozen", [m for _, _, m in jobs])
    keys = load(DATA / "probes-keys.json")
    require(digest(keys) == KEY_HASH and set(keys) == {r["id"] for r in rows}, "wrong grading keys")
    sheets = {t: {} for t in texts}
    for (ident, text, _), raw in zip(jobs, answers, strict=True):
        sheets[text][ident] = grade(raw, keys[ident])
    versions = {k: Version("", v["text"], sheets[v["text"]]) for k, v in frozen.items()}
    require(all(v.key == frozen[k]["hash"] for k, v in versions.items()), "changed frozen text")
    return {
        "correct": {k: v.correct for k, v in versions.items()},
        "unique": len(texts),
        "sheets": {v.key: v.rows for v in versions.values()},
        "pairs": {
            f"{new}-{old}": base.pair(versions[old], versions[new], rows)
            for new, old in (
                ("M3", "E3"),
                ("M3", "R3"),
                ("M3", "E1"),
                ("M3", "P0"),
                ("E1", "P0"),
                ("R3", "P0"),
                ("E3", "P0"),
            )
        },
    }


async def conduct(root, http=None):
    wire = BudgetWire(root, http)
    config = protocol()
    wire.record("protocol.json", config)
    dev = await Continuation(wire).run()
    wire.record("development.json", dev)
    frozen = dev["versions"]
    require(tuple(frozen) == LABELS, "incomplete cohort")
    wire.record("frozen.json", frozen)
    require(digest(load(root / "frozen.json")) == digest(frozen), "freeze failed")
    new = await assess(wire, frozen)
    require(
        len(list(root.glob("attempt-*.json")))
        == len(list(root.glob("receipt-*.json")))
        == len(wire.rows),
        "incomplete receipts",
    )
    result = {
        "protocol": digest(config),
        "frozen": digest(frozen),
        "ledger": digest(wire.rows),
        "dev": {k: v["correct"] for k, v in frozen.items()},
        "new": new,
        "attempts": [
            {k: v for k, v in e.items() if k not in ("messages", "response", "receipt_start")}
            for e in dev["attempts"]
        ],
        "usage": base.usage(wire.rows),
        "per_stage": {s: base.usage([r for r in wire.rows if r["stage"] == s]) for s in CAPS},
    }
    wire.record("result.json", result)
    wire.record("seal.json", {"sha256": digest(result)})
    return result


async def offline():
    out = []
    for fixture in local.read_suite().tasks:
        task, space, cases, probeset = local.material(fixture)
        engine = MemoryEvolution(
            task,
            cases,
            vocabulary=space,
            extract=local.extract,
            proposer=local.LocalEditor(),
            target=local.LocalTarget(task),
            max_calls=8 * len(cases) + 7,
            max_tokens=500000,
        )
        run = await engine.run()
        scored = await local.regress(task, run["versions"], probeset, focus="M3")
        out.append(
            {
                "task": fixture.name,
                "carrier": fixture.carrier,
                "dev": {k: v["correct"] for k, v in run["versions"].items()},
                "public_regression": scored["correct"],
                "memory_used": any(
                    g.get("historical_ids")
                    for e in run["attempts"]
                    if e["slot"].startswith("M")
                    for g in json.loads(e["messages"][1]["content"])["groups"]
                ),
            }
        )
    return out


def summary(result):
    return {
        "dev": result["dev"],
        "new": result["new"]["correct"],
        "attempts": [[e["slot"], e["reason"]] for e in result["attempts"]],
        "usage": result["usage"],
        "seal": digest(result),
    }


async def execute(args):
    if args.review:
        return summary(await conduct(OUT))
    keyhash = digest(protocol())
    if not args.live:
        return {
            "protocol": keyhash,
            "calls": LIMIT,
            "max_cny": 1,
            "external_requests": 0,
            "offline": await offline(),
        }
    require(args.live == keyhash and not OUT.exists(), "wrong protocol or run exists")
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
        follow_redirects=False,
        trust_env=False,
        timeout=90,
    ) as client:
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        result = await conduct(OUT, client)
    require(digest(result) == digest(await conduct(OUT)), "review failed")
    return summary(result)


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--live", metavar="PROTOCOL_HASH")
    parser.add_argument("--confirm-138-requests-1-cny", action="store_true")
    args = parser.parse_args(argv)
    if (args.live is not None) != args.confirm_138_requests_1_cny:
        parser.error("live mode requires matching caps")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(execute(args))
        print(canonical(result))
    except Exception as exc:  # noqa: BLE001 - never print a provider payload or credentials
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None


if __name__ == "__main__":
    main()
