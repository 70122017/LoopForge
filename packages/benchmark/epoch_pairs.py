"""ABC replication with prospective paired acceptance of every adopted slow update."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
from pathlib import Path

from packages.benchmark import epoch_repeat as previous
from packages.benchmark import epoch_review
from packages.benchmark.epoch_cases import COURSE, PRINT, course, printing
from packages.benchmark.epoch_study import (
    ROOT,
    changes,
    check_skillopt,
    conduct,
    digest,
    require,
    slow_versions,
)
from packages.benchmark.materials import canonical, load

RUNS = previous.RUNS.with_name("epoch-03")
EVIDENCE = previous.EVIDENCE.with_name("epoch-pairs")
PARENT_PLAN = "a9f2f7b2199f818d25cade5548af3e82c3aa0aca4b7747ec0de9799350a12f0a"
NEW = {
    "course": [
        (
            "联培项目候选清单｜先修记录 {2}｜当前{3}｜保留席适用性 {4}｜{0}｜学籍 {1}｜账单 {5}｜消息偏好 {6}",
            "01P77000 01P77101 01E88010 01E88100",
        ),
        (
            "工作坊准入核查。报名人{1}，{2}；账单{5}。尊重其{6}的决定。名额状况是{3}，{4}。系统显示{0}。",
            "01U73110 00F87000 00E72011 01F75001",
        ),
        (
            "学员退出后销号检查。原缴费情况为{5}，消息栏为{6}。当前{0}。档案中{4}、{2}、{1}。班级{3}。",
            "11P77011 10F72100 11U83110 11E81001",
        ),
        (
            "实习基地报到记录：{3}；{0}；{5}。学员资格卡登记{4}，{1}、{2}。联络方式限制为{6}。",
            "01P72001 01P83110 01E81000 01E74111",
        ),
        (
            "扩招截止后的补位单。意愿 {6}，申请状态 {0}，课程要求 {2}，费用 {5}，核验 {1}，席位权益 {4}，总余量 {3}。",
            "01P00000 01E00110 01E70001 01P85100",
        ),
    ],
    "print": [
        (
            "包装标签验收单。执行{2}，{4}。签单结果{3}；现场复点{0}。最新质量汇报为{1}。",
            "71/70/4/2/1/3/1/S/1 68/70/2/4/2/2/1/S/0 63/68/3/5/2/3/1/S/1 73/72/3/1/1/3/1/S/0",
        ),
        (
            "展台折页生产清单：数量 {0} / 客户 {3} / 包装 {2} / 检查 {1} / 速度 {4}。",
            "72/65/0/0/0/0/6/S/0 69/67/4/3/2/2/5/S/1 64/62/3/1/1/1/3/S/1 70/74/3/4/2/1/4/S/0",
        ),
        (
            "客户确认环节记录 {3}。厂内按{2}排产，交接本上登记{0}，标注{4}。本班次合并检查数据为{1}。",
            "67/65/4/2/1/2/3/W/1 81/81/0/0/0/0/1/W/0 79/80/3/2/1/4/4/W/1 75/78/1/3/0/2/1/W/0",
        ),
        (
            "终止结算复查，客户变更为{3}。作业批次{0}，{4}，{2}。最后质检显示{1}。",
            "76/71/3/2/1/1/6/B/1 78/80/4/4/3/0/1/C/0 66/66/0/0/0/0/5/B/0 68/62/2/1/1/2/1/C/1",
        ),
        (
            "巡检员记录{1}。合同量及实物登记为{0}。调度批准{4}，产线采用{2}。目前订单{3}。",
            "64/64/4/4/4/4/6/S/1 82/78/0/0/0/0/4/S/0 69/70/4/5/2/2/1/S/0 77/81/5/3/2/3/5/S/1",
        ),
    ],
}


def protocol():
    spec = previous.protocol()
    require(digest(spec) == PARENT_PLAN, "parent plan changed")
    record = json.loads(gzip.decompress((previous.EVIDENCE / "receipts.json.gz").read_bytes()))
    require(digest(record["plan"]) == PARENT_PLAN, "wrong previous run")
    for name, p in spec["tasks"].items():
        # Only retrieve historical training texts. Never select by acceptance score.
        prior = {}
        for tag, r in record["results"][name]["search"].items():
            for label, text in slow_versions(r, p["seed"]).items():
                prior[f"prior-{tag}-{label}"] = text
        require(len(prior) == 2, "expected one historical adoption")
        p["prior_pairs"] = prior
        p["protection_audit"] = True
        families = (COURSE if name == "course" else PRINT) + previous.NEW[name]
        used = {x for _, codes in families for x in codes.split()}
        require(len(NEW[name]) == 5, "family count")
        for i, (template, codes) in enumerate(NEW[name]):
            require(len(codes.split()) == 4, "family size")
            for j, code in enumerate(codes.split(), 1):
                require(code not in used, f"duplicate case {code}")
                used.add(code)
                fields, answer = (course if name == "course" else printing)(code)
                p["cases"][f"T{4 * i + j:02}"] = {
                    "partition": "locked_test",
                    "family_id": f"{name}-third-{i}",
                    "question": template.format(*fields),
                    "expected_answer": canonical(answer),
                }
        require(len({v["question"] for v in p["cases"].values()}) == 52, "duplicate question")
    spec.update(
        replication="paired-03",
        paired_slow=True,
        max_micro=28_000_000,
        max_micro_per_test_task=2_000_000,
        max_requests=5400,
        parent_plan=PARENT_PLAN,
        extra="Freeze all adopted slow parent/child pairs (including prior run), exact working texts, deduplicate globally per task. No post-test selection.",
    )
    return spec


def audit(record):
    report = previous.audit(record, protocol)
    for n, g in record["results"].items():
        texts = g["frozen"]["texts"]
        tests = g["test"]["rows"]
        pairs = {}
        for label, before in texts.items():
            if not label.endswith("-parent"):
                continue
            key = label.removesuffix("-parent")
            after = texts[key + "-child"]
            one, two = tests[digest(before)], tests[digest(after)]
            pairs[key] = {
                "parent_sha": digest(before),
                "child_sha": digest(after),
                "before": sum(r["ok"] for r in one.values()),
                **changes(one, two),
            }
        d = report["tasks"][n]
        require(
            len(pairs)
            == 1
            + sum(t["decision"] == "accepted" for r in d["runs"].values() for t in r["slow_pairs"]),
            "missing paired acceptance",
        )
        d["adoptions"] = pairs
    return report


async def run():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", metavar="PLAN_HASH")
    mode.add_argument("--export", action="store_true")
    mode.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = protocol()
    check_skillopt()
    print("protocol", digest(spec), flush=True)
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(spec) and not RUNS.exists() and not EVIDENCE.exists(),
            "repeated run or drift",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project credential",
        )
        RUNS.mkdir(mode=0o700, parents=True, exist_ok=False)
        await conduct(RUNS, spec, key, "live")
        return
    if args.replay or args.export:
        record = (
            epoch_review.collect(RUNS, protocol)
            if args.export
            else json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes()))
        )
        report = audit(record)
        if args.export:
            epoch_review.export(record, report, EVIDENCE)
        else:
            require(digest(report) == digest(load(EVIDENCE / "summary.json")), "summary changed")
            await epoch_review.replay(record, original=False)
        print(report["totals"])
        return
    with tempfile.TemporaryDirectory() as root:
        await conduct(Path(root), spec, "offline", "mock")
        print("offline only", audit(epoch_review.collect(Path(root), protocol))["totals"])


if __name__ == "__main__":
    asyncio.run(run())
