"""One predeclared G05a study, with a single shared budget. Preview and replay are offline."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from time import monotonic

import httpx

from packages.benchmark.g05_claims import (
    EDIT,
    ENDPOINT,
    MODEL,
    TARGET,
    StopSearch,
    messages,
    require,
    save,
)
from packages.benchmark.g05_rules import STRATEGIES
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.minutes_pilot import EXAMPLES, ROOT
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.acceptance import _paired_by_family
from packages.optimizers.instruction_evolution import DevCase, Patch, Task, Version, compare, grade
from packages.optimizers.instruction_repair import BOUNDARY_EDITOR
from packages.optimizers.instruction_rules import (
    ANALYZE,
    HYPOTHESES,
    WRITE,
    Observation,
    RuleEvolution,
    Vocabulary,
)

OUT = ROOT / "benchmark_runs/g05a-live-01"
DATA = EXAMPLES / "g05_live"
LIMIT, MICRO = 589, 2_000_000
CAPS = {"D": 229, "V": 120, "T": 240}
HASHES = {
    "D.json": "a830f78096778780a0f5957bfa5360ba9e0a5022af857e06450c44b1d17d54c9",
    "D-keys.json": "c1e0df35e9cd872b5215c34e203146b701f464f1d07d302bffa970e7078cec2f",
    "V.json": "09d83c930569b19a39dec710eaba36af9259f2d5891d5035797050008ca9524c",
    "V-keys.json": "ce5549fae32c5b1368a1ff65dc2410337d8088eb294d34ba202bb99e94eb7921",
    "T.json": "ef44bbfbb8790bcd37bb57fccfde847fe0a8698a6e19427323ed14392d5992d6",
    "T-keys.json": "a5128c297c6bb9d698b6843126de2e9efb642e7c3ac89b3f8b6c96cf6ab5e8aa",
}
TASK = Task(
    contract="为虚构的托管运营台修订分流指令。根据核准开发记录推断必要的分流条件。保留已撤回和重复预警的优先级。只修改分流段落，须适应相同事实的自然语言表述。",
    prefix="你处理虚构的托管工单。严格按分流规则从前到后判断，命中即停。只依据本单当前事实，不能自行增加业务规则。\n",
    editable="工单已撤回则关闭。否则，重复预警待排查则交风控岗。其余交受理台。",
    suffix="\n仅输出 JSON 对象，恰好含 route 和 count。route 只能取 close（关闭）、risk（风控岗）、register（登记岗）、reconcile（清算岗）、desk（受理台）。count 为工单批数，照录为整数，任何分流结果均不修改。",
    critical=("route", "count"),
    allowed_literals=("close", "risk", "register", "reconcile", "desk"),
    max_chars=400,
)
FAULT = (
    "工单已撤回则关闭。收款户变更交登记岗，派息查账交清算岗。重复预警待排查交风控岗。其余交受理台。"
)
VOCAB = Vocabulary(
    facts={
        "事项": ("收款户变更", "派息查账", "凭证调阅"),
        "状态": ("已撤回", "有效"),
        "重复预警": ("无", "待排查"),
        "正本": ("未核验", "核验通过"),
        "复核": ("双人完成", "未完成"),
        "勾稽": ("相符", "不符"),
        "款项": ("已入账", "未入账"),
        "入口": ("托管柜面", "直联通道", "服务专席", "运营平台"),
    },
    actions={"route": TASK.allowed_literals},
)
EDIT_SETTINGS = {**EDIT, "max_tokens": 2048}


def checked(name):
    data = load(DATA / name)
    require(digest(data) == HASHES[name], "material changed")
    return data


def partition(stage):
    questions = checked(stage + ".json")
    keys = checked(stage + "-keys.json")
    require(len(questions) == len(keys) == (24 if stage == "T" else 12), "invalid split")
    return [(r, keys[r["id"]]) for r in questions]


def dev_cases():
    return [
        DevCase(
            partition="dev",
            ident=r["id"],
            family=r["source"],
            question=r["question"],
            condition=json.loads(r["question"])["事项"],
            expected=y,
        )
        for r, y in partition("D")
    ]


def extract(question):
    attrs = json.loads(question)
    require(set(attrs) == set(VOCAB.facts) | {"批数"}, "invalid facts")
    return {
        k: Observation(value=attrs[k], quote=canonical(k) + ":" + canonical(attrs[k]))
        for k in VOCAB.facts
    }


def protocol():
    rows = [r for stage in CAPS for r in checked(stage + ".json")]
    require(all(len({r[k] for r in rows}) == 48 for k in ["id", "event", "question"]), "overlap")
    require(all(r["source"].startswith(r["id"][0] + "-") for r in rows), "family overlap")
    require(
        ENDPOINT == "https://api.deepseek.com/chat/completions" and MODEL == "deepseek-flash",
        "scope",
    )
    return {
        "protocol": "g05-custody-v1",
        "endpoint": ENDPOINT,
        "task": TASK.model_dump(mode="json"),
        "failed_example": FAULT,
        "materials": HASHES,
        "vocabulary": VOCAB.model_dump(mode="json"),
        "editor": EDIT_SETTINGS,
        "target": TARGET,
        "max_calls": LIMIT,
        "caps": CAPS,
        "max_micro_cny": MICRO,
        "optimizer_calls": 25,
        "max_per_batch": 6,
        "arms": list(STRATEGIES),
        "stop": "no mixed harm, no dev gain, all changed versions harm V, incomplete, or insufficient budget",
        "sources": {
            p.name: digest(p.read_bytes())
            for p in [
                Path(__file__),
                *(
                    ROOT / "packages" / "optimizers" / n
                    for n in (
                        "instruction_evolution.py",
                        "instruction_repair.py",
                        "instruction_rules.py",
                    )
                ),
            ]
        },
    }


def usage(rows):
    inp, out, hit = [sum(r[key] for r in rows) for key in ("input", "output", "cached")]
    return {
        "requests": len(rows),
        "input": inp,
        "output": out,
        "cached": hit,
        "peak_uncached_cny": (2 * inp + 8 * out) / 1e6,
        "peak_with_cache_cny": round((2 * inp + 8 * out - 1.96 * hit) / 1e6, 8),
    }


class Wire:
    """Reserve the whole batch before sending. Rebuild the identical schedule on local replay."""

    def __init__(self, root, http):
        self.root, self.http = root, http
        self.rows = []
        self.spent = 0
        self.counts = Counter()
        self.stopped = False

    def record(self, name, value):
        path = self.root / name
        if self.http is None:
            require(digest(load(path)) == digest(value), "replay mismatch: " + name)
        else:
            save(path, value)

    async def _fetch(self, entry, body):
        path = self.root / f"receipt-{entry['n']:03}.json"
        if self.http is None:
            rec = load(path)
        else:
            start = monotonic()
            response = await self.http.post(ENDPOINT, json=body)
            require(response.status_code == 200, f"HTTP {response.status_code}")
            obj = response.json()
            info = obj["usage"]
            variant = obj["choices"][0]
            rec = {
                **entry,
                "model": obj["model"],
                "content": variant["message"]["content"],
                "finish": variant["finish_reason"],
                "input": info["prompt_tokens"],
                "output": info["completion_tokens"],
                "cached": info.get("prompt_cache_hit_tokens", 0),
                "elapsed_ms": round((monotonic() - start) * 1000),
            }
            save(path, rec)
        require(
            entry.items() <= rec.items()
            and rec["model"] == MODEL
            and rec["finish"] == "stop"
            and isinstance(rec["content"], str)
            and all(type(rec[k]) is int for k in ("input", "output", "cached"))
            and 0 <= rec["cached"] <= rec["input"] <= entry["input_bound"]
            and rec["input"] > 0
            and 0 < rec["output"] <= body["max_tokens"],
            "invalid receipt",
        )
        return rec

    async def batch(self, stage, arm, role, requests):
        require(not self.stopped and 0 < len(requests) <= 6 and stage in CAPS, "invalid batch")
        self.stopped = True
        edit = role != "g05_answer"
        require(not edit or stage == "D" and len(requests) == 1, "editing outside development")
        require(
            self.counts[stage] + len(requests) <= CAPS[stage]
            and len(self.rows) + len(requests) <= LIMIT
            and self.counts["edit"] + int(edit) <= 25,
            "call cap",
        )
        plans = []
        for offset, msg in enumerate(requests, 1):
            body = {**(EDIT_SETTINGS if edit else TARGET), "messages": msg}
            require(
                [m["role"] for m in msg] == ["system", "user"]
                and not any(x in canonical(msg) for x in ("/Users/", "/private/", "sk-")),
                "scope",
            )
            bound = len(canonical(body).encode()) + 2048
            reserve = 2 * bound + 8 * body["max_tokens"]
            plans.append(
                (
                    {
                        "n": len(self.rows) + offset,
                        "stage": stage,
                        "arm": arm,
                        "role": role,
                        "body": digest(body),
                        "input_bound": bound,
                        "reserve": reserve,
                    },
                    body,
                )
            )
        require(self.spent + sum(e["reserve"] for e, _ in plans) <= MICRO, "CNY cap")
        for entry, _ in plans:
            self.record(f"attempt-{entry['n']:03}.json", entry)
        results = await asyncio.gather(
            *(self._fetch(e, b) for e, b in plans), return_exceptions=True
        )
        for rec in results:
            if isinstance(rec, BaseException):
                raise rec
            self.rows.append(rec)
            self.spent += 2 * rec["input"] + 8 * rec["output"]
        self.counts.update({stage: len(results), "edit": int(edit)})
        self.stopped = False
        if self.http is not None and (edit or len(self.rows) % 12 < 6):
            print(stage, arm, role, len(self.rows), "peak CNY", self.spent / 1e6, flush=True)
        return results

    async def answers(self, stage, arm, jobs):
        replies = []
        for i in range(0, len(jobs), 6):
            replies += await self.batch(stage, arm, "g05_answer", jobs[i : i + 6])
        return [r["content"] for r in replies]


class Editor:
    def __init__(self, wire, mode, cases):
        self.wire, self.mode, self.cases = wire, mode, cases

    async def chat(self, messages, *, tag, max_retries):
        packet = json.loads(messages[1]["content"])
        require(
            max_retries == 1
            and messages[0]["content"]
            in {"g05_analyze": (ANALYZE, HYPOTHESES), "g05_edit": (BOUNDARY_EDITOR, WRITE)}[tag]
            and [(r["id"], r["question"], r["expected"]) for r in packet["cases"]]
            == [(c.ident, c.question, c.expected) for c in self.cases],
            "incorrect editor material",
        )
        (rec,) = await self.wire.batch("D", self.mode, tag, [messages])
        return LLMResponse(rec["content"], LLMUsage(rec["input"], rec["output"], MODEL))


class Study(RuleEvolution):
    """A controlled harmful edit precedes the common first proposal of every strategy."""

    def __init__(self, wire, mode, cache):
        cases = dev_cases()
        editor = Editor(wire, mode, cases)
        super().__init__(
            TASK,
            cases,
            proposer=editor,
            target=editor,
            max_calls=10,
            max_tokens=500000,
            strategy=mode,
            vocabulary=VOCAB,
            extract=extract,
        )
        self.wire = wire
        self.cache = cache
        self.incident = None
        self.answer_hashes = []

    async def _evaluate(self, region):
        text = TASK.render(region)
        self.answer_hashes.append(digest(text.encode()))
        if region not in self.cache:
            jobs = [messages(text, c.question) for c in self.cases]
            arm = "shared" if region in (TASK.editable, FAULT) else self.strategy
            raw = await self.wire.answers("D", arm, jobs)
            self.cache[region] = Version(
                region,
                text,
                {c.ident: grade(r, c.expected) for c, r in zip(self.cases, raw, strict=True)},
            )
        return self.cache[region]

    def _edit_request(self, slot, parent, rejected):
        # R never sees E's attempts or outcomes. Both see the same controlled incident at P0.
        if not rejected and parent.region == TASK.editable:
            rejected = self.incident
        return super()._edit_request(slot, parent, rejected)

    async def search(self, incident):
        self.incident = incident
        result = await self.run()
        result["editor_calls"] = result.pop("calls")
        result["editor_tokens"] = result.pop("tokens")
        result["evaluated"] = list(dict.fromkeys(self.answer_hashes))
        result["results"] = {h: result["results"][h] for h in result["evaluated"]}
        for rec in result["receipts"]:
            rec.pop("elapsed_ms")
        return result


async def prepare(wire, cache):
    study = Study(wire, "B", cache)
    parent = await study._evaluate(TASK.editable)
    failed = await study._evaluate(FAULT)
    delta = compare(parent, failed, TASK.critical)
    if not delta["fixed"] or not delta["regressed"]:
        return None, delta
    patch = Patch(
        action="patch",
        parent_hash=parent.key,
        find=parent.region,
        replace=failed.region,
        evidence_ids=delta["fixed"],
        preserve_ids=[i for i, r in parent.rows.items() if r["passed"]],
        prediction="这是预置的过宽改稿，尝试分流两类业务。根据实际错误收窄条件，并检查优先级。",
    )
    return {"patch": patch.model_dump()}, delta


def pair(old, new, rows):
    planned = [(r["id"], 1) for r in rows]

    def scores(v):
        return {k: v.rows[k[0]]["passed"] for k in planned}

    stats = _paired_by_family(scores(old), scores(new), planned, [r["source"] for r in rows], 121)
    return {
        "delta": compare(old, new, TASK.critical),
        "net_pp": stats["net_pp"],
        "groups": stats["families"],
        "interval_pp": stats["family_interval_pp"],
    }


async def assess(wire, stage, texts):
    rows = checked(stage + ".json")
    unique = list(dict.fromkeys(texts.values()))
    schedule = []
    for i, r in enumerate(rows):
        offset = i % len(unique)
        for text in unique[offset:] + unique[:offset]:
            schedule.append((r["id"], text, messages(text, r["question"])))
    wire.record(
        stage + "-schedule.json", [digest({**TARGET, "messages": m}) for _, _, m in schedule]
    )
    raw = await wire.answers(stage, "frozen", [m for _, _, m in schedule])
    # Only open this split's grading keys once all its model calls are complete.
    keys = checked(stage + "-keys.json")
    outputs = {t: {} for t in unique}
    for (ident, text, _), answer in zip(schedule, raw, strict=True):
        outputs[text][ident] = grade(answer, keys[ident])
    versions = {k: Version("", text, outputs[text]) for k, text in texts.items()}
    require(all(len(v.rows) == len(rows) for v in versions.values()), "partial split")
    pairs = {}
    for mode in STRATEGIES:
        for after, before in (("E3", "R3"), ("E3", "E1")):
            pairs[mode + "." + after + "-" + before] = pair(
                versions[mode + "." + before], versions[mode + "." + after], rows
            )
    for a, b in (("B2", "B"), ("C", "B2"), ("C", "B")):
        pairs[a + "-" + b + ".E1"] = pair(versions[b + ".E1"], versions[a + ".E1"], rows)
    result = {
        "n": len(rows),
        "unique_versions": len(unique),
        "correct": {k: v.correct for k, v in versions.items()},
        "vs_original": {k: pair(versions["P0"], v, rows) for k, v in versions.items() if k != "P0"},
        "paired": pairs,
    }
    wire.record(stage + "-graded.json", {v.key: v.rows for v in versions.values()})
    return result


def summarize(wire, mode, report):
    keys = set(report["evaluated"])
    keys.add(digest(TASK.render(FAULT).encode()))
    bodies = {
        digest({**TARGET, "messages": messages(TASK.render(region), c.question)})
        for region in [TASK.editable, FAULT]
        for c in dev_cases()
    }
    for e in report["attempts"]:
        if "candidate" in e:
            packet = json.loads(e["messages"][1]["content"])
            patch = json.loads(e["response"])
            region = packet["editable_region"].replace(patch["find"], patch["replace"], 1)
            require(digest(TASK.render(region).encode()) == e["candidate"], "lineage mismatch")
            bodies.update(
                digest({**TARGET, "messages": messages(TASK.render(region), c.question)})
                for c in dev_cases()
            )
    own = [r for r in wire.rows if r["arm"] == mode]
    alone = [
        r
        for r in wire.rows
        if r["body"] in bodies or (r["arm"] == mode and r["role"] != "g05_answer")
    ]
    require(len(alone) == 12 * len(keys) + report["editor_calls"], "unmatched standalone usage")
    return {
        "outcome": report["outcome"],
        "dev": {k: v["correct"] for k, v in report["versions"].items()},
        "attempts": [
            {
                k: e[k]
                for k in (
                    "slot",
                    "parent",
                    "candidate",
                    "retained",
                    "reason",
                    "correct",
                    "comparison",
                    "prediction_check",
                    "projection_check",
                )
                if k in e
            }
            for e in report["attempts"]
        ],
        "editor_calls": report["editor_calls"],
        "physical": usage(own),
        "standalone_D": usage(alone),
    }


async def conduct(root, http=None):
    if http is None:
        previous = load(root / "result.json")
        require(digest(previous) == load(root / "seal.json")["sha256"], "changed results")
        receipts = [load(p) for p in sorted(root.glob("receipt-*.json"))]
        require(digest(receipts) == previous["ledger_hash"], "changed receipts")
    wire = Wire(root, http)
    config = protocol()
    wire.record("protocol.json", config)
    cache = {}
    incident, delta = await prepare(wire, cache)
    result = {
        "protocol_hash": digest(config),
        "incident": delta,
        "methods": {},
        "status": "no_mixed_failure",
        "external_model": MODEL,
    }
    texts = {"P0": TASK.render(TASK.editable)}
    if incident:
        reports = {}
        for mode in STRATEGIES:
            study = Study(wire, mode, cache)
            report = await study.search(incident)
            wire.record(mode + "-development.json", report)
            reports[mode] = report
            result["methods"][mode] = summarize(wire, mode, report)
            for label in ("E1", "R3", "E3"):
                texts[f"{mode}.{label}"] = report["versions"][label]["text"]
        first = [r["attempts"][0] for r in reports.values()]
        packets = [(e["analysis"] or e)["messages"][1] for e in first]
        require(packets[0] == packets[1] == packets[2], "unpaired initial feedback")
        result["initial_feedback_hash"] = digest(packets[0])
        result["status"] = "no_dev_gain"
    freeze = {"protocol": digest(config), "texts": texts, "methods": digest(result["methods"])}
    wire.record("frozen.json", freeze)
    result["freeze_hash"] = digest(freeze)
    result["versions"] = {k: digest(v.encode()) for k, v in texts.items()}
    if len(set(texts.values())) > 1:
        result["V"] = await assess(wire, "V", texts)
        result["status"] = "all_changed_regressed_on_V"
        eligible = [
            k
            for k, v in result["V"]["vs_original"].items()
            if texts[k] != texts["P0"]
            and not v["delta"]["critical_losses"]
            and not v["delta"]["regressed"]
        ]
        if eligible:
            require(digest(load(root / "frozen.json")) == result["freeze_hash"], "freeze changed")
            # Validation only gates the cohort. Every frozen snapshot goes to T.
            result["T"] = await assess(wire, "T", texts)
            result["status"] = "holdout_scored"
    result.update(
        usage=usage(wire.rows),
        counts=dict(wire.counts),
        ledger_hash=digest(wire.rows),
        per_stage={stage: usage([r for r in wire.rows if r["stage"] == stage]) for stage in CAPS},
    )
    require(
        len(list(root.glob("attempt-*.json")))
        == len(list(root.glob("receipt-*.json")))
        == len(wire.rows),
        "incomplete ledger",
    )
    wire.record("result.json", result)
    wire.record("seal.json", {"sha256": digest(result)})
    return result


def summary(result):
    return {
        "status": result["status"],
        "usage": result["usage"],
        "counts": result["counts"],
        "dev": {
            m: [v["outcome"], v["dev"], [(a["slot"], a["reason"]) for a in v["attempts"]]]
            for m, v in result["methods"].items()
        },
        **{s: result[s]["correct"] for s in ("V", "T") if s in result},
        "seal": digest(result),
    }


async def execute(args):
    if args.review:
        return summary(await conduct(OUT))
    keyhash = digest(protocol())
    if args.live is None:
        return {"protocol": keyhash, "max_calls": LIMIT, "max_cny": 2, "external_requests": 0}
    require(args.live == keyhash and not OUT.exists(), "wrong protocol or study already started")
    from dotenv import dotenv_values

    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "missing project key",
    )
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key},
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(120, connect=15),
    ) as http:
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        live = await conduct(OUT, http)
    require(digest(live) == digest(await conduct(OUT)), "replay failed")
    return summary(live)


def main(argv=None):
    p = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    m = p.add_mutually_exclusive_group()
    m.add_argument("--live", metavar="PROTOCOL_SHA256")
    m.add_argument("--review", action="store_true")
    p.add_argument("--confirm-589-requests-2-cny", action="store_true")
    args = p.parse_args(argv)
    if (args.live is not None) != args.confirm_589_requests_2_cny:
        p.error("live mode requires the matching explicit cap")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(execute(args))
        print(canonical(result))
    except Exception as exc:  # noqa: BLE001 - suppress provider details and all credentials
        while exc.__cause__:
            exc = exc.__cause__
        detail = str(exc) if isinstance(exc, StopSearch) else type(exc).__name__
        raise SystemExit("G05a study stopped: " + detail) from None


if __name__ == "__main__":
    main()
