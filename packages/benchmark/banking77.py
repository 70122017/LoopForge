"""Public BANKING77 paired study. The default execution uses local mock responses only."""

import argparse
import asyncio
import csv
import gzip
import json
import logging
import re
import tempfile
from collections import defaultdict
from pathlib import Path

from packages.benchmark import paired_review as review
from packages.benchmark import paired_study as paired
from packages.benchmark import rotating_review as audit
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers import skillopt_runtime as runtime

PLAN_SHA = "86bdfddb2a29dd5c528c9a2c28b4cbd1512990ef00fa0e8228292743b26d4348"
SOURCE = ROOT / "benchmark_runs/banking77-source"
OUT = ROOT / "benchmark_runs/banking77-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/banking77-01"
FILES = {
    "categories.json": "53261da888122daf2d120d925458631d9619e15d82e56052e7a42e535ce32b63",
    "train.csv": "b06e26ac675513959a63135f11b94ea7786ed02da65db93a5650d8838cbc664b",
    "test.csv": "d12d6e3bc4c3103966ae786dc435913c0c563dfa328f5a3646d0e62cfeeb474d",
}
FOCUS = [
    "card_arrival",
    "card_delivery_estimate",
    "get_physical_card",
    "order_physical_card",
    "pending_card_payment",
    "declined_card_payment",
    "reverted_card_payment?",
    "card_payment_not_recognised",
    "transaction_charged_twice",
    "extra_charge_on_statement",
    "request_refund",
    "Refund_not_showing_up",
    "pending_transfer",
    "failed_transfer",
    "declined_transfer",
    "transfer_timing",
    "transfer_not_received_by_recipient",
    "balance_not_updated_after_bank_transfer",
    "transfer_into_account",
    "receiving_money",
    "pending_top_up",
    "top_up_reverted",
    "top_up_failed",
    "verify_top_up",
]
SITE = paired.site
ARMS = ("A", "B")


def data():
    for name, sha in FILES.items():
        require(digest((SOURCE / name).read_bytes()) == sha, "source drift: " + name)
    labels = load(SOURCE / "categories.json")
    require(
        len(set(labels)) == 77 and len(set(FOCUS)) == 24 and set(FOCUS) <= set(labels), "labels"
    )
    cases = {}
    previous = []
    for split, total in (("train", 10003), ("test", 3080)):
        with (SOURCE / f"{split}.csv").open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        require(len(rows) == total and {r["category"] for r in rows} == set(labels), "source count")
        for i, label in enumerate(FOCUS if split == "train" else labels):
            choices = sorted(
                (j for j, r in enumerate(rows) if r["category"] == label),
                key=lambda j: digest(["banking77-01", split, j]),
            )
            for prefix in ("D", "V") if split == "train" else ("T", "T"):
                for j in choices:
                    q = rows[j]["text"].strip()
                    # Exclude possible identifiers and cross-partition near copies.
                    if (
                        not q
                        or re.search(r"@|https?://|\d{5,}|\+\d[\d -]{6,}", q)
                        or SITE.UNSAFE.search(q)
                    ):
                        continue
                    words = re.findall(r"[a-z]+|\d+", q.lower())
                    norm = " ".join(words)
                    keys = set(words)
                    if not keys or any(
                        norm in old or old in norm or len(keys & ws) / len(keys | ws) >= 0.70
                        for old, ws in previous
                    ):
                        continue
                    previous.append((norm, keys))
                    k = f"{prefix}{1 + sum(x.startswith(prefix) for x in cases):03}"
                    cases[k] = {
                        "question": q,
                        "expected_answer": canonical({"intent": label}),
                        "partition": {"D": "train", "V": "validation", "T": "locked_test"}[prefix],
                        "family_id": digest(norm),
                        "source_row": j,
                    }
                    break
                else:
                    raise ValueError("Insufficient distinct items: " + label)
    require(len(cases) == 202, "case count")
    seed = (
        "# Banking support intent routing\n"
        "Read one customer message. Choose the single label that best describes the customer's request. "
        "Use the labels exactly as written. Do not answer the customer.\n"
        '## 输出格式\nReturn only JSON with one key, e.g. {"intent":"card_arrival"}.\n'
        "Allowed labels (case sensitive):\n"
        + "\n".join(labels)
        + "\n\n<!-- APPENDIX_START -->\n## Execution Notes Appendix\n<!-- APPENDIX_END -->"
    )
    return {
        "seed": seed,
        "cases": dict(sorted(cases.items(), key=lambda item: ("DVT".index(item[0][0]), item[0]))),
        "goal": "Improve intent classification on unseen English banking requests. Keep the full set of 77 labels, exact capitalization and JSON output. Do not copy examples or IDs.",
        "settings": SITE.SETTINGS,
        "protected": [],
    }


def plan():
    return {
        "tasks": {"banking": data()},
        "sources": FILES,
        "focus": FOCUS,
        "revision": runtime.REVISION,
        "zip": runtime.SHA256,
        "arms": {
            "A": "DeepSeek direct revision",
            "B": "official SkillOpt SAR joint appendix gate and rewrite_from_suggestions",
        },
        "model": SITE.MODEL,
        "endpoint": SITE.ENDPOINT,
        "seed": 17,
        "steps": 4,
        "minibatch_size": 8,
        "direct_editor": paired.EDITOR,
        "train": 24,
        "validation": 24,
        "test": 154,
        "price_micro": [2, 8],
        "train_cap": [320, 2000000],
        "test_cap": [1078, 5000000],
        "max_calls": 1718,
        "max_micro": 9000000,
        "primary": "Final vs seed on 154 held-out examples, exact single-key JSON; report trained and other classes separately.",
        "checkpoints": "seed, first accepted if any, retained at step 2 and final per arm; deduplicate once; no test retries.",
    }


class Meter(paired.Meter):
    baseline_size = 48
    train_count = 24
    training_requests = 320
    test_requests = 1078
    train_cap = 2000000

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.frozen:
            self.cap = 5000000
            self.limits["max_target_calls"] = self.test_requests


def checkpoints(task, arm, run):
    steps, _ = review.path(task, run, arm, prefix=48)
    if arm == "B":
        t = run["trace"]
        require(
            t["upstream_revision"] == runtime.REVISION
            and t["skill_aware_gate_appendix"]
            and t["skill_aware"]
            and t["skill_update_mode"] == "rewrite_from_suggestions"
            and not t.get("decision_evidence"),
            "configuration",
        )
    ids = [s["retained"] for s in steps if s["decision"].startswith("accept")]

    def text(idx):
        return task["seed"] if idx is None else run["versions"][str(idx)]

    drafts = {arm + "-r2": text(steps[1]["retained"]), arm + "-final": text(steps[-1]["retained"])}
    if ids:
        drafts[arm + "-first"] = text(ids[0])
    return drafts, steps


def training(t):
    return {**t, "cases": {k: v for k, v in t["cases"].items() if not k.startswith("T")}}


async def execute(root, spec, key=None):
    require(plan() == spec, "plan drift")
    runtime.source_bytes()
    root.mkdir(parents=True, exist_ok=False)
    write(root / "plan.json", spec)
    mode = "live" if key else "mock"
    key = key or "offline"
    t = spec["tasks"]["banking"]
    p = training(t)
    slots = asyncio.Semaphore(14)
    path = root / "banking"
    owner = Meter(path / "B", p, "B", mode, slots)

    async def train(a):
        m = owner
        if a == "A":
            await owner.ready.wait()
            require(len(owner.rows) >= 48 and all(owner.rows[:48]), "incomplete shared seed")
            m = Meter(path / "A", p, "A", mode, slots, peer=owner)
        try:
            result = await (
                paired.direct(m, key) if a == "A" else paired.skill(m, key, gate_appendix=True)
            )
            require(
                len(m.rows) + len(m.retries) <= 320
                and sum(r["cost"] for r in m.rows) == m.used <= 2000000,
                "training cap",
            )
            result.update(receipts=m.rows, retries=m.retries, peak_uncached_micro_cny=m.used)
            write(m.directory / "search.json", result)
            return checkpoints(p, a, result)[0]
        finally:
            if a == "B":
                owner.ready.set()

    drafts = await SITE.drain(train(a) for a in ("B", "A"))
    texts = {"original": p["seed"], **drafts[0], **drafts[1]}
    write(root / "freeze.json", {"banking": texts})
    print("Frozen", digest(texts), flush=True)
    m = Meter(path / "test", t, "test", mode, slots, frozen=texts)
    locked = await SITE.acceptance(m, key, size=154)
    require(len(m.rows) <= 1078 and not m.retries and m.used <= 5000000, "holdout budget")
    write(m.directory / "test.json", locked)


def assess(record):
    spec = record["plan"]
    # The committed receipt contains all selected questions, not the full corpus.
    require(digest(spec) == PLAN_SHA, "archive plan drift")
    if all((SOURCE / name).is_file() for name in FILES):
        require(spec == plan(), "source cohort drift")
    task = spec["tasks"]["banking"]
    runs = record["results"]["banking"]
    frozen = record["frozen"]["banking"]
    p = training(task)
    require(
        runs["A"]["receipts"][:48]
        == [
            {**r, "shared": True, "cost": 2 * r["input"] + 8 * r["output"]}
            for r in runs["B"]["receipts"][:48]
        ],
        "baseline drift",
    )
    expected = {"original": task["seed"]}
    paths = {}
    usages = []
    for a in ARMS:
        run = runs[a]
        require(
            all(
                r["shared"] == (a == "A" and i < 48) and not (r["case"] or "").startswith("T")
                for i, r in enumerate(run["receipts"])
            ),
            "scope drift",
        )
        drafts, steps = checkpoints(p, a, run)
        expected.update(drafts)
        u = review.usage(run["receipts"], run["retries"])
        require(u["logical"] <= 320 and u["cap_micro"] <= 2000000, "training cap")
        usages.append(u)
        paths[a] = {"steps": steps, "usage": u}
    require(frozen == expected, "freeze mismatch")
    test = runs["test"]
    scores = defaultdict(dict)
    for row in test["receipts"]:
        key = row["case"]
        h = row["system_sha"]
        require(
            key.startswith("T")
            and key not in scores[h]
            and not row["shared"]
            and row["role"] == "target",
            "invalid holdout",
        )
        scores[h][key] = audit.grade(task, row)
    require(
        scores == test["rows"]
        and set(scores) == {digest(t) for t in frozen.values()}
        and all(len(s) == 154 for s in scores.values()),
        "missing scores",
    )
    tu = review.usage(test["receipts"], [])
    require(tu["logical"] <= 1078 and tu["micro"] <= 5000000, "test cap")
    usages.append(tu)
    total = {
        k: sum(u[k] for u in usages)
        for k in (
            "logical",
            "requests",
            "micro",
            "tokens",
            "target",
            "optimizer",
            "retries",
            "cached",
        )
    }
    require(total["logical"] <= 1718 and total["micro"] <= 9000000, "total cap")
    cohorts = {}
    for name, seen in [("all", None), ("focus", True), ("other", False)]:

        def subset(label, seen=seen):
            return {
                i: v
                for i, v in scores[digest(frozen[label])].items()
                if seen is None
                or (json.loads(task["cases"][i]["expected_answer"])["intent"] in FOCUS) == seen
            }

        seed = subset("original")
        group = {"size": len(seed), "original": sum(x["ok"] for x in seed.values())}
        for a in ARMS:
            chain = ["original"]
            for step in paths[a]["steps"]:
                if not step["decision"].startswith("accept"):
                    continue
                txt = runs[a]["versions"][str(step["retained"])]
                for label in (a + "-first", a + "-r2", a + "-final"):
                    if frozen.get(label) == txt and frozen[chain[-1]] != txt:
                        chain.append(label)
                        break
            final = subset(a + "-final")
            second = subset(a + "-r2")
            d = {
                "final": review.compare(seed, final),
                "step2": review.compare(seed, second),
                "after2": review.compare(second, final),
                "recurrence": audit.recurrence([subset(label) for label in chain]),
            }
            if a + "-first" in frozen:
                first = subset(a + "-first")
                d.update(first=review.compare(seed, first), later=review.compare(first, final))
            group[a] = d
        group["skillopt_vs_direct"] = review.compare(subset("A-final"), subset("B-final"))
        cohorts[name] = group
    return {
        "cohorts": cohorts,
        "training": paths,
        "test_usage": tu,
        "total": total,
        "elapsed_seconds": record["elapsed_seconds"],
    }


def export(root, archive):
    record = audit.collect(root, ARMS)
    result = assess(record)
    pairs = [("original", a + "-" + label) for a in ARMS for label in ("first", "r2", "final")]
    audit.save_review(record, archive, result, pairs)
    require(result == verify(archive), "replay drift")
    return result


def verify(archive):
    with gzip.open(archive / "receipts.json.gz", "rt", encoding="utf-8") as f:
        record = json.load(f)
    result = assess(record)
    require(
        result == load(archive / "summary.json")
        and record["frozen"] == load(archive / "frozen.json"),
        "archive mismatch",
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--live-plan-sha")
    modes.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if not args.verify:
        spec = plan()
        require(digest(spec) == PLAN_SHA, "unregistered plan")
        print("plan", digest(spec), flush=True)
    if args.verify:
        result = verify(ARCHIVE)
    elif args.live_plan_sha:
        from dotenv import dotenv_values

        require(
            args.live_plan_sha == digest(spec) and not OUT.exists() and not ARCHIVE.exists(),
            "already started or plan drift",
        )
        key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
        require(bool(key), "missing key")
        asyncio.run(execute(OUT, spec, key))
        result = export(OUT, ARCHIVE)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mock"
            asyncio.run(execute(root, spec))
            result = export(root, Path(tmp) / "archive")
    print(result["total"])
