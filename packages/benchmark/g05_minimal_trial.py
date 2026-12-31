"""Single frozen B/D/M check. Only answer requests, default offline, no retries."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from packages.benchmark import g05_history_screen as policy
from packages.benchmark import g05_live as base
from packages.benchmark import g05_minimal as study
from packages.benchmark.g05_claims import StopSearch, messages, require
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers import instruction_minimal
from packages.optimizers.instruction_evolution import Version, compare, grade

OUT = base.ROOT / "benchmark_runs/g05a-minimal-01"
LIMIT, MICRO = 96, 500_000
CAPS = {"D": 24, "V": 72}
HASHES = {
    "B": "272773eabfc297ffa898582ac689e480bf236220a8c7c1565c944aaab12baa07",
    "D": "fc0df1f08d9df9aa2fe6f54c4d32bc2eab12c2f94ba972c7b6bddf93f15d8ef0",
    "M": "ed26288874b98fc5c9ca282c64d41d0dbf789a55445cce8b2ade249e75a9145c",
}
# Each code specifies verified, reviewed, matched, booked, withdrawn, flagged, channel.
# These are new wordings of the same controlled domain, not a new domain or a blind test.
PAIRS = (
    (
        "收款户变更",
        "1100000",
        "1100003",
        "{入口}来件共{批数}批，办理{事项}。当前工单{状态}，重复预警{重复预警}。复核{复核}，正本{正本}。款项{款项}，勾稽{勾稽}。",
    ),
    (
        "收款户变更",
        "1101003",
        "1101002",
        "事项登记：{事项}（本单{批数}批）；提交方式：{入口}。勾稽结果{勾稽}，款项{款项}，正本{正本}；复核{复核}。单据{状态}，重复预警{重复预警}。",
    ),
    (
        "收款户变更",
        "1110001",
        "1110002",
        "当班移交{批数}批。入口是{入口}，业务是{事项}。状态为{状态}，重复预警{重复预警}。正本{正本}，复核{复核}，勾稽{勾稽}，款项{款项}。",
    ),
    (
        "收款户变更",
        "1111000",
        "1111001",
        "核验记录（{事项}，{批数}批）：勾稽{勾稽}、正本{正本}、复核{复核}、款项{款项}。由{入口}提交，现为{状态}，重复预警{重复预警}。",
    ),
    (
        "收款户变更",
        "1000001",
        "1100001",
        "本次变更清单在{入口}登记，共{批数}批，事项{事项}。单据{状态}，正本{正本}。复核{复核}。重复预警{重复预警}，勾稽{勾稽}，款项{款项}。",
    ),
    (
        "收款户变更",
        "1111002",
        "0111002",
        "{事项}的状态核查完毕，工单{状态}。本单通过{入口}报入{批数}批。重复预警{重复预警}；复核{复核}；勾稽{勾稽}；正本{正本}；款项{款项}。",
    ),
    (
        "收款户变更",
        "0101000",
        "1101000",
        "交接摘录 / {事项} / {批数}批 / 来源{入口} / 工单{状态} / 款项{款项} / 正本{正本} / 勾稽{勾稽} / 复核{复核} / 重复预警{重复预警}。",
    ),
    (
        "收款户变更",
        "1110003",
        "1010003",
        "请处理{入口}传来的{事项}，这次有{批数}批。重复预警{重复预警}，正本{正本}，款项{款项}。工单{状态}。另记勾稽{勾稽}，复核{复核}。",
    ),
    (
        "派息查账",
        "1000000",
        "1001000",
        "资金核对：款项{款项}，勾稽{勾稽}，正本{正本}，复核{复核}。{入口}录入{批数}批{事项}，单据{状态}，重复预警{重复预警}。",
    ),
    (
        "派息查账",
        "0010001",
        "0000001",
        "{事项}系{入口}提交，办理批数为{批数}。工单标志为{状态}，正本{正本}，重复预警{重复预警}。台账上款项{款项}、复核{复核}、勾稽{勾稽}。",
    ),
    (
        "收款户变更",
        "1100012",
        "1100112",
        "最新工单状态为{状态}，重复预警{重复预警}。此为{入口}送来的{批数}批{事项}。记录：复核{复核}、正本{正本}、款项{款项}、勾稽{勾稽}。",
    ),
    (
        "凭证调阅",
        "0000103",
        "0000003",
        "{批数}批{事项}从{入口}提交。附件记录正本{正本}、复核{复核}。当前工单{状态}，勾稽{勾稽}、款项{款项}，重复预警{重复预警}。",
    ),
)
OPTIONS = {
    "正本": ("未核验", "核验通过"),
    "复核": ("未完成", "双人完成"),
    "勾稽": ("不符", "相符"),
    "款项": ("未入账", "已入账"),
    "状态": ("有效", "已撤回"),
    "重复预警": ("无", "待排查"),
    "入口": ("托管柜面", "直联通道", "服务专席", "运营平台"),
}


def probes():
    def signature(row):
        return tuple(row[k] for k in base.VOCAB.facts)

    seen = {signature(json.loads(c.question)) for c in base.dev_cases()}
    rows = []
    for n, (kind, a, b, template) in enumerate(PAIRS, 1):
        require(sum(x != y for x, y in zip(a, b, strict=True)) == 1, "unpaired")
        for bits in (a, b):
            facts = {k: v[int(i)] for (k, v), i in zip(OPTIONS.items(), bits, strict=True)}
            facts.update(事项=kind, 批数=30 + n)
            require(signature(facts) not in seen, "duplicate development or validation facts")
            seen.add(signature(facts))
            rows.append(
                {
                    "id": f"L{len(rows) + 1:02}",
                    "source": f"pair-{n:02}",
                    "question": template.format(**facts),
                    "facts": facts,
                }
            )
    require(len({r["question"] for r in rows}) == 24, "duplicate text")
    return rows


async def freeze():
    proposal = await study.custody()
    old = base.ROOT / "benchmark_runs/g05a-history-01/frozen.json"
    versions = (
        load(old)
        if old.exists()
        else load(policy.CHECKPOINTS / "2026-12-22/g05a-history.json")["frozen"]
    )
    texts = {
        "B": proposal["parent_text"],
        "D": versions["D"]["text"],
        "M": proposal["candidate_text"],
    }
    require({k: digest(v.encode()) for k, v in texts.items()} == HASHES, "changed instructions")
    require(
        base.MODEL == "deepseek-flash"
        and base.ENDPOINT == "https://api.deepseek.com/chat/completions",
        "provider mismatch",
    )
    config = {
        "study": "g05a-minimal-01",
        "target": base.TARGET,
        "endpoint": base.ENDPOINT,
        "input_hashes": {k: base.HASHES[k] for k in ("D.json", "D-keys.json")},
        "instructions": HASHES,
        "development_proposal": digest(proposal["decision"]),
        "probe_hash": digest(probes()),
        "requests": LIMIT,
        "caps": CAPS,
        "micro_cny": MICRO,
        "gate": "M must fix at least one whole D case vs B without any new failure or critical loss",
        "primary": "M-B on all 24, secondary M-D. Report complete pairs, register recall, regressions. No selection.",
        "sources": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                Path(base.__file__),
                Path(study.__file__),
                Path(policy.__file__),
                Path(instruction_minimal.__file__),
            )
        },
    }
    return config, texts


class Wire(base.Wire):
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


async def evaluate(wire, texts):
    stage = wire.phase
    dev = stage == "D"
    rows = base.checked("D.json") if dev else probes()
    arms = "BM" if dev else "BDM"
    jobs = []
    for n, row in enumerate(rows):
        j = n % len(arms)
        jobs.extend(
            (arm, row["id"], messages(texts[arm], row["question"])) for arm in arms[j:] + arms[:j]
        )
    wire.pending = [digest(m) for _, _, m in jobs]
    require(len(set(wire.pending)) == CAPS[stage], "invalid schedule")
    wire.record(f"schedule-{stage}.json", list(wire.pending))
    raw = await wire.answers(stage, "frozen", [m for _, _, m in jobs])
    require(not wire.pending, "missing answers")
    keys = (
        base.checked("D-keys.json")
        if dev
        else {
            r["id"]: {"route": policy.route(r["facts"]), "count": r["facts"]["批数"]} for r in rows
        }
    )
    versions = {k: Version("", texts[k], {}) for k in arms}
    for (arm, i, _), a in zip(jobs, raw, strict=True):
        versions[arm].rows[i] = grade(a, keys[i])
    out = {
        "correct": {k: v.correct for k, v in versions.items()},
        "rows": {k: v.rows for k, v in versions.items()},
        "M-B": compare(versions["B"], versions["M"], base.TASK.critical),
    }
    if not dev:
        positive = [i for i, key in keys.items() if key["route"] == "register"]
        out.update(
            keys=keys,
            register_ids=positive,
            register_correct={
                k: sum("route" not in v.rows[i]["wrong"] for i in positive)
                for k, v in versions.items()
            },
            complete_pairs={
                k: sum(
                    v.rows[x["id"]]["passed"] and v.rows[y["id"]]["passed"]
                    for x, y in zip(rows[::2], rows[1::2], strict=True)
                )
                for k, v in versions.items()
            },
            paired={k: base.pair(versions[k], versions["M"], rows) for k in "BD"},
        )
    return out


async def conduct(root, http=None):
    config, texts = await freeze()
    wire = Wire(root, http)
    wire.record("protocol.json", config)
    wire.record("frozen.json", texts)
    dev = await evaluate(wire, texts)
    wire.record("development.json", dev)
    validation = None
    if dev["M-B"]["reason"] == "accepted":
        wire.phase = "V"
        validation = await evaluate(wire, texts)
    require(
        len(wire.rows)
        == len(list(root.glob("receipt-*.json")))
        == len(list(root.glob("attempt-*.json"))),
        "incomplete receipts",
    )
    result = {
        "protocol": digest(config),
        "development": digest(dev),
        "dev": dev["correct"],
        "gate": dev["M-B"],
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
        config, _ = await freeze()
        if args.live is None:
            return {
                "protocol": digest(config),
                "external_requests": 0,
                "calls": LIMIT,
                "max_cny": 0.5,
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
            result = await conduct(OUT, client)
        require(digest(result) == digest(await conduct(OUT)), "replay failed")
    return {
        "dev": result["dev"],
        "gate": result["gate"]["reason"],
        "validation": result["validation"] and result["validation"]["correct"],
        "usage": result["usage"],
        "seal": digest(result),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", metavar="PROTOCOL_HASH")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("--confirm-96-requests-050-cny", action="store_true")
    args = parser.parse_args()
    if (args.live is not None) != args.confirm_96_requests_050_cny:
        parser.error("live mode requires matching caps")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            response = asyncio.run(execute(args))
        print(canonical(response))
    except Exception as exc:  # noqa: BLE001 - do not print provider responses
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None
