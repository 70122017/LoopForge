"""Offline G05a paired repair. No model client, key, validation or holdout input."""

import argparse
import asyncio
import json

from packages.benchmark.g05_evolution import simulated_reply
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import EDITOR, DevCase, Task, Version
from packages.optimizers.instruction_repair import (
    BOUNDARY,
    BOUNDARY_EDITOR,
    PairedRepair,
    repair_feedback,
)

BASE = "默认由一线处理。"
ACCESS = "登录故障仅在全员无法登录时转运维。"
BROAD = "账单问题一律转财务。"
LIMIT = "账单问题仅在已扣款时转财务，未扣款仍由一线处理。"
TASK = Task(
    contract="按工单内容分派，不修改输出格式。",
    prefix="判断工单的负责方。\n",
    editable=BASE,
    suffix="\n只输出 JSON 字段 owner，值为一线、运维或财务。",
    critical=("owner",),
    allowed_literals=("一线", "运维", "财务"),
)
TICKETS = (
    ("登录", "总部全员无法登录。", "运维"),
    ("登录", "西区报告全员无法登录。", "运维"),
    ("账单", "月度账单已扣款，要求核实。", "财务"),
    ("账单", "账单显示已扣款，请退款。", "财务"),
    ("账单", "账单预览，未扣款。", "一线"),
    ("登录", "个人登录密码忘记了。", "一线"),
    ("其他", "需要操作手册。", "一线"),
)
SCENARIOS = ("same", "partial", "repeat", "execution_error", "no_trigger")


def development():
    return [
        DevCase(
            partition="dev",
            ident=f"T{i:02}",
            family=f"source-{i}",
            question=question,
            condition=kind,
            expected={"owner": owner},
        )
        for i, (kind, question, owner) in enumerate(TICKETS, 1)
    ]


class TicketRouter:
    """Scripted interpreter of visible words, never receives an answer key."""

    def __init__(self, execution_error=False):
        self.execution_error = execution_error

    async def chat(self, messages, *, tag, max_retries):
        prompt, question = [m["content"] for m in messages]
        owner = "一线"
        if ACCESS in prompt and "全员无法登录" in question:
            owner = "运维"
        if "账单" in question and (
            BROAD in prompt or (LIMIT in prompt and ("已扣款" in question or self.execution_error))
        ):
            owner = "财务"
        return simulated_reply(messages, canonical({"owner": owner}))


class ScriptedEditor:
    """Prescribed outputs test routing and rollback, never infer relative model quality."""

    def __init__(self, scenario):
        if scenario not in SCENARIOS:
            raise ValueError(scenario)
        self.scenario = scenario

    async def chat(self, messages, *, tag, max_retries):
        packet = json.loads(messages[1]["content"])
        if self.scenario == "no_trigger":
            return simulated_reply(messages, canonical({"action": "no_change", "reason": "不改"}))
        priority = packet["focus"]["priority"]
        groups = packet["groups"]
        replace = BASE + ACCESS + BROAD
        if (
            packet["last_rejection"]
            and priority["condition"] == "账单"
            and priority["counterexamples"]
        ):
            if self.scenario == "partial":
                groups, replace = [priority], BASE + LIMIT
            elif self.scenario != "repeat":
                replace = BASE + ACCESS + LIMIT
        prediction = "预计未扣款仍由一线处理。"
        if messages[0]["content"].endswith(BOUNDARY):
            prediction = "“未扣款仍由一线处理”应保护预览，已扣款才转财务。"
        patch = {
            "action": "patch",
            "parent_hash": packet["parent_hash"],
            "find": packet["editable_region"],
            "replace": replace,
            "evidence_ids": [i for g in groups for i in g["ids"]],
            "preserve_ids": [c["id"] for c in packet["cases"] if c["passed"]],
            "prediction": prediction,
        }
        return simulated_reply(messages, canonical(patch))


async def demo(scenario="same"):
    study = PairedRepair(
        TASK,
        development(),
        proposer=ScriptedEditor(scenario),
        target=TicketRouter(scenario == "execution_error"),
        enum_fields=("owner",),
        max_calls=5 * len(TICKETS) + 4,
        max_tokens=100_000,
    )
    return {
        "source": "scripted_offline",
        "scenario": scenario,
        "external_requests": 0,
        "usage_unit": "simulated_characters",
        **await study.run(),
    }


def replay_dev():
    """Read only the sealed development archive. Construct new messages, never answer them."""
    from packages.benchmark import g05_claims as claims

    frozen = claims.review(claims.RECHECK)
    if digest(frozen) != claims.RECHECK_SEAL:
        raise ValueError("需要已复核的开发存档")
    report = load(claims.RECHECK / "search/evolution.json")
    task, cases = claims.task(), claims.development()
    parent = Version(
        task.editable,
        task.render(task.editable),
        report["results"][report["versions"]["P0"]["hash"]],
    )
    events = {e["slot"]: e for e in report["attempts"]}
    records = {}
    for slot in ("E2", "R2"):
        # Reconstruct each incident in isolation. R2 only diagnoses a cross-condition loss.
        event = events[slot]
        patch = json.loads(event["response"])
        region = parent.region.replace(patch["find"], patch["replace"], 1)
        failed = Version(region, task.render(region), report["results"][event["candidate"]])
        if event["parent"] != parent.key or event["candidate"] != failed.key:
            raise ValueError("存档版本不匹配")
        packet = repair_feedback(
            task,
            cases,
            parent,
            failed,
            patch,
            attempt=3,
            enum_fields=("route",),
        )
        records[slot] = {
            "attribution": packet["last_rejection"]["attribution"],
            "priority": packet["focus"]["priority"]["condition"],
            "groups": [
                {k: g[k] for k in ("condition", "contrast", "retry", "repaired_ids")}
                for g in packet["groups"]
            ],
        }
        if slot == "E2":
            old = events["E3"]["messages"]
            previous = json.loads(old[1]["content"])
            if (
                previous["last_rejection"]["patch"] != patch
                or previous["parent_hash"] != parent.key
            ):
                raise ValueError("历史反馈与失败稿不匹配")
            records[slot]["previous_priority"] = previous["focus"]["priority"]["condition"]
            records[slot]["previous_contrasts"] = [g["contrast"] for g in previous["groups"]]
            body_hash = digest({**claims.EDIT, "messages": old})
            ledger = (claims.RECHECK / "search/usage.jsonl").read_text().splitlines()
            if json.loads(ledger[-1])["request_sha256"] != body_hash:
                raise ValueError("历史请求摘要不匹配")
            records[slot]["previous_request_body"] = body_hash
            records[slot]["new_request_bodies_unsent"] = {
                arm: digest(
                    {
                        **claims.EDIT,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": canonical(packet)},
                        ],
                    }
                )
                for arm, system in (("A", EDITOR), ("B", BOUNDARY_EDITOR))
            }
    return {
        "source": "historical_dev_feedback_only",
        "archive": digest(frozen),
        "external_requests": 0,
        "new_answers": 0,
        "records": records,
    }


def summary(report):
    versions = report["versions"]
    print("G05a 工单离线演练 · 预设改写和作答 · 外部请求 0")
    print("场景", report["scenario"], "状态", report["status"], "模拟调用", report["calls"])
    print("原稿", versions[report["original"]]["correct"], "/", report["cases"])
    for event in report["attempts"]:
        change = event.get("comparison", {})
        print(
            event["slot"],
            event["reason"],
            "修复",
            change.get("fixed", []),
            "退化",
            change.get("regressed", []),
            "保留",
            versions[event["retained"]]["correct"],
            "复用答卷" if event.get("cached") else "",
        )
        if event.get("diff"):
            print(event["diff"])
    for arm, result in report["arms"].items():
        print(
            arm,
            "完整恢复",
            result["complete_repair"],
            "保留正文",
            versions[result["retained"]]["text"],
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scenario", choices=SCENARIOS, default="same")
    mode.add_argument("--replay-dev", action="store_true", help="仅复核本机已封存的开发记录")
    parser.add_argument("--json", action="store_true", help="输出请求、正文差异与逐题记录")
    args = parser.parse_args(argv)
    if args.replay_dev:
        print(json.dumps(replay_dev(), ensure_ascii=False, indent=2))
        return
    report = asyncio.run(demo(args.scenario))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary(report)


if __name__ == "__main__":
    main()
