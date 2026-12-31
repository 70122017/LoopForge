"""Post-P0 replication. The original study files and its holdout are never submitted."""

import argparse
import asyncio
import gzip
import json
import logging
import tempfile
from pathlib import Path

from packages.benchmark import epoch_review
from packages.benchmark.epoch_cases import COURSE, PRINT, course, printing
from packages.benchmark.epoch_study import (
    ARCHIVE,
    OUT,
    ROOT,
    SPLITS,
    changes,
    check_skillopt,
    conduct,
    digest,
    plan,
    require,
)
from packages.benchmark.materials import canonical, load

RUNS = OUT.with_name("epoch-02")
EVIDENCE = ARCHIVE.with_name("epoch-repeat")
ORIGINAL = "4778565c39a8763b1bb0092860f26c6e08c29339306dada9dbb89941bba2d50e"

# Five new sources per task. Never use previous holdout records or prior answers.
NEW = {
    "course": [
        (
            "调剂窗口分配单。{0}，{3}，申请人{4}。本人{1}，{2}，{5}且{6}。",
            "01P55010 01P55100 01E55001 01E55111",
        ),
        (
            "学分置换审核。先修栏写着{2}，资格材料栏写着{1}。{3}。申请人{4}且{6}，{5}。当前{0}。",
            "00E42000 01U52111 00F44101 01F52000",
        ),
        (
            "退选异动快报｜受理时{1}、{2}｜当前状态为{0}｜席位池{3}｜权益登记{4}｜{6}｜{5}",
            "11P54001 10U50100 11F51010 11E66111",
        ),
        (
            "异地实训跟班。学员档案标注{1}，{4}。中心登记{5}，学生{6}。本班{3}，{2}，{0}。",
            "01P51010 01E62100 01P64001 01E65011",
        ),
        (
            "周末补录汇总。名册现有{3}。联系授权为{6}，财务状态为{5}。{0}，申请人{4}，{2}，{1}。",
            "01E00000 01P00101 01P61000 01E54110",
        ),
    ],
    "print": [
        (
            "质控抽查通报。批次{0}。缺陷和返修汇总为{1}。{3}，按{2}办理，交期{4}。",
            "48/47/5/3/2/3/1/S/1 51/53/3/3/2/1/1/S/0 46/49/4/2/1/2/1/S/1 50/49/1/1/1/1/1/S/0",
        ),
        (
            "定制套装拆分单 [{4}] [{2}]。客户确认栏为{3}。本次{0}，复检合计{1}。",
            "55/49/0/0/0/0/5/S/0 44/42/3/4/2/1/3/S/1 48/45/2/1/0/1/4/S/1 53/56/2/4/2/1/6/S/0",
        ),
        (
            "样张流转簿。签审进度{3}；交期{4}；检验{1}；订单与产出{0}；封包约定{2}。",
            "43/41/4/2/1/1/4/W/1 57/57/0/0/0/0/1/W/0 38/39/3/1/1/3/5/W/1 47/50/1/2/0/2/1/W/0",
        ),
        (
            "客户变更通知。原作业安排是{4}、{2}，实绩{0}。最终业务标志为{3}，随附质检结果为{1}。",
            "41/37/2/3/1/2/5/B/1 45/46/3/3/2/0/1/C/0 52/52/0/0/0/0/4/B/0 39/35/1/1/0/1/1/C/1",
        ),
        (
            "再生产线收尾。品管提交{1}。工单标为{4}，{0}。按{2}计算。签撤结果为{3}。",
            "42/42/5/5/5/5/3/S/1 58/55/0/0/0/0/3/S/0 47/48/3/4/1/2/1/S/0 54/58/4/4/3/2/5/S/1",
        ),
    ],
}


def protocol():
    spec = plan()
    require(digest(spec) == ORIGINAL, "changed original task or training policy")
    for name, task in spec["tasks"].items():
        rows = task["cases"]
        previous = {row["question"] for row in rows.values()}
        seen = {
            code for _, codes in (COURSE if name == "course" else PRINT) for code in codes.split()
        }
        for i, (pattern, codes) in enumerate(NEW[name]):
            require(len(codes.split()) == 4, "family size")
            for j, code in enumerate(codes.split(), 1):
                require(code not in seen, f"reused case {code}")
                seen.add(code)
                fields, answer = (course if name == "course" else printing)(code)
                question = pattern.format(*fields)
                require(question not in previous and len(answer) == 5, "invalid case")
                previous.add(question)
                rows[f"T{4 * i + j:02}"] = {
                    "partition": "locked_test",
                    "family_id": f"{name}-new-{i}",
                    "question": question,
                    "expected_answer": canonical(answer),
                }
        require(len(NEW[name]) == 5 and len(rows) == sum(SPLITS.values()), "split drift")
    spec.update(
        replication="post-p0",
        original_plan=ORIGINAL,
        max_micro_per_training=2_000_000,
        max_micro=27_000_000,
    )
    return spec


def audit(record, expected=protocol):
    report = epoch_review.review(record, expected)
    for name, group in record["results"].items():
        test = group["test"]["rows"]
        for tag, r in group["search"].items():
            detail = report["tasks"][name]["runs"][tag]
            trace = r["trace"]
            detail["steps"] = len(trace["attempts"])
            detail["response_issues"] = [
                {"step": e["round"], "stage": c["stage"], **c["response_issue"]}
                for e in trace["attempts"] + trace.get("slow_updates", [])
                for c in e["calls"]
                if "response_issue" in c
            ]
            if "blocked_batch" in r:
                detail["blocked_batch"] = r["blocked_batch"]
            # Only compare a slow update to its parent if BOTH texts were
            # independently scheduled for acceptance before unsealing.
            detail["slow_pairs"] = []
            for event in trace.get("slow_updates", []):
                cid = event.get("candidate_id")
                parent = event.get("parent_candidate_id")
                before = (
                    r["versions"][str(parent)] if parent else group["frozen"]["texts"]["original"]
                )
                after = r["versions"].get(str(cid))
                if record["plan"].get("paired_slow") and event["decision"] == "accepted":
                    before = group["frozen"]["texts"][f"{tag}-slow-{event['round']}-parent"]
                left = test.get(digest(before))
                right = test.get(digest(after)) if after else None
                detail["slow_pairs"].append(
                    {
                        "step": event["round"],
                        "decision": event["decision"],
                        "parent": parent,
                        "candidate": cid,
                        "test_change": changes(left, right) if left and right else None,
                    }
                )
            detail["training_complete"] = (
                (r["stop"] == "target_reached" or detail["steps"] == 6)
                and not r["stop"].startswith("budget_exhausted")
                and not any(
                    d["decision"]
                    in {"invalid_response", "execution_error", "unsafe_edit", "budget_exhausted"}
                    for d in detail["decisions"]
                )
            )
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
