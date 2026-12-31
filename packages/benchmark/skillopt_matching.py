"""One preregistered DeepSeek study. Each phase is single-use or fully offline."""

import argparse
import asyncio
import json
import logging
import re
import tempfile
from itertools import permutations
from pathlib import Path

import httpx

from packages.benchmark import skillopt_claims as runner
from packages.benchmark.finqa_g02_search import ENDPOINT, StopSearch
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_claims_acceptance import AcceptanceMeter, body
from packages.benchmark.skillopt_claims_deepseek import UNSAFE, ClaimsMeter
from packages.benchmark.skillopt_refund import MODEL, require, write
from packages.benchmark.three_way_match import DATA, cases, invoice_diagnostics, manifest
from packages.evaluation.graders import Grader
from packages.optimizers import SKILLOPT_VERSION, check_skillopt

OUT = runner.ROOT / "benchmark_runs" / "skillopt-matching-01"
ARCHIVE = runner.ROOT / "docs/checkpoints/2026-12-23"
MATERIALS = "b45fb0656fb46dbb0c289887ecce1bdd9ea69227ddf56bb54a3f20041ee6696b"
GRADER = Grader(kind="json")
CAPS = {"pilot": (16, 80_000), "search": (112, 600_000), "acceptance": (72, 320_000)}
POLICY = {
    "pilot": "Repeat the original on all development items once before search. Do not select by this repetition.",
    "training": "Two autonomous steps at most. No forced edits. Require strict validation gain and no lost cases or field checks.",
    "held_out": "If a candidate survives, compare each distinct evaluated text once, including rejected controls. Never reselect.",
    "primary": "Retained after step two vs retained after step one. Report retries separately from inheritance.",
    "acceptance": "Selected vs original: at least one gain, no new errors and no lost checks.",
}


ORIGINAL_SEARCH = "81561a8b5ffd26cdaafd8429680b39f89a7122025cb68e059a22f56f09a84f52"
TWO_STEPS = "9ce27677d4f161010800b97cd54f2b0bab6bf200e7bba19f52a08d3985290851"
OFFICIAL_POLICY = {
    **POLICY,
    "training": "Replay through step 1 and use its official hard gate. Continue step 2 once. Site regressions are diagnostics only.",
    "held_out": "Once each on 24 unused orders: seed, accepted first text, distinct second proposal. Never reselect.",
    "acceptance": "Report differences vs seed and first version without changing official selection.",
}


def archive(phase, official=False):
    tag = "official-" if official else ""
    return ARCHIVE / f"skillopt-matching-{tag}{phase}.json"


def seed():
    return (DATA / "baseline.txt").read_text(encoding="utf-8")


def first_step():
    """Pin the completed first step, excluding the entire old retry."""
    source = load(archive("search"))
    require(digest(source) == ORIGINAL_SEARCH, "changed historical study")
    prefix = [r for r in source["receipts"] if r["round"] < 2]
    first = source["result"]["versions"]["1"]
    require(
        len(prefix) == 71
        and prefix == source["receipts"][:71]
        and first == (ARCHIVE / "skillopt-matching-candidate1.txt").read_text(encoding="utf-8"),
        "invalid first step",
    )
    return prefix, first


def two_steps():
    """Reconstruct the accepted first and rejected second steps, never held-out results."""
    source = load(archive("search", True))
    require(digest(source) == TWO_STEPS, "changed two-step study")
    prefix, first = first_step()
    rows = source["receipts"]
    require(
        rows[: len(prefix)] == prefix
        and source["result"]["selected"] == 1
        and source["result"]["trace"]["attempts"][1]["upstream_action"] == "reject"
        and source["result"]["versions"]["2"]
        == (ARCHIVE / "skillopt-matching-official-candidate2.txt").read_text(encoding="utf-8"),
        "unexpected two-step state",
    )
    return rows, first


def extended_plan():
    prefix, _ = two_steps()
    plan = protocol("search", load(archive("pilot")), official=True)
    require(plan == load(archive("search", True))["plan"], "search protocol changed")
    sunk = sum(2 * r["input"] + 8 * r["output"] for r in prefix)
    plan.update(
        policy={
            "training": "Replay both steps in one epoch and run steps 3-6 with the same official autonomous trainer and hard selection gate.",
            "primary": "Compare best retained after step 6 with accepted step 1. Track actual parents, edits, losses and added cost.",
            "held_out": "Previous 24 orders are retired. No acceptance data in this search.",
        },
        continuation=TWO_STEPS,
        # SkillOpt shuffles the batch seeds over the full epoch. Keep the
        # original 2-step order for replay, then use the trainer's own seeds.
        replay_reflection_seeds=[1, 2],
        prefix_sha256=digest(prefix),
        replay_calls=len(prefix),
        replay_micro_cny=sunk,
        max_calls=len(prefix) + 164,
        max_micro_cny=sunk + 1_200_000,
    )
    plan["limits"].update(
        max_rounds=6, max_target_calls=224, max_optimizer_calls=50, max_tokens=840000
    )
    return plan


def protocol(phase, previous=None, *, official=False):
    require(digest(manifest()) == MATERIALS, "materials changed")
    calls, budget = CAPS[phase]
    plan = {
        "phase": phase,
        "materials": MATERIALS,
        "policy": POLICY,
        "model": MODEL,
        "endpoint": ENDPOINT,
        "version": SKILLOPT_VERSION,
        "max_calls": calls,
        "max_micro_cny": budget,
        "target_temperature": 0.0,
        "thinking": False,
        "json_output": True,
        "grader": GRADER.model_dump(),
    }
    if phase == "pilot":
        return plan
    if official:
        plan.update(official_gate=True, policy=OFFICIAL_POLICY)
        if phase == "search":
            prefix, _ = first_step()
            sunk = sum(2 * r["input"] + 8 * r["output"] for r in prefix)
            plan.update(
                original_search=ORIGINAL_SEARCH,
                prefix_sha256=digest(prefix),
                replay_calls=len(prefix),
                replay_micro_cny=sunk,
                # The transport checks the cumulative ledger including offline replay.
                max_micro_cny=sunk + 300_000,
            )
    require(previous is not None, "missing previous phase")
    plan["previous_sha256"] = digest(previous)
    if phase == "search":
        require(
            previous["plan"] == protocol("pilot") and len(previous["receipts"]) == 16,
            "pilot missing",
        )
        require(
            previous["result"]["wrong"]["original"],
            "baseline pilot perfect: no error to investigate",
        )
        return {
            **plan,
            "task_name": "三单核对 · 多轮开发验证",
            "engine": "skillopt",
            "artifact": "skill",
            "lr_control_mode": "autonomous",
            "observe_second_round": False,
            "seed": seed(),
            "goal": "提高采购三单逐行核对的准确性，保留已有正确行为，保持中文和既定输出格式。",
            "protected": [
                "仅做单据核对建议，不执行付款或写入账簿。",
                seed().split("## 输出格式\n")[1].strip(),
            ],
            "cases": cases("train") + cases("validation"),
            "limits": {
                **runner.LIMITS,
                "max_rounds": 2,
                "max_target_calls": 96,
                "max_optimizer_calls": 16,
                "max_tokens": 240000,
            },
            "temperature": 0.7,
            "generation_caps": {"target": 192, "optimizer": 4096},
            "seed_number": None,
        }
    require(phase == "acceptance" and previous["plan"]["phase"] == "search", "wrong phase")
    require(previous["plan"].get("official_gate", False) == official, "selection policy changed")
    result = previous["result"]
    require(result["selected"] is not None, "no candidate retained, keep held-out cases sealed")
    require(result["trace"]["review_protocol"] == "autonomous_patch_v2", "unexpected optimizer")
    texts = {"original": seed()}
    retained = ["original"]
    for row in previous["rounds"][1:]:
        candidate = row["candidate_id"]
        require(
            row["parent_id"] == previous["rounds"][row["round"] - 1].get("retained_id"),
            "invalid parent",
        )
        if candidate is not None and "candidate" in row:
            content = result["versions"][str(candidate)]
            if content not in texts.values():
                texts[f"round{row['round']}"] = content
        retained.append(retained[-1] if row["decision"] != "accepted" else f"round{row['round']}")
    require(texts[retained[-1]] == result["versions"][str(result["selected"])], "selection changed")
    for item in previous["receipts"]:
        if item["role"] == "target":
            q = next(c["question"] for c in previous["plan"]["cases"] if c["id"] == item["case"])
            name = "original" if item["round"] == 0 else f"round{item['round']}"
            require(
                digest(body(texts[name], q)) == item["request_sha256"],
                "target configuration changed",
            )
    return {**plan, "texts": texts, "retained": retained, "selected": retained[-1]}


def schedule(plan):
    pilot = plan["phase"] == "pilot"
    items = cases("train" if pilot else "acceptance")
    texts = {"original": seed()} if pilot else plan["texts"]
    orders = list(permutations(texts))
    jobs = [
        (c["id"], arm, body(texts[arm], c["question"]))
        for i, c in enumerate(items)
        for arm in orders[i % len(orders)]
    ]
    require(
        len(jobs) <= plan["max_calls"] and not UNSAFE.search(canonical(jobs)), "invalid schedule"
    )
    return items, jobs


def score(items, answers):
    refs = {c["id"]: c["expected_answer"] for c in items}
    good, checks = {}, {}
    for r in answers:
        name, i = r["arm"], r["case"]
        require(i in refs and (name, i) not in checks, "unexpected or repeated answer")
        good.setdefault(name, set())
        if GRADER.grade(r["content"], refs[i])[0]:
            good[name].add(i)
        checks[name, i] = GRADER.passed_checks(r["content"], refs[i])
    require(len(checks) == len(refs) * len(good) and good, "incomplete cohort")

    def compare(a, b):
        losses = {i: sorted(x) for i in refs if (x := checks[b, i] - checks[a, i])}
        new, lost = good[a] - good[b], good[b] - good[a]
        return {
            "fixed": sorted(new),
            "regressed": sorted(lost),
            "lost_checks": losses,
            "passed": bool(new) and not lost and not losses,
        }

    return {
        "correct": {k: len(v) for k, v in good.items()},
        "wrong": {k: sorted(refs.keys() - v) for k, v in good.items()},
        "changes": {f"{a}_vs_{b}": compare(a, b) for a in good for b in good if a > b},
    }


class MatchingMeter(ClaimsMeter):
    def check_scope(self, arm, role, allowed, data):
        name = super().check_scope(arm, role, allowed, data)
        if role == "optimizer":
            require(
                not any(
                    c["family"] in canonical(data)
                    for c in self.plan["cases"]
                    if c["partition"] == "validation"
                ),
                "validation order in optimization",
            )
        return name


class ContinuationMeter(MatchingMeter):
    """Reconnect to DeepSeek only after the exact archived prefix and parent are verified."""

    def __init__(self, directory, plan, *, key=None, replay=None):
        super().__init__(directory, plan, key=key, replay=replay)
        self.extended = plan.get("continuation") == TWO_STEPS
        self.prefix, self.first = two_steps() if self.extended else first_step()
        self.history_seen = {}
        require(digest(self.prefix) == plan["prefix_sha256"], "prefix changed")
        if key is not None:
            self.replay = self.prefix
        else:
            require(replay[: len(self.prefix)] == self.prefix, "first step replay mismatch")

    async def send(self, arm, role, allowed, request, send):
        if self.extended and role == "optimizer" and self.run.current_round >= 3:
            prompt = json.loads(request.content)["messages"][1]["content"]
            if "Trajectories" in prompt and "## Previous Steps in This Epoch" in prompt:
                self.history_seen.setdefault(
                    str(self.run.current_round),
                    {
                        "request": len(self.receipts) + 1,
                        "steps": re.findall(r"^### Step (\d+ — [A-Z_]+)", prompt, re.MULTILINE),
                        "rejected_edits": prompt.count(
                            "Rejected edits (score withheld → withheld)"
                        ),
                    },
                )
        if len(self.receipts) == len(self.prefix):
            prompt = json.loads(request.content)["messages"][1]["content"]
            require(
                self.receipts == self.prefix
                and self.used == self.plan["replay_micro_cny"]
                and self.run.current_round == (3 if self.extended else 2)
                and role == "optimizer"
                and self.first.strip() in prompt
                and json.loads(prompt.split("\n\n", 1)[0])["previous_rejection"] is None,
                "continuation did not inherit the accepted first text",
            )
            if self.extended:
                require(
                    "### Step 2 — REJECT" in prompt
                    and "Rejected edits (score withheld → withheld)" in prompt,
                    "missing official rejected-edit history",
                )
            if self.key is not None:
                self.replay = None
        return await super().send(arm, role, allowed, request, send)


async def conduct(directory, plan, *, key=None, replay=None):
    require((key is None) != (replay is None), "choose live or replay")
    if plan["phase"] == "search":
        check_skillopt()
        cls = ContinuationMeter if plan.get("official_gate") else MatchingMeter
        meter = cls(directory, plan, key=key, replay=replay)
        record = await runner.run_trial(plan, meter)
        if plan.get("official_gate"):
            steps = record["result"]["trace"]["attempts"]
            require(
                2 <= len(steps) <= plan["limits"]["max_rounds"]
                and steps[0]["upstream_action"] == "accept_new_best"
                and steps[0]["decision"] == "accepted"
                and steps[1]["parent_candidate_id"] == 1
                and "feedback_received" not in steps[1]
                and record["result"]["versions"]["1"] == meter.first,
                "official inheritance mismatch",
            )
            record["new_calls"] = len(meter.receipts) - plan["replay_calls"]
            record["new_micro_cny"] = meter.used - plan["replay_micro_cny"]
            if meter.extended:
                require(
                    len(steps) >= 3
                    and steps[1]["upstream_action"] == "reject"
                    and steps[2]["parent_candidate_id"] == 1,
                    "first text not retained after rejection",
                )
                record["history_seen"] = meter.history_seen
        require(
            record["result"]["trace"]["review_protocol"] == "autonomous_patch_v2",
            "wrong controller",
        )
    else:
        items, jobs = schedule(plan)
        ledger = [[i, a, digest(p)] for i, a, p in jobs]
        meter = AcceptanceMeter(directory, ledger, replay)
        meter.per_arm = {"target": len(items)}
        meter.limit_calls = len(jobs)
        meter.limit_micro_cny = plan["max_micro_cny"]
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + key} if key else {},
            timeout=httpx.Timeout(180, connect=15),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            for ident, arm, payload in jobs:
                req = client.build_request("POST", ENDPOINT, json=payload)
                await meter.send(arm, "target", ident, req, client.send)
                meter.receipts[-1].update(case=ident, arm=arm)
        result = score(items, meter.receipts)
        if plan["phase"] == "acceptance":
            selected = plan["selected"]
            if plan.get("official_gate"):
                result["frozen"] = selected
            else:
                result["deliver"] = (
                    selected
                    if result["changes"][f"{selected}_vs_original"]["passed"]
                    else "original"
                )
        record = {"plan": plan, "schedule": ledger, "receipts": meter.receipts, "result": result}
    require(len(meter.receipts) == meter.calls.total() <= plan["max_calls"], "invalid call count")
    record["peak_uncached_micro_cny"] = meter.used
    return record


async def review(record, plan):
    require(record["plan"] == plan, "plan mismatch")
    with tempfile.TemporaryDirectory() as tmp:
        recovered = await conduct(Path(tmp), plan, replay=record["receipts"])
    require(digest(recovered) == digest(record), "replay mismatch")


async def prepare(phase, *, official=False):
    previous = None
    for name in CAPS:
        plan = protocol(name, previous, official=official)
        if phase == name:
            return plan
        previous = load(archive(name, official and name != "pilot"))
        await review(previous, plan)
    raise ValueError(phase)


def diagnostics(record):
    """Summarize complete, already scored work only, without changing the archived run."""
    reports = {}
    for split in ("train", "validation"):
        ids = {c["id"] for c in record["plan"]["cases"] if c["partition"] == split}
        reports[split] = {}
        for row in record["rounds"]:
            if row["round"] and "candidate" not in row:
                continue
            answers = {}
            for r in record["receipts"]:
                if r["round"] == row["round"] and r["case"] in ids:
                    try:
                        answers[r["case"]] = json.loads(r["content"])
                    except json.JSONDecodeError:
                        answers[r["case"]] = None
            reports[split][row["round"]] = invoice_diagnostics(split, answers)
    return reports


async def main(args):
    require(not (args.official and args.phase == "pilot"), "use existing pilot")
    extended = args.phase == "extend"
    if extended:
        require(args.official, "extension requires --official")
    plan = extended_plan() if extended else await prepare(args.phase, official=args.official)
    path = archive(args.phase, args.official)
    out = OUT / ("official-" + args.phase if args.official else args.phase)
    if args.review:
        record = load(path)
    elif args.live:
        if args.phase == "acceptance":
            require(
                not any(
                    archive("acceptance", b).exists() or (OUT / n).exists()
                    for b, n in [(False, "acceptance"), (True, "official-acceptance")]
                ),
                "held-out cases already attempted",
            )
        require(
            args.live == digest(plan) and not path.exists() and not out.exists(),
            "unexpected plan or already attempted",
        )
        from dotenv import dotenv_values

        key = (
            dotenv_values(runner.ROOT / ".env", interpolate=False).get(
                "LOOPFORGE_GEPA_MODEL_API_KEY"
            )
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing DeepSeek key",
        )
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(out / "plan.json", plan)
        record = await conduct(out, plan, key=key)
        require(
            key not in canonical(record) and not UNSAFE.search(canonical(record)), "unsafe archive"
        )
        write(out / "result.json", record)
    else:
        print(
            "Offline plan",
            args.phase,
            digest(plan),
            plan["max_calls"] - plan.get("replay_calls", 0),
            (plan["max_micro_cny"] - plan.get("replay_micro_cny", 0)) / 1e6,
            "CNY",
        )
        return
    await review(record, plan)
    if args.live:
        path.parent.mkdir(exist_ok=True, parents=True)
        write(path, record)
        if plan["phase"] == "search":
            for i, v in record["result"]["versions"].items():
                if args.official and (i == "1" or (extended and i == "2")):
                    continue
                tag = "official-" if args.official else ""
                with path.with_name(f"skillopt-matching-{tag}candidate{i}.txt").open(
                    "x", encoding="utf-8"
                ) as f:
                    f.write(v)
    print(
        "Verified",
        digest(record),
        len(record["receipts"]) - plan.get("replay_calls", 0),
        (record["peak_uncached_micro_cny"] - plan.get("replay_micro_cny", 0)) / 1e6,
        "CNY",
    )
    if plan["phase"] == "search":
        print(canonical(record["rounds"]))
        print(record["result"]["stop"])
        if args.review:
            print(canonical(diagnostics(record)))
    else:
        print(canonical(record["result"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("phase", choices=[*CAPS, "extend"])
    parser.add_argument(
        "--official", action="store_true", help="Inherit step one using SkillOpt's gate"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", metavar="PLAN_SHA256")
    mode.add_argument("--review", action="store_true")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main(parser.parse_args()))
    except StopSearch as exc:
        raise SystemExit(str(exc)) from None
