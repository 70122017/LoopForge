"""Recheck an archived fork, then isolate history from evidence access. Offline unless unlocked."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from packages.benchmark import g05_history_screen as history
from packages.benchmark import g05_live as base
from packages.benchmark import g05_memory as previous
from packages.benchmark.g05_claims import StopSearch, messages, require
from packages.benchmark.g05_memory_ablation import ARMS
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_ablation import SHARED_EDITOR, AblationEvolution
from packages.optimizers.instruction_evolution import Version, compare, grade

OUT = base.ROOT / "benchmark_runs/g05a-history-01"
LIMIT, MICRO = 222, 1_000_000
CAPS = {"check": 24, "edit_and_score": 78, "validation": 120}
# Twelve matched pairs. Each alters only one fact, including two tests of irrelevant facts.
# 1 means verified, reviewed, matched, booked, withdrawn, flagged respectively.
FIELDS = ("正本", "复核", "勾稽", "款项", "状态", "重复预警")
VALUES = (
    ("未核验", "核验通过"),
    ("未完成", "双人完成"),
    ("不符", "相符"),
    ("未入账", "已入账"),
    ("有效", "已撤回"),
    ("无", "待排查"),
)
CONTRASTS = (
    (
        "收款户变更",
        "101000",
        "111000",
        "本单{批数}批{事项}，经{入口}报送。正本{正本}，复核{复核}。勾稽{勾稽}，款项{款项}。工单{状态}，重复预警{重复预警}。",
    ),
    (
        "收款户变更",
        "110100",
        "100100",
        "{入口}交班单｜{事项}｜{状态}｜共{批数}批。款项{款项}、勾稽{勾稽}；重复预警{重复预警}。复核{复核}，正本{正本}。",
    ),
    (
        "收款户变更",
        "001000",
        "011000",
        "核对摘要：正本{正本}；复核{复核}；勾稽{勾稽}；款项{款项}。{事项}来自{入口}，本次{批数}批，当前{状态}，重复预警{重复预警}。",
    ),
    (
        "收款户变更",
        "100000",
        "000000",
        "事项为{事项}。此单{状态}，重复预警{重复预警}。{入口}送来{批数}批，款项{款项}。记录显示复核{复核}、正本{正本}、勾稽{勾稽}。",
    ),
    (
        "派息查账",
        "100100",
        "100000",
        "从{入口}收件{批数}批，{事项}工单{状态}。勾稽{勾稽}，款项{款项}；档案栏正本{正本}，复核{复核}，重复预警{重复预警}。",
    ),
    (
        "派息查账",
        "010000",
        "011000",
        "复核{复核}，正本{正本}，工单{状态}。关于{事项}，经办人注明款项{款项}，勾稽{勾稽}，重复预警{重复预警}。入口{入口}，共{批数}批。",
    ),
    (
        "派息查账",
        "111000",
        "111100",
        "{事项} / {入口} / 批数{批数} / 重复预警{重复预警} / 工单{状态} / 正本{正本} / 复核{复核} / 勾稽{勾稽} / 款项{款项}。",
    ),
    (
        "收款户变更",
        "110001",
        "110011",
        "收到{事项}共{批数}批。来件渠道为{入口}。正本{正本}且复核{复核}，款项{款项}，勾稽{勾稽}。重复预警{重复预警}，最新状态为{状态}。",
    ),
    (
        "派息查账",
        "010011",
        "010001",
        "处理记录：{事项}，重复预警{重复预警}，当前{状态}。来自{入口}的{批数}批工单，勾稽{勾稽}、复核{复核}、款项{款项}、正本{正本}。",
    ),
    (
        "收款户变更",
        "011100",
        "011101",
        "请分派本次{批数}批{事项}。款项{款项}，正本{正本}，复核{复核}，勾稽{勾稽}。{入口}登记为{状态}，重复预警{重复预警}。",
    ),
    (
        "派息查账",
        "000101",
        "000100",
        "批次合计{批数}批；{入口}报送的{事项}仍为{状态}。正本{正本}，款项{款项}，重复预警{重复预警}，复核{复核}，勾稽{勾稽}。",
    ),
    (
        "凭证调阅",
        "111000",
        "111010",
        "{入口}有一笔{事项}，批数为{批数}。台账勾稽{勾稽}，正本{正本}，复核{复核}，款项{款项}。查得重复预警{重复预警}，工单{状态}。",
    ),
)


def probes():
    used = {history.signature(json.loads(c.question)) for c in base.dev_cases()}
    rows = []
    for n, (kind, a, b, template) in enumerate(CONTRASTS):
        require(sum(i != j for i, j in zip(a, b, strict=True)) == 1, "unpaired facts")
        for bits in (a, b):
            facts = {k: v[int(x)] for k, v, x in zip(FIELDS, VALUES, bits, strict=True)}
            facts.update(事项=kind, 入口=base.VOCAB.facts["入口"][n % 4], 批数=n + 13)
            require(history.signature(facts) not in used, "duplicate or development state")
            used.add(history.signature(facts))
            rows.append(
                {
                    "id": f"Q{len(rows) + 1:02}",
                    "source": f"pair-{n + 1:02}",
                    "question": template.format(**facts),
                    "facts": facts,
                }
            )
    require(len({r["question"] for r in rows}) == 24, "duplicate question")
    return rows


async def protocol():
    require(
        base.MODEL == "deepseek-flash"
        and base.ENDPOINT == "https://api.deepseek.com/chat/completions",
        "unexpected provider",
    )
    return {
        "name": "g05a-history-01",
        "screen": await history.screen(),
        "archive": previous.SEAL,
        "model": base.MODEL,
        "endpoint": base.ENDPOINT,
        "target": base.TARGET,
        "editor": base.EDIT_SETTINGS,
        "editor_hash": digest(SHARED_EDITOR),
        "arms": ARMS,
        "calls": LIMIT,
        "caps": CAPS,
        "micro_cny": MICRO,
        "gate": "Reproduce P0 and the D09 fix, D11 miss, preserve original controls and improve without losses. Otherwise stop at 24.",
        "outcome": "Primary E-D, secondary D-B, E-B, C-B and each vs A. Count the 12 complete pairs as well as the 24 exact answers. No validation selection.",
        "questions": digest(probes()),
        "sources": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                Path(history.__file__),
                Path(base.__file__),
                Path(previous.__file__),
                *(
                    base.ROOT / "packages/optimizers" / f"instruction_{k}.py"
                    for k in ("evolution", "repair", "memory", "ablation")
                ),
            )
        },
    }


class Wire(base.Wire):
    def __init__(self, root, http):
        super().__init__(root, http)
        self.phase = "check"
        self.allowed = set()

    async def batch(self, stage, arm, role, requests):
        edit = role == "g05_edit"
        require(role in ("g05_edit", "g05_answer"), "role")
        if self.phase == "check":
            require((stage, arm, edit) == ("D", "repeat", False), "recheck only")
        elif self.phase == "edit_and_score":
            require(stage == "D" and arm in previous.SLOTS, "development only")
        else:
            require(
                self.phase == "validation" and (stage, arm, edit) == ("V", "frozen", False),
                "frozen only",
            )
        if not edit:
            require(all(digest(m) in self.allowed for m in requests), "unplanned answer request")
        require(
            self.counts[self.phase] + len(requests) <= CAPS[self.phase]
            and len(self.rows) + len(requests) <= LIMIT
            and self.counts["edit"] + int(edit) <= 6,
            "request cap",
        )
        settings = base.EDIT_SETTINGS if edit else base.TARGET
        reserve = sum(
            2 * (len(canonical({**settings, "messages": m}).encode()) + 2048)
            + 8 * settings["max_tokens"]
            for m in requests
        )
        require(self.spent + reserve <= MICRO, "CNY cap")
        result = await super().batch(stage, arm, role, requests)
        self.counts[self.phase] += len(requests)
        return result


async def recheck(wire, engine):
    versions = list(engine.cache.values())
    jobs = []
    for n, c in enumerate(engine.cases):
        for v in versions if n % 2 == 0 else versions[::-1]:
            jobs.append((c, v, messages(v.text, c.question)))
    wire.allowed = {digest(m) for _, _, m in jobs}
    replies = await wire.answers("D", "repeat", [m for _, _, m in jobs])
    sheets = {v.region: {} for v in versions}
    for (c, v, _), answer in zip(jobs, replies, strict=True):
        sheets[v.region][c.ident] = grade(answer, c.expected)
    new = [Version(v.region, v.text, sheets[v.region]) for v in versions]
    before, after = new
    delta = compare(before, after, base.TASK.critical)
    changed = {
        k: [i for i, row in v.rows.items() if row != w.rows[i]]
        for k, v, w in zip(("P0", "E1"), versions, new, strict=True)
    }
    # A historical edit must still have exactly the development input it was written for.
    checks = {
        "original_reproduced": not changed["P0"],
        "pair_reproduced": not set(changed["E1"]) & {"D09", "D11"},
        "no_harm_and_gain": delta["reason"] == "accepted",
    }
    engine.cache = {v.region: v for v in new}
    wire.allowed.clear()
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "changed": changed,
        "delta": delta,
        "original": before.correct,
        "first": after.correct,
        "sheets": {v.key: v.rows for v in new},
    }


class Trial(previous.Continuation):
    """Reuse the verified C1 edit, never its scores. Run the new shared-editor policy from step 2."""

    def _edit_request(self, slot, parent, rejected):
        if slot == "C1":
            return super()._edit_request(slot, parent, rejected)
        editor, packet = AblationEvolution._edit_request(self, slot, parent, rejected)
        if slot == "E2":
            rich_editor, rich = AblationEvolution._edit_request(self, "M2", parent, rejected)
            trail = rich.pop("history")
            require(
                editor == rich_editor
                and packet == rich
                and len(trail) == 1
                and any(
                    g["current_ids"] == ["D11"] and g["historical_ids"] == ["D09"]
                    for g in packet["groups"]
                ),
                "unexpected fork",
            )
            self.common_hash = digest(packet)
        return editor, packet

    async def chat(self, messages, *, tag, max_retries):
        slot = self.history[-1]["slot"]
        if slot == "C1":
            return await super().chat(messages, tag=tag, max_retries=max_retries)
        packet = json.loads(messages[1]["content"])
        require(
            slot in previous.SLOTS
            and tag == "g05_edit"
            and max_retries == 1
            and messages[0]["content"] == SHARED_EDITOR
            and ("history" in packet) == slot.startswith("M")
            and [(r["id"], r["question"], r["expected"]) for r in packet["cases"]]
            == [(c.ident, c.question, c.expected) for c in self.cases],
            "changed editor scope",
        )
        if slot in ("E2", "M2"):
            common = {k: v for k, v in packet.items() if k != "history"}
            require(digest(common) == self.common_hash, "fork changed")
        (r,) = await self.wire.batch("D", slot, tag, [messages])
        return LLMResponse(r["content"], LLMUsage(r["input"], r["output"], base.MODEL))

    async def _evaluate(self, region):
        if region not in self.cache:
            self.wire.allowed = {
                digest(messages(self.task.render(region), c.question)) for c in self.cases
            }
        return await super()._evaluate(region)


async def validate(wire, frozen):
    rows = probes()
    texts = list(dict.fromkeys(v["text"] for v in frozen.values()))
    require(
        all(digest(v["text"].encode()) == v["hash"] for v in frozen.values()), "frozen text changed"
    )
    jobs = []
    for n, r in enumerate(rows):
        offset = n % len(texts)
        for t in texts[offset:] + texts[:offset]:
            jobs.append((r, t, messages(t, r["question"])))
    wire.record("schedule.json", [digest({**base.TARGET, "messages": m}) for _, _, m in jobs])
    wire.phase = "validation"
    wire.allowed = {digest(m) for _, _, m in jobs}
    answers = await wire.answers("V", "frozen", [m for _, _, m in jobs])
    # This is the first access to Q labels. No feedback from here flows back to the editor.
    keys = {
        r["id"]: {"route": history.route(r["facts"]), "count": r["facts"]["批数"]} for r in rows
    }
    sheets = {t: {} for t in texts}
    for (r, t, _), raw in zip(jobs, answers, strict=True):
        sheets[t][r["id"]] = grade(raw, keys[r["id"]])
    versions = {k: Version("", v["text"], sheets[v["text"]]) for k, v in frozen.items()}
    groups = {r["source"] for r in rows}
    pair_pass = {
        k: sorted(
            g for g in groups if all(v.rows[r["id"]]["passed"] for r in rows if r["source"] == g)
        )
        for k, v in versions.items()
    }
    return {
        "unique": len(texts),
        "correct": {k: v.correct for k, v in versions.items()},
        "complete_pairs": pair_pass,
        "wrong": {
            k: [i for i, r in v.rows.items() if not r["passed"]] for k, v in versions.items()
        },
        "sheets": {v.key: v.rows for v in versions.values()},
        "keys": keys,
        "pairs": {
            f"{a}-{b}": base.pair(versions[b], versions[a], rows)
            for a, b in ("ED", "DB", "EB", "CB", "BA", "CA", "DA", "EA", "DC")
        },
    }


async def conduct(root, http=None):
    wire = Wire(root, http)
    config = await protocol()
    wire.record("protocol.json", config)
    engine = Trial(wire)
    check = await recheck(wire, engine)
    wire.record("recheck.json", check)
    result = {
        "protocol": digest(config),
        "recheck": digest(check),
        "gate": check["passed"],
        "status": "not_reproduced",
        "development": None,
        "validation": None,
        "history_effect_pp": None,
    }
    if check["passed"]:
        wire.phase = "edit_and_score"
        dev = await engine.run()
        wire.record("development.json", dev)
        frozen = {k: dev["versions"][v] for k, v in ARMS.items()}
        wire.record("frozen.json", frozen)
        require(digest(load(root / "frozen.json")) == digest(frozen), "freeze failed")
        validation = await validate(wire, frozen)
        same = frozen["D"]["hash"] == frozen["E"]["hash"]
        result.update(
            status="same_delivery" if same else "different_deliveries",
            common_input=engine.common_hash,
            development=digest(dev),
            frozen=digest(frozen),
            dev_correct={k: v["correct"] for k, v in frozen.items()},
            proposals=[
                {
                    k: e[k]
                    for k in ("slot", "reason", "correct", "comparison", "cached", "candidate")
                    if k in e
                }
                for e in dev["attempts"]
                if e["slot"] != "C1"
            ],
            validation=validation,
            history_effect_pp=None if same else validation["pairs"]["E-D"]["net_pp"],
        )
    require(
        len(list(root.glob("attempt-*.json")))
        == len(list(root.glob("receipt-*.json")))
        == len(wire.rows),
        "unmatched attempts",
    )
    result.update(
        ledger=digest(wire.rows),
        usage=base.usage(wire.rows),
        editor_calls=wire.counts["edit"],
        elapsed_ms_sum=sum(r["elapsed_ms"] for r in wire.rows),
        by_arm={
            k: base.usage([r for r in wire.rows if r["arm"] == k])
            for k in ("repeat", *previous.SLOTS, "frozen")
        },
    )
    wire.record("result.json", result)
    wire.record("seal.json", {"sha256": digest(result)})
    return result


def summary(result):
    val = result["validation"]
    return {
        "status": result["status"],
        "development": result.get("dev_correct"),
        "validation": val and val["correct"],
        "complete_pairs": val and {k: len(v) for k, v in val["complete_pairs"].items()},
        "attempts": [(r["slot"], r["reason"]) for r in result.get("proposals", [])],
        "history_effect_pp": result["history_effect_pp"],
        "usage": result["usage"],
        "seal": digest(result),
    }


async def execute(args):
    if args.review:
        return summary(await conduct(OUT))
    config = await protocol()
    if args.live is None:
        return {
            "protocol": digest(config),
            "calls": LIMIT,
            "max_cny": 1,
            "external_requests": 0,
            "screen": config["screen"],
            "pairs": len(CONTRASTS),
        }
    require(args.live == digest(config) and not OUT.exists(), "wrong protocol or run exists")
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
    parser.add_argument("--confirm-222-requests-1-cny", action="store_true")
    args = parser.parse_args(argv)
    if (args.live is not None) != args.confirm_222_requests_1_cny:
        parser.error("live mode requires matching caps")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(execute(args))
        print(canonical(result))
    except Exception as exc:  # noqa: BLE001 - avoid logging service payloads
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None


if __name__ == "__main__":
    main()
