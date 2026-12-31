"""Five-arm extraction study. Offline preview by default, independently gated pilot and search."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

import httpx

from packages.benchmark import g05_live as base
from packages.benchmark import g05_memory as previous
from packages.benchmark.g05_claims import StopSearch, messages, require
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_ablation import SHARED_EDITOR, AblationEvolution
from packages.optimizers.instruction_evolution import DevCase, Task, Version, _parse, compare, grade

ROOT = base.ROOT
OUT = ROOT / "benchmark_runs/g05a-ablation-01"
DATA = ROOT / "examples/benchmark/g05_extraction"
MANIFEST = "2a60ade91451d33b2a09f70a64e651c0623b80834584a8fa2085712417a9853a"
FIELDS = ("issuer", "actual_issue_amount", "coupon_rate_pct", "term_years", "interest_start_date")
ARMS = {"A": "P0", "B": "E1", "C": "R3", "D": "E3", "E": "M3"}
SLOTS = ("C1", "R2", "E2", "M2", "R3", "E3", "M3")
MAX_CALLS, MAX_MICRO = 275, 1_000_000
TASK = Task(
    contract="从虚构的债券公告抽取指定券的发行结果。重视不同口径、单位与未披露字段，不引入具体样本数据。不得修改字段定义。",
    prefix="根据单条虚构债券公告提取指定债券的发行信息。只使用公告中的事实。\n",
    editable="以目标品种最终生效的条款为准。区分计划与实际发行，统一单位，无法确定的值填 null。",
    suffix=(
        "\n只返回 JSON，恰好五个键。issuer 为发行人全称。actual_issue_amount 为本次实际发行面值（人民币元整数）。"
        "coupon_rate_pct 为初始年票面利率的百分数值，不带百分号。term_years 为合同约定总期限（整年，两段固定期限相加，无固定到期日填 null）。"
        "interest_start_date 为起息日，格式 YYYY-MM-DD。数值用 JSON 数字，空值用 null。"
    ),
    critical=FIELDS,
    allowed_literals=("0", "12", "100", "10000", "100000000"),
    max_chars=600,
)


def manifest():
    data = load(DATA / "manifest.json")
    require(digest(data) == MANIFEST, "changed dataset manifest")
    return data


def read(split, *, answers=False):
    require(split in ("pilot", "dev", "validation"), "sealed or unknown partition")
    info = manifest()[split]
    obj = load(DATA / (split + ("-keys" if answers else "") + ".json"))
    require(
        len(obj) == info["n"] and digest(obj) == info["answers" if answers else "questions"],
        "changed material",
    )
    return obj


def development():
    keys = read("dev", answers=True)
    return [
        DevCase(
            partition="dev",
            ident=q["id"],
            family=q["source"],
            question=q["question"],
            condition=q["condition"],
            expected=keys[q["id"]],
            entities=(keys[q["id"]]["issuer"],),
        )
        for q in read("dev")
    ]


def metadata():
    splits = manifest()
    names = [s for item in splits.values() for s in item["sources"]]
    require(len(names) == len(set(names)), "template overlap")
    require(
        base.MODEL == "deepseek-flash"
        and base.ENDPOINT == "https://api.deepseek.com/chat/completions",
        "scope",
    )
    sources = [
        Path(__file__),
        Path(base.__file__),
        *(
            ROOT / "packages" / "optimizers" / f"instruction_{s}.py"
            for s in ("ablation", "memory", "evolution", "repair")
        ),
    ]
    return {
        "protocol": "extraction-ablation-v1",
        "endpoint": base.ENDPOINT,
        "target": base.TARGET,
        "editor": base.EDIT_SETTINGS,
        "materials": splits,
        "task": TASK.model_dump(mode="json"),
        "editor_hash": digest(SHARED_EDITOR),
        "arms": ARMS,
        "caps": {
            "pilot": 8,
            "dev": 167,
            "validation": 100,
            "holdout": 0,
            "calls": MAX_CALLS,
            "micro_cny": MAX_MICRO,
        },
        "design": "Two or more verified content errors on separate pilot rows required. Share first edit. D and E share evidence policy. E alone sees its own trail. Stop on perfect D. Freeze all retained texts before V. No post-V editing.",
        "code": {p.name: digest(p.read_bytes()) for p in sources},
    }


def score(raw, expected):
    """Value equality for JSON numbers. Reject strings, booleans, duplicate keys and extra fields."""
    try:
        obj = _parse(raw)
    except (ValueError, RecursionError):
        return grade(raw, expected)
    if not isinstance(obj, dict):
        return grade(raw, expected)
    for field in ("actual_issue_amount", "term_years"):
        value = obj.get(field)
        if type(value) is float and value.is_integer():
            obj[field] = int(value)
    rate = obj.get("coupon_rate_pct")
    if type(rate) is int and abs(rate) < 10000:
        obj["coupon_rate_pct"] = float(rate)
    return grade(canonical(obj), expected)


def typed(field, value):
    if value is None:
        return True
    if field == "issuer":
        return isinstance(value, str) and bool(value.strip())
    if field == "interest_start_date":
        try:
            return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
        except ValueError:
            return False
    return type(value) is (float if field == "coupon_rate_pct" else int)


def content_errors(row, expected):
    """Only count comparable, substantive values. Neither conversion errors nor invalid JSON open the gate."""
    actual = row["actual"]
    if row["format_error"] or not isinstance(actual, dict):
        return []
    return [
        k
        for k in row["wrong"]
        if typed(k, actual[k])
        and not (isinstance(actual[k], str) and actual[k].strip() == expected[k])
    ]


def measures(sheet, keys):
    fields = Counter(f for r in sheet.values() for f in r["wrong"])
    nulls = [(i, k) for i, y in keys.items() for k, v in y.items() if v is None]
    invented = sum(
        isinstance(sheet[i]["actual"], dict) and sheet[i]["actual"].get(k) is not None
        for i, k in nulls
    )
    return {
        "n": len(sheet),
        "correct": sum(r["passed"] for r in sheet.values()),
        "field_correct": {k: len(sheet) - fields[k] for k in FIELDS},
        "null_fields": len(nulls),
        "invented": invented,
        "valid_format": sum(
            not r["format_error"] and all(typed(k, r["actual"][k]) for k in FIELDS)
            for r in sheet.values()
        ),
    }


class Wire(base.Wire):
    """Use the previous bounded transport. Account for the paid pilot before any search call."""

    def __init__(self, root, http, prior=None):
        super().__init__(root, http)
        if http is None:
            saved = load(root / "result.json")
            require(digest(saved) == load(root / "seal.json")["sha256"], "changed summary")
            ledger = [load(p) for p in sorted(root.glob("receipt-*.json"))]
            require(digest(ledger) == saved["ledger"], "changed receipts")
        self.pilot = prior is None
        self.previous = prior or []
        self.spent = sum(2 * r["input"] + 8 * r["output"] for r in self.previous)

    async def batch(self, stage, arm, role, requests):
        edit = role == "g05_edit"
        require(role in ("g05_edit", "g05_answer"), "invalid role")
        if self.pilot:
            require((stage, arm, edit) == ("D", "pilot", False), "pilot only")
        else:
            require(
                (stage == "D" and (arm in SLOTS or (arm == "P0" and not edit)))
                or (stage == "V" and arm == "frozen" and not edit),
                "unapproved stage",
            )
        cap = 8 if self.pilot else {"D": 167, "V": 100}[stage]
        require(
            len(self.previous) + len(self.rows) + len(requests) <= MAX_CALLS
            and self.counts[stage] + len(requests) <= cap
            and self.counts["edit"] + int(edit) <= 7,
            "request cap",
        )
        settings = base.EDIT_SETTINGS if edit else base.TARGET
        reserve = sum(
            2 * (len(canonical({**settings, "messages": msg}).encode()) + 2048)
            + 8 * settings["max_tokens"]
            for msg in requests
        )
        require(self.spent + reserve <= (100000 if self.pilot else MAX_MICRO), "CNY cap")
        return await super().batch(stage, arm, role, requests)

    def finish(self, result):
        require(
            len(list(self.root.glob("attempt-*.json")))
            == len(list(self.root.glob("receipt-*.json")))
            == len(self.rows),
            "incomplete ledger",
        )
        result.update(
            protocol=digest(metadata()),
            ledger=digest(self.rows),
            usage=base.usage(self.rows),
            total=base.usage(self.previous + self.rows),
        )
        self.record("result.json", result)
        self.record("seal.json", {"sha256": digest(result)})
        return result


async def pilot(root, http=None):
    wire = Wire(root, http)
    wire.record("protocol.json", metadata())
    questions = read("pilot")
    raw = await wire.answers(
        "D", "pilot", [messages(TASK.render(TASK.editable), q["question"]) for q in questions]
    )
    keys = read("pilot", answers=True)
    rows = {q["id"]: score(a, keys[q["id"]]) for q, a in zip(questions, raw, strict=True)}
    errors = {i: bad for i, r in rows.items() if (bad := content_errors(r, keys[i]))}
    return wire.finish(
        {
            "status": "review_content" if len(errors) >= 2 else "stop_after_pilot",
            "metrics": measures(rows, keys),
            "content_errors": errors,
            "rows": rows,
        }
    )


class Extraction(AblationEvolution):
    def __init__(self, wire):
        super().__init__(
            TASK, development(), target=self, proposer=self, max_calls=7, max_tokens=300000
        )
        self.wire = wire

    async def chat(self, messages, *, tag, max_retries):
        slot = self.history[-1]["slot"]
        packet = json.loads(messages[1]["content"])
        require(
            tag == "g05_edit" and max_retries == 1 and messages[0]["content"] == SHARED_EDITOR,
            "invalid editor",
        )
        require(
            ("history" in packet) == slot.startswith("M") and packet["last_rejection"] is None,
            "history leak",
        )
        require(
            [(r["id"], r["question"], r["expected"]) for r in packet["cases"]]
            == [(c.ident, c.question, c.expected) for c in self.cases],
            "editor data",
        )
        (rec,) = await self.wire.batch("D", slot, tag, [messages])
        return LLMResponse(rec["content"], LLMUsage(rec["input"], rec["output"], base.MODEL))

    async def _evaluate(self, region):
        if region not in self.cache:
            text = self.task.render(region)
            slot = self.history[-1]["slot"] if self.history else "P0"
            replies = await self.wire.answers(
                "D", slot, [messages(text, c.question) for c in self.cases]
            )
            rows = {c.ident: score(a, c.expected) for c, a in zip(self.cases, replies, strict=True)}
            self.cache[region] = Version(region, text, rows)
        return self.cache[region]


def diagnose(report):
    events = []
    for event in report["attempts"]:
        obj = json.loads(event["messages"][1]["content"])
        stripped = {k: v for k, v in obj.items() if k != "history"}
        reasons = {"invalid_proposal": "invalid_format", "accepted": "accepted"}
        reason = (
            "duplicate" if event.get("cached") else reasons.get(event["reason"], event["reason"])
        )
        events.append(
            {
                "slot": event["slot"],
                "reason": reason,
                "decision": event["reason"],
                "parent": event["parent"],
                "retained": event["retained"],
                "common_input": digest(stripped),
                "history_size": len(obj.get("history", [])),
                "history_pairs": [
                    [g["current_ids"], g["historical_ids"]]
                    for g in obj["groups"]
                    if g.get("historical_ids")
                ],
                "delta": event.get("comparison"),
            }
        )
    by_slot = {e["slot"]: e for e in events}
    for n in ("2", "3"):
        a, b = by_slot.get("E" + n), by_slot.get("M" + n)
        if n == "2" and a and b:
            require(a["common_input"] == b["common_input"], "unequal information at same parent")
    return events


def paired(old, new, qs):
    # Use template-level resampling from the existing evaluator, but protect
    # the extraction fields instead of the custody benchmark's route/count.
    planned = [(q["id"], 1) for q in qs]

    def flags(v):
        return {key: v.rows[key[0]]["passed"] for key in planned}

    stats = base._paired_by_family(flags(old), flags(new), planned, [q["source"] for q in qs], 121)
    return {
        "delta": compare(old, new, TASK.critical),
        "net_pp": stats["net_pp"],
        "groups": stats["families"],
        "interval_pp": stats["family_interval_pp"],
    }


async def validate(wire, frozen):
    qs = read("validation")
    texts = list(dict.fromkeys(s["text"] for s in frozen.values()))
    schedule = []
    for n, q in enumerate(qs):
        j = n % len(texts)
        for text in texts[j:] + texts[:j]:
            schedule.append((q["id"], text, messages(text, q["question"])))
    wire.record("schedule.json", [digest({**base.TARGET, "messages": m}) for _, _, m in schedule])
    replies = await wire.answers("V", "frozen", [m for _, _, m in schedule])
    keys = read("validation", answers=True)
    sheets = {t: {} for t in texts}
    for (i, t, _), a in zip(schedule, replies, strict=True):
        sheets[t][i] = score(a, keys[i])
    versions = {k: Version("", s["text"], sheets[s["text"]]) for k, s in frozen.items()}
    require(all(v.key == frozen[k]["hash"] for k, v in versions.items()), "frozen hash")
    return {
        "unique": len(texts),
        "sheets": {v.key: v.rows for v in versions.values()},
        "metrics": {k: measures(v.rows, keys) for k, v in versions.items()},
        "pairs": {
            a + "-" + b: paired(versions[b], versions[a], qs)
            for a, b in (
                ("B", "A"),
                ("C", "B"),
                ("D", "C"),
                ("E", "D"),
                ("E", "B"),
                ("E", "A"),
                ("D", "A"),
                ("C", "A"),
            )
        },
    }


def arm_stats(dev, receipts):
    keys = read("dev", answers=True)
    original = dev["results"][dev["versions"]["P0"]["hash"]]
    first = dev["results"][dev["versions"]["E1"]["hash"]]
    fixes = [i for i in keys if first[i]["passed"] and not original[i]["passed"]]
    out = {}
    for label, key in ARMS.items():
        sheet = dev["results"][dev["versions"][key]["hash"]]
        slots = {"P0"}
        if label != "A":
            slots.add("C1")
        if label in "CDE":
            slots.update([key[0] + "2", key[0] + "3"])
        attempts = [e for e in dev["attempts"] if e["slot"] in slots]
        used = [r for r in receipts if r["arm"] in slots]
        texts = {dev["versions"]["P0"]["text"]}
        for event in attempts:
            if "candidate" not in event:
                continue
            edit = json.loads(event["response"])
            parent = json.loads(event["messages"][1]["content"])["editable_region"]
            text = TASK.render(parent.replace(edit["find"], edit["replace"], 1))
            require(digest(text.encode()) == event["candidate"], "candidate lineage")
            texts.add(text)
        bodies = {
            digest({**base.TARGET, "messages": messages(t, q["question"])})
            for t in texts
            for q in read("dev")
        }
        alone = [
            r
            for r in receipts
            if (r["role"] == "g05_edit" and r["arm"] in slots) or r["body"] in bodies
        ]
        require(len(alone) == len(bodies) + len(attempts), "missing arm receipts")
        out[label] = {
            "metrics": measures(sheet, keys),
            "attempts": len(attempts),
            "accepted": sum(e["reason"] == "accepted" for e in attempts),
            "prior_fixed": len(fixes),
            "prior_kept": sum(sheet[i]["passed"] for i in fixes) if label != "A" else None,
            "shared_and_billed_to_branch": base.usage(used),
            "standalone": base.usage(alone),
            "elapsed_ms_sum": sum(r["elapsed_ms"] for r in alone),
        }
    return out


async def search(root, prior, verified, http=None):
    require(
        len(set(verified)) >= 2 and set(verified) <= prior["content_errors"].keys(),
        "pilot gate closed",
    )
    prior_rows = [load(p) for p in sorted((root.parent / "pilot").glob("receipt-*.json"))]
    require(digest(prior_rows) == prior["ledger"] and len(prior_rows) == 8, "invalid pilot")
    wire = Wire(root, http, prior_rows)
    wire.record("protocol.json", metadata())
    wire.record("verified.json", {"pilot": digest(prior), "ids": sorted(verified)})
    dev = await Extraction(wire).run()
    events = diagnose(dev)
    wire.record("development.json", dev)
    frozen = {k: dev["versions"][name] for k, name in ARMS.items()}
    wire.record("frozen.json", frozen)
    require(digest(load(root / "frozen.json")) == digest(frozen), "changed freeze")
    stats = arm_stats(dev, wire.rows)
    validation = await validate(wire, frozen)
    return wire.finish(
        {
            "status": "validation_complete",
            "attempts": events,
            "dev": stats,
            "validation": validation,
            "frozen_hash": digest(frozen),
            "pilot": digest(prior),
            "development_hash": digest(dev),
            "per_stage": {
                s: base.usage([r for r in wire.rows if r["stage"] == s]) for s in ("D", "V")
            },
        }
    )


async def history_check():
    # Replay the earlier shared first proposal from hash-checked local material only.
    engine = previous.Continuation(None)
    original = await engine._evaluate(engine.task.editable)
    first, _ = await engine._attempt("C1", original, original)
    paired = AblationEvolution(
        engine.task, list(engine.cases), target=None, proposer=None, max_calls=7, max_tokens=300000
    )
    paired.cache = engine.cache
    paired.history = engine.history
    editor, plain = paired._edit_request("E2", first, None)
    rich_editor, rich = paired._edit_request("M2", first, None)
    trail = rich.pop("history")
    require(
        editor == rich_editor and plain == rich and trail and "history" not in plain,
        "ablation mismatch",
    )
    return {
        "shared_hash": digest(plain),
        "visible_history": [0, len(trail)],
        "witnesses": [g["historical_ids"] for g in plain["groups"]],
        "first_correct": first.correct,
    }


def summary(result):
    if "validation" not in result:
        return result
    return {
        "status": result["status"],
        "total": result["total"],
        "seal": digest(result),
        "attempts": [[x["slot"], x["reason"]] for x in result["attempts"]],
        "dev": {k: v["metrics"]["correct"] for k, v in result["dev"].items()},
        "validation": {k: v["correct"] for k, v in result["validation"]["metrics"].items()},
    }


async def execute(args):
    config = digest(metadata())
    if args.review:
        old = await pilot(OUT / "pilot")
        if (OUT / "search").exists():
            ids = load(OUT / "search/verified.json")["ids"]
            return summary(await search(OUT / "search", old, ids))
        return summary(old)
    if not (args.pilot or args.compare):
        return {"protocol": config, "external_requests": 0, "history_check": await history_check()}
    require((args.pilot or args.compare) == config, "wrong protocol")
    require(not args.pilot or not OUT.exists(), "pilot already started")
    root = OUT / ("pilot" if args.pilot else "search")
    require(not root.exists(), "stage already started")
    if args.compare:
        old = await pilot(OUT / "pilot")
        require(
            len(set(args.verified)) >= 2 and set(args.verified) <= old["content_errors"].keys(),
            "pilot gate closed",
        )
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
        timeout=90,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        result = (
            await pilot(root, client)
            if args.pilot
            else await search(root, old, args.verified, client)
        )
    replay = await pilot(root) if args.pilot else await search(root, old, args.verified)
    require(digest(result) == digest(replay), "replay failed")
    return summary(result)


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--pilot", metavar="PROTOCOL")
    mode.add_argument("--compare", metavar="PROTOCOL")
    parser.add_argument("--verified", nargs="+", default=[])
    parser.add_argument("--confirm-275-requests-1-cny", action="store_true")
    args = parser.parse_args(argv)
    live = args.pilot is not None or args.compare is not None
    if live != args.confirm_275_requests_1_cny or bool(args.verified) != (args.compare is not None):
        parser.error("live stages need explicit caps and comparison needs verified pilot IDs")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            printout = asyncio.run(execute(args))
        print(canonical(printout))
    except Exception as exc:  # noqa: BLE001 - do not echo provider data or credentials
        raise SystemExit(str(exc) if isinstance(exc, StopSearch) else type(exc).__name__) from None


if __name__ == "__main__":
    main()
