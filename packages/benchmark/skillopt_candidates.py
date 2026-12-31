"""Single-use, answer-only diagnostic of the exact frozen candidate pool."""

import argparse
import asyncio
import gzip
import json
import re
from collections import Counter

from packages.benchmark import appendix_study as prior
from packages.benchmark import skill_diagnostic as runner
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_matched_review import gate_pairs
from packages.benchmark.skillopt_refund import ROOT, require

NAME = "skillopt-candidates-01"
OUT = ROOT / "benchmark_runs" / NAME
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28" / NAME
SOURCE = ARCHIVE.with_name("skillopt-matched-01")
SOURCE_SHA = "5834e90519f831f5305d1e8721a29bfe7a8e44b70c626c008e3d41b01cba569c"
ARMS = ("direct", "official")
LIMIT = 1088
CAP = 4_000_000


def render(n, i, text):
    # Two new descriptions per business. Use the source generator only for its facts.
    second = i > 16
    parts = text.split("。", 1)[1].rstrip("。").split("；")
    result = []
    for part in parts:
        nums = re.findall(r"\d+", part)
        if part.startswith("共登记"):
            stock, repair, restored, locked, overlap = nums
            part = (
                f"器材总数{stock}台。锁定外借{locked}台，维修登记{repair}台，两处重复{overlap}台。维修中另有{restored}台已恢复且未锁定"
                if second
                else f"在库共{stock}台，其中维修{repair}台、锁定{locked}台，两项重合{overlap}台。维修内另有已修好可用的{restored}台"
            )
        elif part.startswith("前单"):
            old, need = nums
            part = (
                f"本单订{need}台，还有在先订单应交{old}台"
                if second
                else f"旧单尚需{old}台，本次要{need}台"
            )
        elif part.startswith("排期为"):
            day, start, end = nums
            part = (
                f"申请本月{day}日播放，许可自{start}日至{end}日"
                if second
                else f"本月授权从{start}日到{end}日，拟于{day}日播出"
            )
        elif part.startswith("额度"):
            total, used, lock, dup, held = nums
            part = (
                f"合同共{total}次，锁定{lock}次（含本单预约{held}次），已使用{used}次，已用与锁定交叉{dup}次"
                if second
                else f"总计{total}次，已用{used}次，锁定{lock}次。已用和锁定双计{dup}次，锁定中另含本次预约{held}次"
            )
        else:
            require(not nums, "unhandled numeric clause")
            if not second:
                part = {
                    "可以先交一部分": "允许拆单",
                    "只接受一次交齐": "不可拆单",
                    "急件": "加急",
                    "非月结未付": "押金未付且非月结",
                }.get(part, part)
        result.append(part)
    header = ("器材调度" if n == "rental" else "节目编排") + ("复核单" if second else "申请单")
    return header + "。" + (" / " if second else "；").join(result) + "。"


def questions(n):
    cases = prior.task(n, variant=10)["cases"]
    rows = {}
    for i in range(1, 33):
        c = cases[f"T{i:02}"]
        q = render(n, i, c["question"])
        require(
            sorted(prior.prior.numbers(q)) == sorted(prior.prior.numbers(c["question"])),
            "facts changed",
        )
        rows[f"Q{i:02}"] = {
            "question": q,
            "partition": "diagnostic",
            "panel": "A" if i <= 16 else "B",
            "expected_answer": c["expected_answer"],
        }
    require(len({x["question"] for x in rows.values()}) == 32, "duplicate questions")
    return rows


def pool(raw, n):
    task = raw["plan"]["tasks"][n]
    texts = {"seed": task["seed"]}
    ids = {task["seed"]: "seed"}
    metadata = {}
    for arm in ARMS:
        run = raw["results"][n][arm]
        parent = "seed"
        for step, pair, action in gate_pairs(task, arm, run):
            label = f"{arm}-{step}"
            text = run["versions"][str(step)]
            key = ids.setdefault(text, label)
            texts[key] = text
            before, score = [sum(h for h, _ in part) for part in pair]
            require((score > before) == action.startswith("accept"), "gate mismatch")
            metadata[label] = {
                "key": key,
                "arm": arm,
                "round": step,
                "parent": parent,
                "action": action,
                "validation": score,
                "before": before,
            }
            if action.startswith("accept"):
                parent = key
        require(texts[parent] == raw["frozen"][n][arm + "-final"], "selection mismatch")
        for entry in metadata.values():
            if entry["arm"] == arm:
                entry["retained"] = parent
    require(len(metadata) == 8 and len(texts) == (9 if n == "rental" else 8), "pool size")
    return texts, metadata


def plan():
    with gzip.open(SOURCE / "receipts.json.gz", "rt") as f:
        raw = json.load(f)
    require(digest(raw) == SOURCE_SHA, "source changed")
    p = {
        "dev": {},
        "skills": {},
        "versions": {},
        "order": [],
        "source": SOURCE_SHA,
        "cap_micro_cny": CAP,
        "limit": LIMIT,
        "endpoint": runner.site.ENDPOINT,
        "retry": 0,
    }
    for n in ("rental", "airing"):
        p["dev"][n] = questions(n)
        p["skills"][n], p["versions"][n] = pool(raw, n)
    for rep in (1, 2):
        for i in range(32):
            for n, texts in p["skills"].items():
                qid = f"Q{i + 1:02}"
                keys = list(texts)
                if rep == 2:
                    keys.reverse()
                for j in range(len(keys)):
                    key = keys[(i + j) % len(keys)]
                    body = runner.site.post(texts[key], p["dev"][n][qid]["question"])
                    require(not runner.site.UNSAFE.search(canonical(body)), "unsafe body")
                    p["order"].append((rep, n, qid, key, digest(body)))
    require(
        len(p["order"]) == LIMIT and set(Counter(x[-1] for x in p["order"]).values()) == {2},
        "invalid plan",
    )
    return p


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    spec = plan()
    print(digest(spec), flush=True)
    if args.live_plan_sha:
        require(
            digest(spec) == args.live_plan_sha and not ARCHIVE.exists(), "plan drift or already run"
        )
        asyncio.run(runner.live(spec, out=OUT, archive=ARCHIVE))
