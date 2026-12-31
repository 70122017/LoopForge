"""Adapt fixed historical results and checksum-verified offline runs to the paired scorer."""

import json
from pathlib import Path

from . import finqa_pilot, minutes_pilot, runner
from .materials import digest, load
from .review import Review, evaluate

ROOT = Path(__file__).resolve().parents[2]
ARCHIVES = ROOT / "docs/checkpoints/2026-12-18"
TEMPLATE = ROOT / "examples/benchmark/review_template.json"


def minutes():
    records = load(ARCHIVES / "minutes-observations.json")
    audit = load(ARCHIVES / "skill-cycle.json")
    study = minutes_pilot.STUDY
    texts = load(study / "review_cases.json")
    keys = load(study / "review_keys.json")
    plan = load(study / "skill_cycle.json")
    pairs = []
    for split in ("dev", "holdout"):
        for cid in plan[split]:
            obs = records["skill"][cid]
            pairs.append(
                {
                    "id": cid,
                    "family": keys[cid]["scenario"],
                    "title": texts[cid],
                    "split": split,
                    "expected": keys[cid]["expected"],
                    "baseline": [obs["original"]],
                    "candidate": [obs["candidate"]],
                }
            )
    skill = evaluate(
        Review(
            title="商务纪要 · 成交信息复核",
            kind="Skill",
            model="deepseek-flash",
            baseline="原始 Skill",
            candidate="自动改写版",
            cases=pairs,
        ),
        source="live",
        note="固定加载两个版本，各题各答一次。资源表只统计作答，另有一次改写。按高峰价计入缓存命中，耗时为模型请求时间。",
        extra={
            "versions": {k: audit["versions"][k] for k in ("parent", "candidate")},
            "rewrite": audit["by_phase"]["rewrite"],
            "candidate_text": audit["body"],
        },
    )
    checked = {c["id"]: c for c in audit["checked"]}
    if len(checked) != len(skill["rows"]) or any(
        (r["split"], r["baseline"]["passed"], r["candidate"]["passed"])
        != (checked[r["id"]]["split"], checked[r["id"]]["original"], checked[r["id"]]["candidate"])
        for r in skill["rows"]
    ):
        raise ValueError("Skill audit mismatch")
    for split in ("dev", "holdout"):
        for arm, phase in (("baseline", "original"), ("candidate", "candidate")):
            observed = skill["splits"][split][arm]
            expected = audit["by_phase"][f"{split}-{phase}"]
            if (observed["input_tokens"], observed["output_tokens"], observed["cost_cny"]) != (
                expected["prompt_tokens"],
                expected["completion_tokens"],
                expected["peak_estimate_cny"],
            ):
                raise ValueError("Skill usage differs from archived totals")
    jobs, keys = minutes_pilot.prepare()
    task = load(study / "dev.json")
    prompts = evaluate(
        Review(
            title="商务纪要 · 初报与成交价抽取",
            kind="Prompt",
            model=minutes_pilot.MODEL,
            baseline="P0 基础版",
            candidate="P1 增加复核",
            cases=[
                {
                    "id": cid,
                    "family": cid,
                    "split": "dev",
                    "title": task["cases"][cid],
                    "expected": key,
                    "baseline": [records["prompt"][cid]["A"]],
                    "candidate": [records["prompt"][cid]["B"]],
                }
                for cid, key in keys.items()
            ],
        ),
        source="live",
        note="只使用开发题。超时计入计划，未获得的回答不参与配对。费用按高峰价估算。",
        extra={
            "versions": {
                arm: digest(body["messages"][0]["content"].encode()) for _, arm, body in jobs
            }
        },
    )
    return skill, prompts


def finqa():
    archive = load(finqa_pilot.ARCHIVE)
    checked = finqa_pilot.replay(finqa_pilot.ARCHIVE)
    cases = []
    for r, p in zip(archive["results"], load(finqa_pilot.PICKS), strict=True):
        cost = minutes_pilot.estimate(
            1, r["prompt_tokens"] - r["cache_hit_tokens"], r["completion_tokens"]
        )
        cost += r["cache_hit_tokens"] * minutes_pilot.PRICES["cached"] / 1e6
        cases.append(
            {
                "id": p["id"],
                "family": p["id"].split("/page_")[0],
                "split": "dev",
                "title": f"{p['steps']} 步 · {p['source']} · 模型算式 {r['expression']} · 复核算式 {p['formula']}",
                "expected": float(finqa_pilot.arithmetic(p["formula"])),
                "baseline": [
                    {
                        "answer": r["answer"],
                        "input_tokens": r["prompt_tokens"],
                        "output_tokens": r["completion_tokens"],
                        "elapsed_ms": r["elapsed_ms"],
                        "cost_cny": cost,
                    }
                ],
                "candidate": [{"answer": float(finqa_pilot.arithmetic(r["expression"]))}],
            }
        )
    result = evaluate(
        Review(
            title="FinQA · 财报数值推理",
            kind="FinQA",
            model=archive["manifest"]["model"],
            baseline="模型直答",
            candidate="本地重算",
            cases=cases,
            grader="numeric",
            abs_tol=archive["manifest"]["absolute_tolerance"],
            rel_tol=archive["manifest"]["relative_tolerance"],
        ),
        source="diagnostic",
        note="30 份公开训练集财报。重算复用原答中的四则算式，没有第二轮模型调用。仅直答列有请求用量，高峰价估算。",
        extra={"strict": checked["strict"], "strict_misses": checked["strict_misses"]},
    )
    if (
        result["splits"]["all"]["baseline"]["correct"],
        result["splits"]["all"]["candidate"]["correct"],
    ) != (checked["passed"], checked["expression_passed"]):
        raise ValueError("FinQA replay mismatch")
    return result


PAIRS = {
    "C-A": ("Harness", "A 基础直答", "C 模拟框架"),
    "B-A": ("Prompt", "A 基础直答", "B 改版直答"),
    "D-C": ("Skill", "C 模拟框架", "D 挂载 v1"),
    "E-D": ("Skill", "D 挂载 v1", "E 挂载 v2"),
}


def offline_plan(path, pair):
    runner.replay(path)
    frozen = load(path / "frozen.json")
    new, old = pair.split("-")
    kind, before, after = PAIRS[pair]
    cases = {
        cid: {
            "id": cid,
            "family": c["dataset_id"] + "/" + c["family_id"],
            "split": c["split"],
            "title": c["dataset_id"],
            "expected": frozen["keys"][cid]["expected"],
            "required_checks": ["工具约束"],
            "baseline": [],
            "candidate": [],
        }
        for cid, c in frozen["cases"].items()
    }
    for line in (path / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row["group"] not in (old, new):
            continue
        obs = row["response"]
        tools = row["score"].get("tools", {}).get("passed")
        status = obs["status"]
        checks = {} if tools is None else {"工具约束": tools}
        arm = "baseline" if row["group"] == old else "candidate"
        cases[row["case_id"]][arm].append(
            {
                "repeat": row["repeat"],
                "answer": obs["answer"],
                "status": status if status in {"ok", "timeout", "error"} else "unavailable",
                "checks": checks,
                "elapsed_ms": obs["latency_ms"],
                "input_tokens": obs["input_tokens"],
                "output_tokens": obs["output_tokens"],
            }
        )
    return Review(
        title="行情与纪要 · 重复运行",
        kind=kind,
        model=frozen["config"]["model"],
        baseline=before,
        candidate=after,
        repeats=frozen["config"]["repeats"],
        cases=list(cases.values()),
    )


def simulation(plan):
    return evaluate(
        plan,
        source="simulation",
        note="答案、工具事件、Token 和耗时均为模拟。评分同时检查答案和工具约束。超时单列为缺失。",
    )


def catalog():
    return [
        *minutes(),
        finqa(),
        simulation(Review.model_validate(load(ARCHIVES / "harness-demo.json"))),
    ]
