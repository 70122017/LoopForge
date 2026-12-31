"""Continue the direct baseline under the #39 uncached search cost ceiling."""

import argparse
import asyncio
import logging
import tempfile
from pathlib import Path

import httpx

from packages.benchmark import cash_direct as direct
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write

PRIOR = "76da1a5f6b38a0935d380c69fb66d22ddf9114420cb90d8213e7a5ae67d34d6a"
OUT = ROOT / "benchmark_runs/cash-budget-01"
ARCHIVE = direct.ARCHIVE.with_name("cash-budget.json")


def prepare():
    old = direct.source()
    prior = load(direct.ARCHIVE)
    require(
        digest(prior) == PRIOR
        and prior["retained"] == 3
        and prior["steps"][-1]["decision"] == "reject",
        "unverified continuation",
    )
    p = direct.plan(old, holdout="budget_holdout.tsv", prefix="B")
    existing = list(prior["plan"]["cases"].values())
    for i, c in p["cases"].items():
        if i.startswith("B"):
            require(
                all(
                    c["question"] != x["question"] and c["family_id"] != x["family_id"]
                    for x in existing
                ),
                "used case or family",
            )
        else:
            require(c == prior["plan"]["cases"][i], "search case drift")
    for k in ("editor", "goal", "gate", "settings", "model", "grader"):
        require(p[k] == prior["plan"][k], "changed search")
    historical = prior["receipts"][: prior["cutoff"]]
    spent = direct.usage(old["receipts"][151:184] + historical)
    cap = direct.usage(old["receipts"][32:151])
    require(spent == prior["costs"]["direct"] and cap == prior["costs"]["skillopt"], "cost drift")
    p.update(
        prior=PRIOR,
        rounds=7,
        arms=["original", "four_rounds", "direct", "skillopt"],
        search_ceiling=cap["micro_cny"],
        previous_search=spent["micro_cny"],
        max_micro_cny=cap["micro_cny"],
        last_round_cost=direct.usage(historical[-33:])["micro_cny"],
        next_round="reserve at least the last full round or the existing pre-send editor bound, whichever is larger",
        primary="direct at equal search budget vs frozen SkillOpt, paired exact JSON",
    )
    return old, prior, p


class BudgetMeter(direct.DirectMeter):
    def __init__(self, path, p, replay=None):
        super().__init__(path, p, replay)
        self.limit_micro_cny = p["search_ceiling"] - p["previous_search"]
        self.starts = []
        self.reservations = []

    def can_start(self, evidence):
        # Price the exact same JSON envelope as cash_receipts.ask before opening a round.
        temp, limit = self.p["settings"]["optimizer"]
        body = {
            "model": self.p["model"],
            "temperature": temp,
            "max_tokens": limit,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self.p["editor"]},
                {"role": "user", "content": evidence},
            ],
        }
        size = len(
            httpx.Request("POST", "https://api.deepseek.com/chat/completions", json=body).content
        )
        editor_bound = 2 * (size + 1024 + 128 * 2) + 8 * limit
        last = self.used - self.starts[-1] if self.starts else self.p["last_round_cost"]
        remaining = self.limit_micro_cny - self.used
        self.reservations.append(
            {"available": remaining, "editor_bound": editor_bound, "last_full_round": last}
        )
        if remaining < max(editor_bound, last):
            return False
        self.starts.append(self.used)
        return True

    def open_acceptance(self):
        require(self.used <= self.limit_micro_cny, "training exceeded equal budget")
        self.limit_micro_cny = self.p["max_micro_cny"]


async def run(path, key, inputs, replay=None):
    old, prior, p = inputs
    meter = BudgetMeter(path, p, replay)
    record = await direct.conduct(meter, key, old, resume=prior)
    record["reservations"] = meter.reservations
    costs = record["costs"]
    costs["continuation"] = direct.usage(record["receipts"][: record["cutoff"]])
    require(
        costs["direct"]["micro_cny"]
        == p["previous_search"] + costs["continuation"]["micro_cny"]
        <= p["search_ceiling"]
        and costs["new_total"]["micro_cny"] <= p["max_micro_cny"]
        and len(record["receipts"]) <= p["max_calls"],
        "cost drift",
    )
    return record


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live")
    group.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    inputs = prepare()
    p = inputs[-1]
    if args.replay:
        saved = load(ARCHIVE)
        with tempfile.TemporaryDirectory() as tmp:
            record = asyncio.run(run(Path(tmp), "offline", inputs, saved["receipts"]))
        require(digest(record) == digest(saved), "replay drift")
    elif args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "plan changed or already started",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing credentials",
        )
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(OUT / "plan.json", p)
        logging.disable(logging.CRITICAL)
        record = asyncio.run(run(OUT, key, inputs))
        write(ARCHIVE, record)
    else:
        print("Offline plan", digest(p), p["search_ceiling"] - p["previous_search"])
        return
    print("Completed", digest(record), record["totals"], record["costs"])


if __name__ == "__main__":
    main()
