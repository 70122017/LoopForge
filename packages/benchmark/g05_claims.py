"""One controlled G05a rule deletion study. Offline preview unless a stage is explicit."""

import argparse
import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout

import httpx

from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.minutes_pilot import EXAMPLES, MODEL, ROOT
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_evolution import (
    EDITOR,
    DevCase,
    Evolution,
    Task,
    Version,
    compare,
    grade,
)

# Imports of the shared audit helpers may announce the local database fallback.
with redirect_stdout(sys.stderr):
    from packages.benchmark.finqa_g02_search import ENDPOINT, Meter, StopSearch
    from packages.optimizers.acceptance import _paired_by_family

MATERIALS = EXAMPLES / "g05_claims"
OUT = ROOT / "benchmark_runs/g05a-claims-01"
RECHECK = ROOT / "benchmark_runs/g05a-claims-recheck-01"
# Original development run, sealed before fixing overly strict multi-group citations.
FIRST_SEAL = "ed0b4794dec309b43e42b855ca3678a499ddfe6d08511d881998e83025f55db1"
# Exact no-change development archive before the optional edit-request hook. Read only.
RECHECK_SEAL = "8dcc31dd8142ac388835ed4366be72100cbd4638fd359b7914fda8cc0fafd479"
RECHECK_ENGINE = "105af337d0610d4da7a3c469fe8ac6a430cf7f93dffc01a5bacfa8d75a0e29fc"
HASHES = {
    "dev": "b7feca0499ed344cc96c1a91c862342219961223d4d1f9c1bcfa578e2d2d27c6",
    "validation": "a0d9697c967e3bdad980f7381b75236592f92f8ae46fc50ea97133882ef2895d",
    "holdout": "14ced81873139eb23c61a0ae50e8516c53f6baca052148bd5649cb4fce4d72cd",
    "skill.md": "1e13eb426f2064cf1913668949c24786d1487570fc5c674d0f3470d31111f754",
    "reference.md": "0e78183a2bc2f9a695ee8747c0432d7cc1ad0dfbb1c1c266c9effdc06d4c3e5f",
}
LIMITS = {"search": 137, "acceptance": 120}
TARGET = {
    "model": MODEL,
    "thinking": {"type": "disabled"},
    "temperature": 0,
    "max_tokens": 192,
    "response_format": {"type": "json_object"},
}
EDIT = {**TARGET, "temperature": 0.5, "max_tokens": 1536}
ARMS = ("P0", "E1", "R3", "E3")
ROUTES = ("ready", "supply", "review", "archive")


def require(ok, reason):
    if not ok:
        raise StopSearch(reason)


def save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        stream.write(canonical(data) + "\n")


def material(name):
    content = (MATERIALS / name).read_bytes()
    require(digest(content) == HASHES[name], "instruction changed")
    return content.decode()


def task():
    lines = material("skill.md").splitlines(keepends=True)
    return Task(
        prefix="".join(lines[:-2]),
        editable=lines[-2].rstrip(),
        suffix="\n" + lines[-1],
        critical=("route", "amount"),
        contract="改进虚构报销单分派，固定去向枚举和金额字段。以核准结果为依据。",
        allowed_literals=ROUTES,
        max_chars=360,
    )


def split(name):
    rows = load(MATERIALS / f"{name}.json")
    require(digest(rows) == HASHES[name], "question set changed")
    return rows


def development():
    return [
        DevCase(
            partition="dev",
            ident=f"D{i:02}",
            family=source,
            question=q,
            condition=kind,
            expected={"route": route, "amount": amount},
        )
        for i, (source, kind, q, route, amount) in enumerate(split("dev"), 1)
    ]


def settings():
    return {
        "protocol": "g05a-claims-v1",
        "target": TARGET,
        "edit": EDIT,
        "materials": HASHES,
        "task": task().model_dump(mode="json"),
        "editor_hash": digest(EDITOR),
        "caps": LIMITS,
        "micro_cny_per_stage": 1_000_000,
        "engine": digest((ROOT / "packages/optimizers/instruction_evolution.py").read_bytes()),
    }


def preview():
    rows = [r for part in ("dev", "validation", "holdout") for r in split(part)]
    require(
        len(rows) == len({r[0] for r in rows}) == len({r[2] for r in rows}) == 48,
        "duplicate questions or sources",
    )
    require(
        all(x in ROUTES and type(y) is int and str(y) in q for _, _, q, x, y in rows),
        "invalid key or amount",
    )
    full = material("reference.md").strip().split("。")
    require(
        task().render(task().editable) == material("skill.md")
        and len(full) == 5
        and task().editable == "。".join(full[:1] + full[3:]),
        "reference should add only two clauses",
    )
    return {
        "settings_sha256": digest(settings()),
        "split": [12, 12, 24],
        "calls": LIMITS,
        "external_requests": 0,
        "max_cny_per_stage": 1,
    }


class StudyMeter(Meter):
    limit_micro_cny = 1_000_000

    def __init__(self, directory, stage):
        super().__init__(directory)
        self.limit_calls = LIMITS[stage]
        self.per_arm = {
            "target": 132 if stage == "search" else 120,
            "optimizer": 5 if stage == "search" else 0,
        }

    def check_scope(self, arm, role, allowed, data):
        require(allowed == digest(data), "unexpected request body")
        return arm


class Channel:
    """Development only, or an exact, precommitted fixed-version schedule."""

    def __init__(self, http, meter, arm, *, dev=(), schedule=()):
        self.http, self.meter, self.arm = http, meter, arm
        self.dev = tuple(dev)
        self.schedule = tuple(schedule)
        self.sent = 0

    async def chat(self, messages, *, tag, max_retries):
        require(tag in ("g05_edit", "g05_answer") and max_retries == 1, "unexpected operation")
        edit = tag == "g05_edit"
        body = {**(EDIT if edit else TARGET), "messages": messages}
        if self.dev:
            require(self.arm == "D" and not self.schedule, "invalid development stage")
            prompt, question = [m["content"] for m in messages]
            if edit:
                data = json.loads(question)
                require(
                    prompt == EDITOR
                    and [(r["id"], r["question"], r["expected"]) for r in data["cases"]]
                    == [(c.ident, c.question, c.expected) for c in self.dev],
                    "unexpected feedback",
                )
            else:
                require(question in {c.question for c in self.dev}, "non-development question")
        else:
            require(
                not edit
                and self.sent < len(self.schedule)
                and self.schedule[self.sent] == digest(body),
                "frozen schedule changed",
            )
        request = self.http.build_request("POST", ENDPOINT, json=body)
        response = await self.meter.send(
            self.arm, "optimizer" if edit else "target", digest(body), request, self.http.send
        )
        result = response.json()
        require(result.get("model") == MODEL, "unexpected model")
        usage = result["usage"]
        self.sent += 1
        return LLMResponse(
            result["choices"][0]["message"]["content"],
            LLMUsage(usage["prompt_tokens"], usage["completion_tokens"], MODEL),
        )


def messages(text, question):
    return [{"role": "system", "content": text}, {"role": "user", "content": question}]


async def evaluate(http, meter, arm, texts, rows):
    """Alternate arm order within each case. Never send keys, IDs or family names."""
    unique = list(dict.fromkeys(texts.values()))
    jobs = [
        (i, t, messages(t, r[2]))
        for i, r in enumerate(rows)
        for t in (unique[i % len(unique) :] + unique[: i % len(unique)])
    ]
    schedule = [digest({**TARGET, "messages": msg}) for _, _, msg in jobs]
    save(meter.directory / f"{arm}-schedule.json", schedule)
    client = Channel(http, meter, arm, schedule=schedule)
    outputs = {t: {} for t in unique}
    for i, t, msg in jobs:
        raw = await client.chat(msg, tag="g05_answer", max_retries=1)
        outputs[t][f"{arm}{i + 1:02}"] = grade(
            raw.content, {"route": rows[i][3], "amount": rows[i][4]}
        )
    require(client.sent == len(schedule), "incomplete schedule")
    return {k: Version("", t, outputs[t]) for k, t in texts.items()}


def compare_set(versions, rows):
    base = versions["P0"]
    scored = {k: {(i, 1): v["passed"] for i, v in ver.rows.items()} for k, ver in versions.items()}
    planned = list(scored["P0"])
    require(
        all(len(s) == len(rows) and list(s) == planned for s in scored.values()), "missing answer"
    )
    pairs = {}
    for new, old in [
        ("E3", "R3"),
        ("E3", "E1"),
        ("E3", "P0"),
        ("R3", "P0"),
        ("E1", "P0"),
        ("H", "P0"),
        ("E3", "H"),
    ]:
        if new in versions and old in versions:
            pairs[new + "-" + old] = _paired_by_family(
                scored[old], scored[new], planned, [r[0] for r in rows], 13
            )
    delta = {k: compare(base, v, task().critical) for k, v in versions.items()}
    summary = {
        "correct": {k: v.correct for k, v in versions.items()},
        "size": len(rows),
        "pairs": pairs,
        "vs_original": delta,
    }
    if "H" in versions and "E3" in versions:
        h, e = set(delta["H"]["fixed"]), set(delta["E3"]["fixed"])
        summary["reference_recovery"] = {
            "available": len(h),
            "recovered": len(e & h),
            "extra": sorted(e - h),
            "ratio": len(e & h) / len(h) if h else None,
        }
    return summary


def ledger(directory, stage):
    from packages.benchmark.finqa_g02_audit import read_receipts, usage

    rows = read_receipts(
        directory,
        arms=("D", "H", "V") if stage == "search" else ("T",),
        max_calls=LIMITS[stage],
        money=1_000_000,
    )
    for arm in ("H", "V", "T"):
        schedule = directory / f"{arm}-schedule.json"
        actual = [r["request_sha256"] for r in rows if r["arm"] == arm]
        require((load(schedule) if schedule.exists() else []) == actual, "schedule mismatch")
    counts = {a: sum(r["arm"] == a for r in rows) for a in ("D", "H", "V", "T")}
    return {
        **usage(rows),
        "arms": counts,
        "edits": sum(r["role"] == "optimizer" for r in rows),
        "sha256": digest(rows),
    }


def previous_search():
    original = review(OUT)
    require(
        digest(original) == FIRST_SEAL
        and original["status"] == "no_change"
        and original["usage"]["requests"] == 29,
        "unexpected first run",
    )
    return original


class ReplayEditor:
    """Only a slot whose input changed can require another model call."""

    def __init__(self, client, original):
        self.client = client
        self.original = {a["slot"]: a for a in original["attempts"]}
        self.receipts = original["receipts"]
        self.replayed = []

    async def chat(self, messages, *, tag, max_retries):
        slot = self.history[-1]["slot"]
        old = self.original[slot]
        if messages != old["messages"]:
            require(slot == "E3" and tag == "g05_edit", "unexpected change to search inputs")
            return await self.client.chat(messages, tag=tag, max_retries=max_retries)
        row = self.receipts[old["receipt_start"]]
        require(
            row["request_hash"] == digest(messages)
            and row["response_hash"] == digest(old["response"]),
            "replay mismatch",
        )
        self.replayed.append(slot)
        return LLMResponse(
            old["response"], LLMUsage(row["input_tokens"], row["output_tokens"], MODEL)
        )


async def search(http, root, *, recheck=False):
    previous = previous_search() if recheck else None
    root.mkdir(mode=0o700, exist_ok=False)
    directory = root / "search"
    directory.mkdir(mode=0o700)
    save(root / "settings.json", settings())
    meter = StudyMeter(directory, "search")
    original = task()
    dev = development()
    client = Channel(http, meter, "D", dev=dev)
    evolution = Evolution(
        original, dev, proposer=client, target=client, max_calls=77, max_tokens=400000
    )
    replay = None
    if previous:
        # First attempt was sealed and charged. Never reset that allocation.
        meter.limit_calls = LIMITS["search"] - previous["usage"]["requests"]
        meter.limit_micro_cny -= round(previous["usage"]["peak_uncached_cny"] * 1_000_000)
        meter.per_arm = {"optimizer": 1, "target": 84}
        old = load(OUT / "search/evolution.json")
        require(
            old["versions"]["P0"]["text"] == original.render(original.editable), "changed original"
        )
        baseline = old["results"][old["versions"]["P0"]["hash"]]
        evolution.cache[original.editable] = Version(
            original.editable, old["versions"]["P0"]["text"], baseline
        )
        replay = ReplayEditor(client, old)
        replay.history = evolution.history
        evolution.proposer = replay
    try:
        report = await evolution.run()
    except Exception:
        save(
            directory / "interrupted.json",
            {"attempts": evolution.history, "receipts": evolution.receipts},
        )
        raise
    save(directory / "evolution.json", report)
    texts = {name: report["versions"][name]["text"] for name in ARMS}
    # No isolated reference or validation data is loaded until the search has terminated.
    save(directory / "candidates.json", texts)
    texts["H"] = original.render(material("reference.md").strip())
    p0 = report["results"][report["versions"]["P0"]["hash"]]
    if previous:
        ref_rows = load(OUT / "search/reference.json")
        ref = Version("", texts["H"], ref_rows)
    else:
        reference = await evaluate(http, meter, "H", {"H": texts["H"]}, split("dev"))
        ref = reference["H"]
        ref_rows = dict(zip(p0, ref.rows.values(), strict=True))
    dev_delta = compare(
        Version("", texts["P0"], p0), Version("", texts["H"], ref_rows), original.critical
    )
    if previous:
        require(
            dev_delta == previous["reference_dev"] and ref.correct == previous["dev_correct"]["H"],
            "reference mismatch",
        )
    save(directory / "reference.json", ref_rows)
    distinct = {k: v for k, v in texts.items() if k in ARMS}
    val = None
    status = "no_change"
    if len(set(distinct.values())) > 1:
        rows = split("validation")
        versions = await evaluate(http, meter, "V", distinct, rows)
        save(directory / "validation.json", {k: v.rows for k, v in versions.items()})
        val = compare_set(versions, rows)
        safe = [
            k
            for k, t in distinct.items()
            if t != texts["P0"] and not val["vs_original"][k]["critical_losses"]
        ]
        status = "pending_acceptance" if safe else "all_changed_regressed"
    usage = ledger(directory, "search")
    require(
        usage["arms"]["D"] == report["calls"] - (len(replay.replayed) if replay else 0)
        and usage["arms"]["H"] == (0 if previous else 12)
        and usage["arms"]["V"] == (12 * len(set(distinct.values())) if val else 0),
        "search accounting mismatch",
    )
    result = {
        "settings": digest(settings()),
        "status": status,
        "versions": texts,
        "outcome": report["outcome"],
        "usage": usage,
        "validation": val,
        "search_sha256": digest(report),
        "reference_dev": dev_delta,
        "reference_eligible": len(dev_delta["fixed"]) >= 2 and not dev_delta["critical_losses"],
        "dev_correct": {
            **{k: v["correct"] for k, v in report["versions"].items()},
            "H": ref.correct,
        },
        "attempts": [
            {k: v for k, v in a.items() if k not in ("messages", "response")}
            for a in report["attempts"]
        ],
        "acceptance_requests": 24 * len(set(texts.values()))
        if status == "pending_acceptance"
        else 0,
    }
    if previous:
        result["recheck"] = {
            "original_seal": FIRST_SEAL,
            "previous_usage": previous["usage"],
            "replayed_slots": replay.replayed,
            "cached_baselines": ["P0", "H"],
        }
        require(
            usage["requests"] + previous["usage"]["requests"] <= 137
            and usage["peak_uncached_cny"] + previous["usage"]["peak_uncached_cny"] <= 1,
            "combined development budget exceeded",
        )
    save(root / "frozen.json", result)
    save(root / "seal.json", {"sha256": digest(result)})
    return result


def review(root):
    result = load(root / "frozen.json")
    seal = digest(result)
    expected = settings()
    if seal == RECHECK_SEAL:
        expected["engine"] = RECHECK_ENGINE
    require(
        load(root / "seal.json") == {"sha256": seal}
        and result["settings"] == digest(load(root / "settings.json"))
        and (seal == FIRST_SEAL or result["settings"] == digest(expected))
        and result["search_sha256"] == digest(load(root / "search/evolution.json"))
        and result["usage"] == ledger(root / "search", "search")
        and set(result["versions"]) == {*ARMS, "H"},
        "frozen study changed",
    )
    return result


async def accept(http, root, seal):
    frozen = review(root)
    require(seal == digest(frozen) and frozen["status"] == "pending_acceptance", "release blocked")
    directory = root / "acceptance"
    directory.mkdir(mode=0o700, exist_ok=False)
    rows = split("holdout")
    meter = StudyMeter(directory, "acceptance")
    versions = await evaluate(http, meter, "T", frozen["versions"], rows)
    outputs = {k: v.rows for k, v in versions.items()}
    save(directory / "answers.json", outputs)
    usage = ledger(directory, "acceptance")
    require(
        usage["requests"] == frozen["acceptance_requests"] and not usage["edits"], "usage mismatch"
    )
    result = {
        "freeze_sha256": seal,
        "usage": usage,
        "answers_sha256": digest(outputs),
        **compare_set(versions, rows),
    }
    save(directory / "result.json", result)
    return result


def public(root):
    frozen = review(root)
    out = {"freeze_sha256": digest(frozen), **frozen}
    directory = root / "acceptance"
    if directory.exists():
        result = load(directory / "result.json")
        saved = load(directory / "answers.json")
        versions = {k: Version("", t, saved[k]) for k, t in frozen["versions"].items()}
        require(
            result["freeze_sha256"] == digest(frozen)
            and digest(saved) == result["answers_sha256"]
            and ledger(directory, "acceptance") == result["usage"]
            and all(result[k] == v for k, v in compare_set(versions, split("holdout")).items()),
            "acceptance changed",
        )
        out["acceptance"] = result
    return out


async def execute(args):
    root = RECHECK if args.recheck_dev or RECHECK.exists() else OUT
    if args.review:
        return public(root)
    if not (args.live_search or args.recheck_dev or args.release_once):
        return preview()
    if args.live_search or args.recheck_dev:
        if args.recheck_dev:
            previous_search()
        require(not root.exists(), "study already started")
    else:
        frozen = review(root)
        require(
            digest(frozen) == args.release_once
            and frozen["status"] == "pending_acceptance"
            and not (root / "acceptance").exists(),
            "release blocked",
        )
    from dotenv import dotenv_values

    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-your-", "sk-proj-")),
        "missing project credential",
    )
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key},
        timeout=httpx.Timeout(60, connect=12),
        follow_redirects=False,
        trust_env=False,
    ) as http:
        if args.live_search or args.recheck_dev:
            saved = await search(http, root, recheck=args.recheck_dev)
            return {"freeze_sha256": digest(saved), **saved}
        return await accept(http, root, args.release_once)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--review", action="store_true")
    modes.add_argument("--recheck-dev", action="store_true")
    modes.add_argument("--live-search", action="store_true")
    modes.add_argument("--release-once", metavar="FREEZE_SHA256")
    parser.add_argument("--confirm-137-requests-1-cny", action="store_true")
    parser.add_argument("--confirm-120-requests-1-cny", action="store_true")
    args = parser.parse_args(argv)
    if (
        (args.live_search or args.recheck_dev) != args.confirm_137_requests_1_cny
        or bool(args.release_once) != args.confirm_120_requests_1_cny
        or args.release_once == ""
    ):
        parser.error("Each live stage requires its own exact confirmation")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            out = asyncio.run(execute(args))
        print(canonical(out))
    except Exception as exc:  # noqa: BLE001 - never dump credentials or response bodies
        cause = exc
        while cause.__cause__:
            cause = cause.__cause__
        detail = str(cause) if isinstance(cause, StopSearch) else type(cause).__name__
        raise SystemExit(f"G05a stopped: {detail}") from None


if __name__ == "__main__":
    main()
