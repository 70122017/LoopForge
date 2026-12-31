"""One paired check against the actual original of each artifact. Offline unless explicitly armed."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path

import httpx

from packages.benchmark import g05_live as base
from packages.benchmark import g05_paired as prior
from packages.benchmark import g05_transfer as archived
from packages.benchmark.g05_claims import StopSearch, messages, require, save
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers import fallback_patch, instruction_evolution
from packages.optimizers.instruction_evolution import Version, compare, grade

OUT = base.ROOT / "benchmark_runs/g05a-improvement-01"
CHECKPOINT = archived.ARCHIVE.parents[2] / "2026-12-22/g05a-improvement.json"
DATA = archived.DATA.with_name("improvement_check.json")
DATA_HASH = "0c6450224e5d587bbe06bd9d6c760e5e01ebf295aeefe5f29b82d03ca52a04f9"
PATCH = fallback_patch.Fallback("route", "desk", "其他请求交服务台。")
LIMIT, MICRO = 121, 500_000
CAPS = {("D", "venue"): 25, ("V", "venue"): 48, ("V", "collection"): 48}


def collection():
    source = load(archived.ARCHIVE)
    require(digest(source) == archived.ARCHIVE_HASH, "changed archive")
    original = source["examples"]["collection"]
    task, cases = prior.material("collection")
    variants = original["variants"]
    require(
        variants["P0"]["text"] == task.render(task.editable)
        and all(v["hash"] == digest(v["text"].encode()) for v in variants.values()),
        "changed skill",
    )
    versions = {}
    for name in ("P0", "C1"):
        rows = {}
        for c, row in zip(cases, original["answers"], strict=True):
            require(
                c.ident == row["id"] and c.expected == row["expected"], "invalid archived input"
            )
            rows[c.ident] = grade(canonical(row[name]), c.expected)
        versions[name] = Version("", variants[name]["text"], rows)
    delta = compare(versions["P0"], versions["C1"], task.critical)
    require(delta["reason"] == "accepted", "archived development gate failed")
    return {
        "original": versions["P0"].text,
        "retained": versions["C1"].text,
        "delta": delta,
        "original_rows": versions["P0"].rows,
        "candidate_rows": versions["C1"].rows,
        "reason": "accepted",
        "origin": "archived_C1",
    }


def new_cases():
    data = load(DATA)
    require(digest(data) == DATA_HASH and set(data) == set(prior.HASHES), "changed questions")
    old = load(archived.DATA)
    require(digest(old) == archived.DATA_HASH, "old question index changed")
    seen = {r[2] for r in old}
    seen.update(c.question for name in data for c in prior.material(name)[1])
    for name, rows in data.items():
        task, _ = prior.material(name)
        require(
            len({r[0] for r in rows}) == len(rows) == 24
            and sorted(Counter(r[1] for r in rows).values()) == [4] * 6,
            "unbalanced cases",
        )
        for _, _, q, label, count in rows:
            require(
                q not in seen
                and str(count) in q
                and type(count) is int
                and label in task.allowed_literals,
                "invalid test case",
            )
            seen.add(q)
    return data


def protocol():
    require(
        base.MODEL == "deepseek-flash"
        and base.ENDPOINT == "https://api.deepseek.com/chat/completions",
        "model or endpoint changed",
    )
    return {
        "study": OUT.name,
        "target": base.TARGET,
        "edit": base.EDIT_SETTINGS,
        "endpoint": base.ENDPOINT,
        "archive": archived.ARCHIVE_HASH,
        "development": prior.HASHES,
        "new_cases": digest(new_cases()),
        "patch": asdict(PATCH),
        "skill": digest(collection()["retained"].encode()),
        "limit": LIMIT,
        "micro_cny": MICRO,
        "max_edits": 1,
        "criterion": "Each artifact separately: at least one exact fix and no new failures or critical losses. Otherwise keep original. No retries or selection on test.",
        "sources": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                *[
                    Path(m.__file__)
                    for m in (base, prior, archived, instruction_evolution, fallback_patch)
                ],
            )
        },
    }


class Wire(base.Wire):
    def __init__(self, root, http):
        super().__init__(root, http)
        self.allowed = Counter()
        self.frozen = {}
        self.active_counts = Counter()

    async def batch(self, stage, arm, role, requests):
        n = len(requests)
        edit = role == "g05_edit"
        require(
            (stage, arm) in CAPS
            and role in ("g05_answer", "g05_edit")
            and (not edit or (stage == "D" and self.counts["edit"] == 0 and n == 1))
            and self.active_counts[stage, arm] + n <= CAPS[stage, arm]
            and len(self.rows) + n <= LIMIT,
            "outside budget or phase",
        )
        for m in requests:
            k = (stage, arm, role, digest(m))
            require(self.allowed[k] == 1, "outside approved schedule")
            self.allowed[k] -= 1
        settings = base.EDIT_SETTINGS if edit else base.TARGET
        reserve = sum(
            2 * (len(canonical({**settings, "messages": m}).encode()) + 2048)
            + 8 * settings["max_tokens"]
            for m in requests
        )
        require(self.spent + reserve <= MICRO, "CNY cap")
        result = await super().batch(stage, arm, role, requests)
        self.active_counts[stage, arm] += n
        return result

    def allow(self, stage, arm, role, jobs):
        require(not +self.allowed, "unfinished schedule")
        for msg in jobs:
            k = (stage, arm, role, digest(msg))
            require(k not in self.allowed, "duplicate call")
            self.allowed[k] = 1


async def develop(wire):
    task, dev = prior.material("venue")
    questions = [c.question for c in dev]

    async def answer(text, qs):
        require(
            qs == questions and text.startswith(task.prefix) and text.endswith(task.suffix),
            "unexpected D",
        )
        jobs = [messages(text, q) for q in questions]
        wire.allow("D", "venue", "g05_answer", jobs)
        return await wire.answers("D", "venue", jobs)

    async def edit(system, content):
        require(system == fallback_patch.EDITOR and wire.counts["D"] == 12, "unexpected edit")
        jobs = [messages(system, content)]
        wire.allow("D", "venue", "g05_edit", jobs)
        (receipt,) = await wire.batch("D", "venue", "g05_edit", jobs)
        return receipt["content"]

    return await PATCH.optimize(task, dev, answer, edit)


async def check(wire, name, rows):
    pair = wire.frozen[name]
    jobs = []
    for i, (ident, _, q, _, _) in enumerate(rows):
        for tag in ("old", "new") if i % 2 == 0 else ("new", "old"):
            jobs.append((tag, ident, messages(pair[tag], q)))
    msgs = [m for _, _, m in jobs]
    wire.allow("V", name, "g05_answer", msgs)
    raw = await wire.answers("V", name, msgs)
    keys = {i: {"route": action, "count": count} for i, _, _, action, count in rows}
    versions = {tag: Version("", text, {}) for tag, text in pair.items()}
    for (tag, i, _), response in zip(jobs, raw, strict=True):
        versions[tag].rows[i] = grade(response, keys[i])
    sources = [{"id": i, "source": group} for i, group, *_ in rows]
    stats = base.pair(versions["old"], versions["new"], sources)
    return {
        "correct": {k: v.correct for k, v in versions.items()},
        "rows": {k: v.rows for k, v in versions.items()},
        "paired": stats,
        "decision": "new" if stats["delta"]["reason"] == "accepted" else "old",
    }


async def conduct(root, http=None, *, expected=None):
    config = protocol()
    require(expected is None or digest(config) == expected, "protocol changed")
    wire = Wire(root, http)
    wire.record("protocol.json", config)
    dev = {"collection": collection(), "venue": await develop(wire)}
    wire.record("development.json", dev)
    wire.frozen = {
        name: {"old": d["original"], "new": d["retained"]}
        for name, d in dev.items()
        if d["reason"] == "accepted" and d["original"] != d["retained"]
    }
    wire.record("frozen.json", wire.frozen)
    checks = new_cases()
    validation = {n: await check(wire, n, checks[n]) for n in wire.frozen}
    require(
        not +wire.allowed
        and len(wire.rows)
        == len(list(root.glob("attempt-*.json")))
        == len(list(root.glob("receipt-*.json")))
        and wire.counts["V"] == 48 * len(wire.frozen),
        "incomplete receipts",
    )
    result = {
        "protocol": digest(config),
        "development": digest(dev),
        "validation": validation,
        "ledger": digest(wire.rows),
        "usage": base.usage(wire.rows),
    }
    wire.record("result.json", result)
    wire.record("seal.json", {"sha256": digest(result)})
    return {
        "protocol": config,
        "development": dev,
        "frozen": wire.frozen,
        "receipts": wire.rows,
        "result": result,
        "seal": {"sha256": digest(result)},
    }


async def replay(record):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for part in ("protocol", "development", "frozen", "result", "seal"):
            save(root / f"{part}.json", record[part])
        for n, row in enumerate(record["receipts"], 1):
            save(
                root / f"attempt-{n:03}.json",
                {
                    k: row[k]
                    for k in ("n", "stage", "arm", "role", "body", "input_bound", "reserve")
                },
            )
            save(root / f"receipt-{n:03}.json", row)
        rebuilt = await conduct(root)
        require(digest(rebuilt) == digest(record), "replay mismatch")
        return rebuilt


def summary(record):
    return {
        "development": {n: dev["reason"] for n, dev in record["development"].items()},
        "validation": {
            n: {
                "scores": v["correct"],
                "decision": v["decision"],
                "fixed": v["paired"]["delta"]["fixed"],
                "regressed": v["paired"]["delta"]["regressed"],
            }
            for n, v in record["result"]["validation"].items()
        },
        "usage": record["result"]["usage"],
        "seal": record["seal"],
    }


async def execute(args):
    if args.review:
        return summary(await replay(load(CHECKPOINT)))
    protocol_hash = digest(protocol())
    if args.live is None:
        return {
            "protocol": protocol_hash,
            "calls": LIMIT,
            "cny_cap": MICRO / 1e6,
            "external_requests": 0,
        }
    require(
        args.live == protocol_hash and not OUT.exists() and not CHECKPOINT.exists(),
        "incorrect protocol or already run",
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
        record = await conduct(OUT, client, expected=protocol_hash)
    require(digest(await conduct(OUT)) == digest(record), "local replay mismatch")
    await replay(record)
    require(
        not any(x in canonical(record) for x in (key, "/Users/", "/private/", "Bearer ")),
        "unsafe export",
    )
    save(CHECKPOINT, record)
    return summary(record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", metavar="PROTOCOL_HASH")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("--confirm-121-requests-050-cny", action="store_true")
    args = parser.parse_args()
    if (args.live is not None) != args.confirm_121_requests_050_cny:
        parser.error("live mode requires matching caps")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            output = asyncio.run(execute(args))
        print(canonical(output))
    except Exception as exc:  # noqa: BLE001 - provider messages may contain sensitive data
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None
