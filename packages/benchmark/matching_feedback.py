"""Single-use, isolated 2x2 ablation on the same accepted SkillOpt text and outputs."""

import argparse
import asyncio
import json
import logging
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import skillopt_matching as m
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import require, write
from packages.benchmark.three_way_match import DATA, oracle, render
from packages.optimizers import skillopt_bridge

OUT = m.OUT.with_name("matching-feedback-01")
ARCHIVE = m.ARCHIVE / "matching-feedback.json"
ARMS = {"A": [], "B": ["history"], "C": ["contrast"], "D": ["history", "contrast"]}
PILOT = DATA.parent / "matching_graph_pilot"
HISTORY = "2948d10b638c46925960f2934d95998d4068984c500e8b0aff9ef976ee3652a3"


def partitions():
    dev = load(PILOT / "train.json")
    original = load(DATA / "train.json")
    # Only one input changes per additional pair. Never label a counterpart as correct by default.
    for i, section, row, col, value in (
        (4, 4, 0, 1, 5),
        (10, 4, 0, 1, 3),
        (13, 3, 2, 0, 24),
        (16, 4, 1, 1, 5),
    ):
        source = original[i - 1]
        other = deepcopy(source)
        other[section][row][col] = value
        dev.extend([source, other])
    val = load(PILOT / "validation.json") + load(DATA / "feedback_validation.json")
    require(len(dev) == len(val) == 16 and len({r[0] for r in dev + val}) == 24, "order overlap")
    for a, b in zip(dev[::2], dev[1::2], strict=True):
        require(a[0] == b[0] and oracle(a) != oracle(b), "ineffective contrast")
    return {"train": dev, "validation": val}


def protocol():
    archive = load(m.archive("extend", True))
    require(digest(archive) == HISTORY, "historical record changed")
    old = archive["plan"]
    cases = [
        {
            "id": f"{prefix}{i:02}",
            "partition": split,
            "family": row[0],
            "question": render(row),
            "expected_answer": canonical(oracle(row)),
        }
        for split, prefix in [("train", "D"), ("validation", "V")]
        for i, row in enumerate(partitions()[split], 1)
    ]
    history = {}
    for case in cases[:16]:
        for old_case in old["cases"][:16]:
            if case["question"] != old_case["question"]:
                continue
            require(case["expected_answer"] == old_case["expected_answer"], "changed reference")
            before, after = [
                next(
                    r["content"]
                    for r in archive["receipts"]
                    if r["case"] == old_case["id"] and r["round"] == step
                )
                for step in (1, 3)
            ]
            first, third = (
                m.GRADER.passed_checks(x, case["expected_answer"]) for x in (before, after)
            )
            if first != third:
                history[case["id"]] = {
                    "first": json.loads(before),
                    "third": json.loads(after),
                    "gained": sorted(third - first),
                    "lost": sorted(first - third),
                }
    require(set(history) == {"D13", "D15"}, "unexpected historical examples")
    plan = {
        k: old[k]
        for k in (
            "task_name",
            "engine",
            "artifact",
            "lr_control_mode",
            "goal",
            "protected",
            "temperature",
            "generation_caps",
            "seed_number",
            "target_temperature",
            "version",
            "model",
            "endpoint",
            "official_gate",
            "grader",
        )
    }
    plan.update(
        seed=archive["result"]["versions"]["1"],
        original=m.seed(),
        cases=cases,
        history=history,
        historical_source=HISTORY,
        arms=ARMS,
        limits={
            **m.runner.LIMITS,
            "max_rounds": 1,
            "max_target_calls": 64,
            "max_optimizer_calls": 8,
            "max_tokens": 240000,
        },
        max_calls=224,
        max_micro_cny=2_000_000,
        primary="Retained validation exact matches vs A. Also show proposals vs shared first and original. No deployment.",
    )
    require(
        plan["official_gate"]
        and plan["endpoint"] == m.ENDPOINT
        and plan["model"] == m.MODEL
        and plan["version"] == m.SKILLOPT_VERSION
        and not m.UNSAFE.search(canonical(plan)),
        "bad setup",
    )
    return plan


async def controls(directory, plan, key=None, replay=None):
    cases = plan["cases"][16:] + plan["cases"][:16]
    jobs = [
        (c["id"], label, m.body(plan[version], c["question"]))
        for label, version in [("original", "original"), ("first", "seed")]
        for c in cases
    ]
    ledger = [[i, label, digest(data)] for i, label, data in jobs]
    meter = m.AcceptanceMeter(directory, ledger, replay)
    meter.per_arm = {"target": 32}
    meter.limit_calls = 64
    meter.limit_micro_cny = plan["max_micro_cny"]
    require(bool(key) != (replay is not None), "choose live or replay")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key} if key else {},
        timeout=httpx.Timeout(180, connect=15),
        trust_env=False,
    ) as client:
        for i, label, data in jobs:
            req = client.build_request("POST", m.ENDPOINT, json=data)
            await meter.send(label, "target", i, req, client.send)
            meter.receipts[-1].update(case=i, arm=label)
    return meter.receipts


def credential():
    from dotenv import dotenv_values

    key = (
        dotenv_values(m.runner.ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
        or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "DeepSeek key missing",
    )
    return key


async def baseline(plan):
    key = credential()
    OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
    write(OUT / "plan.json", plan)
    receipts = await controls(OUT, plan, key)
    require(
        key not in canonical(receipts) and not m.UNSAFE.search(canonical(receipts)), "unsafe result"
    )
    write(OUT / "controls.json", receipts)


def evidence(plan, arm):
    base = skillopt_bridge.paired_results

    def attach(cases, batch, pairs):
        require(
            [c.question for c in cases] == [c["question"] for c in plan["cases"][:16]],
            "unexpected training set",
        )
        rows = base(cases, batch, pairs)
        for i, row in enumerate(rows):
            key = plan["cases"][i]["id"]
            if "history" in ARMS[arm] and key in plan["history"]:
                row["reference_text"] += "\nHistoricalObservation " + canonical(
                    {
                        "说明": "同题旧第一稿与第三稿各一次开发输出。列出变对和变错字段，未变字段可能仍错，未确认因果。",
                        "case": key,
                        **plan["history"][key],
                    }
                )
            if "contrast" in ARMS[arm]:
                j = i ^ 1
                a, b = [cases[x].question.splitlines() for x in (i, j)]
                row["reference_text"] += "\nControlledContrast " + canonical(
                    {
                        "说明": "同订单成对输入，仅列差异行。另一题的实答也可能出错。",
                        "case": key,
                        "current_only": [s for s in a if s not in b],
                        "other_only": [s for s in b if s not in a],
                        "other_actual": batch.rows[j].answer,
                        "other_expected": cases[j].expected_answer,
                    }
                )
        return rows

    return attach


def cost(rows):
    return sum(2 * r["input"] + 8 * r["output"] for r in rows)


class FeedbackMeter(m.MatchingMeter):
    def __init__(self, directory, plan, arm, prefix, remaining, key, replay):
        # Only the output contract is fixed. The following review-order section is editable.
        guard = {**plan, "seed": plan["seed"].split("## 核对顺序")[0]}
        super().__init__(directory, guard, key=key, replay=replay)
        self.arm = arm
        self.prefix = prefix
        if key:
            self.replay = prefix
        self.limit_micro_cny = remaining + cost(prefix)
        self.observed = []

    async def send(self, arm, role, allowed, request, send):
        n = len(self.receipts)
        if n == len(self.prefix):
            require(
                self.receipts == self.prefix and role == "optimizer", "first version not shared"
            )
            if self.key:
                self.replay = None
        if role == "optimizer":
            prompt = json.loads(request.content)["messages"][1]["content"]
            if "Trajectories" in prompt:
                counts = {
                    "history": prompt.count("HistoricalObservation "),
                    "contrast": prompt.count("ControlledContrast "),
                }
                require(
                    all(not v or k in ARMS[self.arm] for k, v in counts.items()),
                    "unexpected evidence",
                )
                self.observed.append(dict(request=n + 1, **counts))
        return await super().send(arm, role, allowed, request, send)


async def search(directory, plan, common, key=None, replay=None):
    require(
        len(common) == 64 and all(r["arm"] == "first" for r in common[32:]), "incomplete controls"
    )
    prefix = [
        {**{k: v for k, v in r.items() if k != "arm"}, "n": n, "round": 0}
        for n, r in enumerate(common[32:], 1)
    ]
    physical = common.copy()
    records = {}
    for arm in ARMS:
        folder = directory / arm
        folder.mkdir()
        require(len(physical) + 40 <= plan["max_calls"], "call limit")
        print("condition", arm, "physical requests so far", len(physical), flush=True)
        meter = FeedbackMeter(
            folder,
            plan,
            arm,
            prefix,
            plan["max_micro_cny"] - cost(physical),
            key,
            None if replay is None else prefix + replay[arm]["receipts"],
        )
        with patch.object(skillopt_bridge, "paired_results", evidence(plan, arm)):
            run = await m.runner.run_trial(plan, meter)
        require(run["receipts"][:32] == prefix, "baseline mismatch")
        run.pop("plan")
        run["receipts"] = meter.receipts[32:]
        run["observed"] = meter.observed
        physical.extend(run["receipts"])
        require(
            len(physical) <= plan["max_calls"] and cost(physical) <= plan["max_micro_cny"],
            "budget error",
        )
        require(
            not m.UNSAFE.search(canonical(run)) and (not key or key not in canonical(run)),
            "unsafe record",
        )
        records[arm] = run
        write(folder / "result.json", run)
        print(arm, run["rounds"][-1]["decision"], meter.observed, flush=True)
    return records


def report(plan, common, records):
    rows = common.copy()
    names = {"0_original": common[:32], "1_first": common[32:]}
    retained = {}
    for arm, record in records.items():
        rows.extend(record["receipts"])
        candidate = [r for r in record["receipts"] if r["role"] == "target"]
        if candidate:
            require(len(candidate) == 32, "partial cohort")
            names[arm] = candidate
        retained[arm] = arm if record["result"]["selected"] is not None else "1_first"
    results = {}
    for split in ("train", "validation"):
        cases = [c for c in plan["cases"] if c["partition"] == split]
        ids = {c["id"] for c in cases}
        scores = m.score(
            cases,
            [dict(r, arm=k) for k, answers in names.items() for r in answers if r["case"] in ids],
        )
        scores["retained"] = {arm: scores["correct"][k] for arm, k in retained.items()}
        results[split] = scores
    for arm in ARMS:
        scores = results["validation"]["correct"]
        require(
            (retained[arm] == arm) == (scores.get(arm, 0) > scores["1_first"]), "gate disagreement"
        )
    return dict(
        results=results,
        retained=retained,
        calls=len(rows),
        peak_micro_cny=cost(rows),
        **{k: sum(r[k] for r in rows) for k in ["input", "output", "elapsed_ms"]},
    )


async def review(record):
    plan = protocol()
    require(plan == record["plan"], "protocol mismatch")
    with tempfile.TemporaryDirectory() as path:
        folder = Path(path)
        common = await controls(folder, plan, replay=record["controls"])
        arms = await search(folder, plan, common, replay=record["arms"])
        require(
            record
            == {
                "plan": plan,
                "controls": common,
                "arms": arms,
                "report": report(plan, common, arms),
            },
            "replay mismatch",
        )


async def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--baseline")
    group.add_argument("--live")
    group.add_argument("--review", type=Path)
    args = parser.parse_args()
    m.check_skillopt()
    plan = protocol()
    if args.review:
        record = load(args.review)
        await review(record)
        print("Verified", record["report"]["calls"])
    elif args.baseline or args.live:
        require(
            (args.baseline or args.live) == digest(plan) and not ARCHIVE.exists(),
            "protocol changed or closed",
        )
        if args.baseline:
            await baseline(plan)
            return
        require(
            load(OUT / "plan.json") == plan and not any((OUT / a).exists() for a in ARMS),
            "not fresh",
        )
        common = load(OUT / "controls.json")
        with tempfile.TemporaryDirectory() as path:
            require(await controls(Path(path), plan, replay=common) == common, "bad receipts")
        arms = await search(OUT, plan, common, key=credential())
        record = {
            "plan": plan,
            "controls": common,
            "arms": arms,
            "report": report(plan, common, arms),
        }
        write(OUT / "result.json", record)
        await review(record)
        write(ARCHIVE, record)
    else:
        print(digest(plan))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
