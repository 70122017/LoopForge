"""One-shot three-way claims evaluation. Only the frozen Skill and question go out."""

import argparse
import asyncio
import json
import logging
import tempfile
from itertools import permutations
from pathlib import Path
from typing import ClassVar

import httpx

from packages.benchmark import skillopt_claims_deepseek as search
from packages.benchmark.finqa_g02_search import ENDPOINT, StopSearch
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import MODEL, RefundMeter, require, write
from packages.evaluation.graders import Grader

ROOT = search.claims.ROOT
DATA = search.claims.DATA / "acceptance_01.json"
OUT = ROOT / "benchmark_runs/skillopt-claims-acceptance-01"
ARCHIVE = search.RESUMED.with_name("skillopt-claims-acceptance.json")
SOURCE = "396b4060a3cda2e6faf162ccd56332c94f9050bdbe1c9b7c3c35f2d06ff148c3"
DATA_HASH = "1fb8b0a6d5fada5c29f3269db6ea8993e46ed0a01e02829bb7048ad6e4a3d9fb"
NEW_SOURCE = "735cb166a8ccc1c829f01c6acf32719be3f8c7acf1acefb8128a374a7f123212"
NEW_DATA_HASH = "52d28a120ebcd5e08e871578582691073d475c22946f8e83111dd7796b1ce415"
NEW_DATA = DATA.with_name("acceptance_02.json")
NEW_OUT = OUT.with_name("skillopt-claims-acceptance-02")
NEW_ARCHIVE = ARCHIVE.with_name("skillopt-claims-autonomous-acceptance.json")
ARMS = ("original", "round1", "round2")
SIZE = 48
GRADER = Grader(kind="json")


def body(skill, question):
    return {
        "model": MODEL,
        "temperature": 0.0,
        "max_tokens": 192,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": skill}, {"role": "user", "content": question}],
    }


def prepare(*, autonomous=False):
    source = NEW_SOURCE if autonomous else SOURCE
    data_hash = NEW_DATA_HASH if autonomous else DATA_HASH
    meter = NewAcceptanceMeter if autonomous else AcceptanceMeter
    saved = load(search.AUTONOMOUS if autonomous else search.RESUMED)
    prefix = "autonomous" if autonomous else "deepseek"
    require(digest(saved) == source, "changed development record")
    texts = dict(
        zip(
            ARMS,
            [saved["plan"]["seed"], *[saved["result"]["versions"][k] for k in ("1", "2")]],
            strict=True,
        )
    )
    for arm, text in texts.items():
        path = (
            search.claims.DATA / "baseline.txt"
            if arm == "original"
            else search.RESUMED.with_name(f"skillopt-claims-{prefix}-{arm}.txt")
        )
        require(path.read_text(encoding="utf-8") == text, "changed frozen text")
    # Match the exact request format used for all three prior versions.
    prior = {c["id"]: c["question"] for c in saved["plan"]["cases"]}
    for item in saved["receipts"]:
        if item["role"] == "target":
            req = body(texts[ARMS[item["round"]]], prior[item["case"]])
            require(digest(req) == item["request_sha256"], "changed model settings")
    used = {c["family"] for c in saved["plan"]["cases"]}
    questions = set(prior.values())
    for partition in ("dev", "validation"):
        for old in load(search.claims.DATA.parent / "g05_claims" / f"{partition}.json"):
            used.add(old[0])
            questions.add(old[2])
    if autonomous:
        for old in load(DATA):
            used.add(old[0])
            questions.add(old[1])
    rows = load(NEW_DATA if autonomous else DATA)
    require(
        len(rows) == meter.per_arm["target"] and digest(rows) == data_hash, "changed acceptance set"
    )
    cases, jobs = {}, []
    orders = tuple(permutations(ARMS))
    for i, (family, question, route, amount, urgent, notify) in enumerate(rows):
        require(family not in used and question not in questions, "reused case or family")
        used.add(family)
        questions.add(question)
        ident = f"H{i + 1:02}"
        group = ("pending" if notify else "received") if route == "supply" else "other"
        cases[ident] = {
            "family": family,
            "group": group,
            "expected": canonical(
                {"route": route, "amount": amount, "urgent": urgent, "notify": notify}
            ),
        }
        for arm in orders[i % len(orders)]:
            jobs.append((ident, arm, body(texts[arm], question)))
    # Interleave groups, keeping three stateless calls for a case adjacent.
    jobs.sort(key=lambda job: digest(job[0]))
    plan = {
        "source": source,
        "data": data_hash,
        "model": MODEL,
        "endpoint": ENDPOINT,
        "settings": {k: v for k, v in jobs[0][2].items() if k != "messages"},
        "texts": {k: digest(v.encode()) for k, v in texts.items()},
        "schedule": [[i, arm, digest(req)] for i, arm, req in jobs],
        "primary": "round2 vs round1",
        "grader": GRADER.model_dump(),
        "pass": "At least one more correct, no new errors or lost checks.",
        "max_calls": meter.limit_calls,
        "max_micro_cny": meter.limit_micro_cny,
    }
    if autonomous:
        plan["retained_before_test"] = "round1"
        require(
            saved["result"]["selected"] == 1 and saved["rounds"][2]["parent_id"] == 1,
            "unexpected parent or selection",
        )
        plan["purpose"] = "Compare all three frozen texts once. Never reselect using these cases."
    require(not search.UNSAFE.search(canonical(jobs)), "unexpected material")
    return plan, cases, jobs


class AcceptanceMeter(RefundMeter):
    limit_calls = SIZE * len(ARMS)
    limit_micro_cny = 500_000
    per_arm: ClassVar[dict[str, int]] = {"target": SIZE}

    def __init__(self, directory, schedule, replay=None):
        super().__init__(directory, replay)
        self.schedule = schedule

    def check_scope(self, arm, role, allowed, data):
        index = self.calls.total()
        require(role == "target" and index < len(self.schedule), "only frozen answers allowed")
        require(self.schedule[index] == [allowed, arm, digest(data)], "off-schedule request")
        return arm


class NewAcceptanceMeter(AcceptanceMeter):
    limit_calls = 24 * len(ARMS)
    limit_micro_cny = 200_000
    per_arm: ClassVar[dict[str, int]] = {"target": 24}


def score(cases, receipts):
    require(len(receipts) == len(cases) * len(ARMS), "incomplete cohort")
    correct = {arm: set() for arm in ARMS}
    checks = {}
    for row in receipts:
        ident, arm = row["case"], row["arm"]
        require((ident, arm) not in checks, "duplicate answer")
        expected = cases[ident]["expected"]
        answer = row["content"]
        if GRADER.grade(answer, expected)[0]:
            correct[arm].add(ident)
        checks[ident, arm] = GRADER.passed_checks(answer, expected)

    def compare(new, old):
        fixed = sorted(correct[new] - correct[old])
        regressions = sorted(correct[old] - correct[new])
        losses = {i: sorted(lost) for i in cases if (lost := checks[i, old] - checks[i, new])}
        return {
            "fixed": fixed,
            "regressed": regressions,
            "lost_checks": losses,
            "passed": bool(fixed) and not regressions and not losses,
        }

    return {
        "correct": {a: len(correct[a]) for a in ARMS},
        "groups": {
            g: {a: sum(cases[i]["group"] == g for i in correct[a]) for a in ARMS}
            for g in ("received", "pending", "other")
        },
        "remaining": {a: sorted(cases.keys() - correct[a]) for a in ARMS},
        "round2_vs_round1": compare("round2", "round1"),
        "round1_vs_original": compare("round1", "original"),
        "round2_vs_original": compare("round2", "original"),
        "usage": {
            a: {
                k: sum(r[k] for r in receipts if r["arm"] == a)
                for k in ("input", "output", "cached", "elapsed_ms")
            }
            for a in ARMS
        },
    }


async def conduct(directory, frozen, *, key=None, replay=None):
    require((key is None) != (replay is None), "choose live or replay")
    autonomous = frozen["source"] == NEW_SOURCE
    plan, cases, jobs = prepare(autonomous=autonomous)
    require(plan == frozen, "changed plan before dispatch")
    meter_class = NewAcceptanceMeter if autonomous else AcceptanceMeter
    meter = meter_class(directory, plan["schedule"], replay)
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key} if key else {},
        timeout=httpx.Timeout(180, connect=15),
        trust_env=False,
        follow_redirects=False,
    ) as http:
        for ident, arm, payload in jobs:
            request = http.build_request("POST", ENDPOINT, json=payload)
            await meter.send(arm, "target", ident, request, http.send)
            meter.receipts[-1].update(case=ident, arm=arm)
    # No scores or labels are consulted by the dispatch loop.
    return {
        "plan": plan,
        "receipts": meter.receipts,
        "result": score(cases, meter.receipts),
        "peak_uncached_micro_cny": meter.used,
    }


async def review(record):
    require(
        prepare(autonomous=record["plan"]["source"] == NEW_SOURCE)[0] == record["plan"],
        "plan mismatch",
    )
    with tempfile.TemporaryDirectory() as tmp:
        recovered = await conduct(Path(tmp), record["plan"], replay=record["receipts"])
    require(digest(record) == digest(recovered), "offline replay mismatch")
    return recovered["result"]


async def main(args):
    archive, out = (NEW_ARCHIVE, NEW_OUT) if args.autonomous else (ARCHIVE, OUT)
    plan, _, _ = prepare(autonomous=args.autonomous)
    if args.review:
        record = load(archive)
    elif args.live:
        require(
            args.live == digest(plan) and not out.exists() and not archive.exists(),
            "incorrect plan or already attempted",
        )
        from dotenv import dotenv_values

        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project key",
        )
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(out / "plan.json", plan)
        record = await conduct(out, plan, key=key)
        require(
            record["plan"] == plan
            and key not in canonical(record)
            and not search.UNSAFE.search(canonical(record)),
            "changed plan or unsafe record",
        )
        write(out / "result.json", record)
    else:
        print(
            "Offline preview",
            digest(plan),
            plan["max_calls"],
            "requests",
            plan["max_micro_cny"] / 1e6,
            "CNY",
        )
        return
    print("Verifying receipts offline", flush=True)
    result = await review(record)
    if args.live:
        write(archive, record)
    print(json.dumps(result, ensure_ascii=False))
    print("Peak uncached CNY", record["peak_uncached_micro_cny"] / 1e6)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--autonomous", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--live", metavar="PLAN_SHA256")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main(parser.parse_args()))
    except StopSearch as exc:
        raise SystemExit(str(exc)) from None
