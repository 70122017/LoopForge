"""Sprint 3. Default mode is offline. One single-epoch comparison, no holdout retries."""

import argparse
import asyncio
import json
import logging
import tempfile
from collections import Counter
from pathlib import Path

import httpx

from packages.benchmark import epoch_cases, epoch_coverage, sar_cases
from packages.benchmark import epoch_study as site
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

OUT = ROOT / "benchmark_runs/sar-01"
EVIDENCE = epoch_coverage.BASE / "sar-01"
ARMS = {"ordinary": False, "sar": True}
SEED = 17
TRAIN_CAP = 3_000_000
TEST_CAP = 1_500_000
TARGETS = 16 + 24 + 6 * (24 + 16) + 5 * 24
EDITORS = 84
TESTS = 40
MAX_REQUESTS = 2344
MAX_COST = 15_000_000


def protocol():
    require(4 * (TARGETS + EDITORS + 2) + 2 * 5 * TESTS == MAX_REQUESTS, "bad request allocation")
    require(4 * TRAIN_CAP + 2 * TEST_CAP == MAX_COST, "bad cost allocation")
    tasks = {}
    for name, goal in epoch_cases.GOALS.items():
        seed = (epoch_cases.DATA / f"{name}.md").read_text().strip()
        require(digest(seed) == epoch_coverage.SKILLS[name], "seed changed")
        rows = sar_cases.cases(name)
        tasks[name] = {
            "seed": seed,
            "protected": [seed.splitlines()[-1]],
            "goal": goal,
            "settings": site.SETTINGS,
            "protection_audit": True,
            "cases": rows,
            "audit": sar_cases.audit(name, rows),
        }
    return {
        "tasks": tasks,
        "arms": ARMS,
        "seed": SEED,
        "model": site.MODEL,
        "endpoint": site.ENDPOINT,
        "skillopt": site.SKILLOPT_VERSION,
        "epochs": 1,
        "steps": 6,
        "gate": "hard",
        "slow": False,
        "thinking": False,
        "appendix_source": "both",
        "consolidate_threshold": 0,
        "training_micro": TRAIN_CAP,
        "test_micro": TEST_CAP,
        "target_max": TARGETS,
        "optimizer_max": EDITORS,
        "retries_per_training": 2,
        "max_requests": MAX_REQUESTS,
        "max_micro": MAX_COST,
        "price_per_million_cny": [2, 8],
        "evaluation": "original, first accepted and final best, deduplicate per task, no test retry",
        "delivery": "only complete runs, net gain, no newly wrong item or lost correct field",
    }


def training_task(task):
    return {
        **{k: task[k] for k in ("seed", "protected", "goal", "settings", "protection_audit")},
        "cases": {i: r for i, r in task["cases"].items() if r["partition"] != "locked_test"},
    }


class Trial(site.Study):
    arms = ARMS
    train_count = 24

    def simulate(self, request, idx):
        response = super().simulate(request, idx)
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        body = response.json()
        msg = body["choices"][0]["message"]
        if idx:
            if ("建议1" in system and idx[1:] == "02") or ("建议2" in system and idx[1:] == "04"):
                msg["content"] = self.p["cases"][idx]["expected_answer"]
        elif "Failed Trajectories" in user:
            require(("EXECUTION_LAPSE" in system) == self.arms[self.arm], "wrong reflection")
            if self.arms[self.arm]:
                data = json.loads(msg["content"])
                data["appendix_notes"] = [f"提醒{self.round}"]
                msg["content"] = json.dumps(data, ensure_ascii=False)
        return httpx.Response(200, request=request, json=body)

    def __init__(self, path, task, arm, mode, slots, *, frozen=None):
        require(mode in ("mock", "live"), "invalid mode")
        require((arm == "test" and frozen) or (arm in self.arms and frozen is None), "wrong phase")
        super().__init__(path, task, arm, SEED, mode, slots, frozen=frozen)
        self.cap = TEST_CAP if frozen else TRAIN_CAP
        self.limits.update(
            max_target_calls=TESTS * 5 if frozen else TARGETS,
            max_optimizer_calls=0 if frozen else EDITORS,
        )


def eligible(result):
    trace = result["trace"]
    if trace.get("training_complete") is False or trace.get("interruption"):
        return False
    if "appendix_protocol" in trace and (
        trace.get("training_complete") is not True or trace.get("acceptance_eligible") is not True
    ):
        return False
    return result["stop"] in (
        "target_reached",
        "max_rounds_reached",
        "no_supported_prompt_change",
    ) and all(
        e["decision"]
        not in {"unsafe_edit", "invalid_response", "budget_exhausted", "execution_error"}
        for e in site.events(result)
    )


def freeze(task, results, *, arms=ARMS):
    require(set(results) == set(arms), "missing arm")
    texts = {"original": task["seed"]}
    for arm, sar in arms.items():
        r = results[arm]
        trace = r["trace"]
        require(
            not r.get("interrupted")
            and not r.get("blocked_batch")
            and not r["stop"].startswith(("budget_exhausted", "incomplete"))
            and bool(trace.get("skill_aware")) == sar
            and not trace.get("slow_updates")
            and trace["selection"] == "skillopt.evaluate_gate:hard"
            and 1 <= len(trace["attempts"]) <= 6,
            "incomplete or different path",
        )
        accepted = site.checkpoints(r, training_task(task))
        require(
            len(r["receipts"]) + len(r["retries"]) <= TARGETS + EDITORS + 2
            and r["peak_uncached_micro_cny"] <= TRAIN_CAP,
            "training cap",
        )
        if accepted:
            for label, idx in [("first", accepted[0][1]), ("final", r["retained"])]:
                texts[f"{arm}-{label}"] = r["versions"][str(idx)]
    return texts


def compare(before, after):
    c = site.changes(before, after, size=TESTS)
    right = sum(r["ok"] for r in before.values())
    c.update(
        gain=c["correct"] - right,
        repair_rate=len(c["fixed"]) / (TESTS - right) if right < TESTS else None,
        harm_rate=len(c["regressed"]) / right if right else None,
    )
    return c


def usage(rows, retries):
    return {
        "requests": len(rows) + len(retries),
        "retries": len(retries),
        "input": sum(r["input"] for r in rows),
        "output": sum(r["output"] for r in rows),
        "cached": sum(r["cached"] for r in rows),
        "micro": sum(r["cost"] for r in rows),
    }


def summarize(results, texts, test, *, pair=("ordinary", "sar")):
    scores = {k: test["rows"][digest(t)] for k, t in texts.items()}
    base = scores["original"]
    summary = {
        "original": sum(v["ok"] for v in base.values()),
        "arms": {},
        "acceptance": usage(test["receipts"], []),
    }
    for arm, r in results.items():
        first = scores.get(arm + "-first")
        end = scores.get(arm + "-final", base)
        change = compare(base, end)
        trace = r["trace"]
        calls = Counter(row.get("phase", row["role"]) for row in r["receipts"])
        summary["arms"][arm] = {
            "first": compare(base, first) if first else None,
            "final": change,
            "after_first": compare(first, end) if first else None,
            "passed": bool(
                first
                and eligible(r)
                and change["gain"] > 0
                and not change["regressed"]
                and not change["lost"]
            ),
            "stop": r["stop"],
            "eligible": eligible(r),
            "uses_original": r["retained"] is None,
            "retained": r["retained"],
            "decisions": [e["decision"] for e in trace["attempts"]],
            "counts": calls,
            "usage": usage(r["receipts"], r["retries"]),
            "seconds": r["seconds"],
            "appendix_refresh_targets": sum(
                len(b["case_ids"])
                for b in trace["batches"]
                if b["partition"] == "train"
                and b.get("version_id")
                in {
                    a["version_id"]
                    for a in trace.get("appendix", [])
                    if a["round"] and a["version_id"] != a["parent_version_id"]
                }
            ),
            "consolidation_calls": sum(
                c["stage"] == "appendix_consolidate" for e in trace["attempts"] for c in e["calls"]
            ),
        }
    summary["paired"] = set(results) == set(pair) and all(
        v["eligible"] and not v["uses_original"] for v in summary["arms"].values()
    )
    summary[f"{pair[1]}_vs_{pair[0]}"] = (
        compare(scores[pair[0] + "-final"], scores[pair[1] + "-final"])
        if summary["paired"]
        else None
    )
    return summary


async def conduct(root, spec, key, mode):
    require(digest(spec) == digest(protocol()), "protocol drift")
    slots = asyncio.Semaphore(24)
    write(root / "plan.json", spec)
    results = {name: {} for name in spec["tasks"]}

    async def one(name, task, arm, sar):
        study = Trial(root / name / arm, training_task(task), arm, mode, slots)
        result = await site.train(study, key, single_epoch_sar=sar)
        results[name][arm] = result
        print(name, arm, result["stop"], len(study.rows), study.used, flush=True)

    await site.drain(one(n, p, a, s) for n, p in spec["tasks"].items() for a, s in ARMS.items())
    frozen = {n: freeze(p, results[n]) for n, p in spec["tasks"].items()}
    write(root / "freeze.json", frozen)
    print("freeze", digest(frozen), flush=True)
    reports = {}
    for name, task in spec["tasks"].items():
        require(
            load(root / "freeze.json") == frozen
            and digest(load(root / "plan.json")) == digest(spec),
            "freeze changed",
        )
        texts = frozen[name]
        if len(texts) == 1 or any(not eligible(r) for r in results[name].values()):
            print(name, "missing eligible candidate or incomplete path, remain sealed", flush=True)
            continue
        study = Trial(root / name / "test", task, "test", mode, slots, frozen=texts)
        test = await site.acceptance(study, key, size=TESTS)
        write(study.directory / "test.json", test)
        reports[name] = summarize(results[name], texts, test)
        write(root / name / "summary.json", reports[name])
        print(name, "acceptance", len(study.rows), study.used, flush=True)
    return reports


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="PLAN_SHA256")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    site.check_skillopt()
    spec = protocol()
    print("plan", digest(spec), flush=True)
    if args.live is None:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(conduct(Path(tmp), spec, "offline", "mock"))
        return
    from dotenv import dotenv_values

    require(
        args.live == digest(spec) and not OUT.exists() and not EVIDENCE.exists(),
        "wrong or repeated run",
    )
    key = (
        dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY") or ""
    ).strip()
    require(
        key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
        "missing project key",
    )
    OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
    asyncio.run(conduct(OUT, spec, key, "live"))


if __name__ == "__main__":
    main()
