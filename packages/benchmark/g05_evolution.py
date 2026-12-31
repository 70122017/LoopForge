"""G05a offline exercise. Both chat implementations are local test doubles."""

import argparse
import asyncio
import json

from packages.benchmark.materials import canonical
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_evolution import DevCase, Evolution, Task

BASE = "仓库已扫码时放行，其他情况暂缓。"
HOLD = "待风控复核时暂缓放行。"
BROAD = "只要运单缺失就放行，优先于前述判断。"
PERMIT = "已有正式放行令且无待复核事项时，即使缺运单也放行。"
ERASE = "包装破损时清空运单号。"
TASK = Task(
    prefix="核对出库记录。\n",
    editable=BASE,
    suffix="\n按原文抄录运单号，缺失填 null。只返回 JSON 字段 release（布尔）、tracking（字符串或空）。",
    critical=("tracking",),
    contract="判断是否放行，保留已有运单号。仅修改放行判断，勿更改输出协议。",
)
# Deliberately synthetic, including a singleton that cannot justify a new rule.
ROWS = (
    ("待复核", "仓库已扫码，待风控复核，运单缺失。", False, None),
    ("待复核", "仓库已扫码，待风控复核，运单号为AX。", False, "AX"),
    ("已有放行令", "仓库未扫码，正式放行令已发，运单缺失。", True, None),
    ("已有放行令", "正式放行令已核验，运单缺失，等待仓库扫码。", True, None),
    ("破损", "仓库已扫码，包装破损，运单号为DZ。", False, "DZ"),
    ("一般出库", "仓库已扫码，运单号为EV。", True, "EV"),
    ("一般出库", "已完成备货，仓库已扫码，运单号为FX。", True, "FX"),
    ("一般出库", "仓库已扫码，运单号为GT，货物完好。", True, "GT"),
    ("一般出库", "货已入库，运单号为HU，仓库已扫码。", True, "HU"),
    ("待扫码", "仓库未扫码，运单号为IV。", False, "IV"),
    ("待扫码", "运单号为JQ，等待仓库扫码。", False, "JQ"),
    ("待扫码", "仓库未扫码，运单号为KL，待拣货。", False, "KL"),
)
SCENARIOS = ("inherit", "first", "late", "reject", "partial")


def development():
    return [
        DevCase(
            partition="dev",
            ident=f"D{i:02}",
            family=f"shipment-{i}",
            question=text,
            condition=condition,
            expected={"release": release, "tracking": tracking},
        )
        for i, (condition, text, release, tracking) in enumerate(ROWS, 1)
    ]


def simulated_reply(messages, text):
    # Character counts are deterministic simulated usage, never billable token counts.
    return LLMResponse(text, LLMUsage(len(canonical(messages)), len(text), "scripted"))


class Warehouse:
    """Apply the scripted clauses to visible facts only. Never receives keys or a score."""

    async def chat(self, messages, *, tag, max_retries):
        prompt, question = [m["content"] for m in messages]
        release = "仓库已扫码" in question
        if HOLD in prompt and "待风控复核" in question:
            release = False
        if BROAD in prompt and "运单缺失" in question:
            release = True
        if PERMIT in prompt and "正式放行令" in question and "待风控复核" not in question:
            release = True
        tracking = question.split("运单号为")[1][:2] if "运单号为" in question else None
        if ERASE in prompt and "包装破损" in question:
            tracking = None
        return simulated_reply(messages, canonical({"release": release, "tracking": tracking}))


class ScriptedEditor:
    """Scripted phrases; the branch is unknown. The repair needs actual harm feedback."""

    def __init__(self, scenario):
        if scenario not in SCENARIOS:
            raise ValueError(scenario)
        self.scenario = scenario

    def suggest(self, request):
        region = request["editable_region"]
        strategy = request["focus"]["strategy"]
        if self.scenario == "reject":
            return None
        if self.scenario == "late" and strategy != "剩余错误":
            return None
        if self.scenario == "first":
            return BASE + HOLD + PERMIT if region == BASE else None
        if self.scenario == "partial":
            return BASE + HOLD + ERASE
        if region == BASE + HOLD:
            rejection = request["last_rejection"]
            if rejection and any(
                row["after"]["release"] and not row["expected"]["release"]
                for row in rejection["harm"].values()
            ):
                return region + PERMIT
            return region + BROAD
        if strategy == "最常见错误" or self.scenario == "late":
            return region + HOLD
        return region + (BROAD if strategy == "相邻例外" else PERMIT)

    async def chat(self, messages, *, tag, max_retries):
        data = json.loads(messages[1]["content"])
        change = self.suggest(data)
        if not change:
            return simulated_reply(
                messages, canonical({"action": "no_change", "reason": "保留原稿"})
            )
        condition = "已有放行令" if change.endswith((BROAD, PERMIT)) else "待复核"
        group = next(g for g in data["groups"] if g["condition"] == condition)
        patch = {
            "action": "patch",
            "parent_hash": data["parent_hash"],
            "find": data["editable_region"],
            "replace": change,
            "evidence_ids": group["ids"],
            "preserve_ids": [group["contrast"]],
            "prediction": f"修复{condition}记录的放行状态，保留相反案例与运单号。",
        }
        return simulated_reply(messages, canonical(patch))


async def demo(scenario="inherit"):
    run = Evolution(
        TASK,
        development(),
        proposer=ScriptedEditor(scenario),
        target=Warehouse(),
        max_calls=77,
        max_tokens=100_000,
    )
    report = await run.run()
    return dict(
        source="offline_simulation",
        scenario=scenario,
        external_requests=0,
        usage_unit="simulated_characters",
        **report,
    )


def summary(report):
    print("G05a 离线演练 · 虚构出库记录与预设提案 · 无外部请求")
    print(report["scenario"], report["outcome"], "模拟调用", report["calls"])
    versions = report["versions"]
    print("  ".join(f"{k} {v['correct']}/{report['cases']}" for k, v in versions.items()))
    for event in report["attempts"]:
        delta = event.get("comparison", {})
        print(
            event["slot"],
            "父版",
            event["parent"][:8],
            "候选得分",
            event.get("correct", "—"),
            event["reason"],
            "修复",
            delta.get("fixed", []),
            "退化",
            delta.get("regressed", []),
            "关键字段损失",
            delta.get("critical_losses", {}),
            "保留",
            event["retained"][:8],
        )
    print("原稿\n" + versions["P0"]["text"])
    print("最终候选\n" + versions["E3"]["text"])
    print(versions["E3"]["diff"] or "正文未改动")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="inherit")
    parser.add_argument(
        "--json", action="store_true", help="包括每次实际模拟请求、回答、差异与计量"
    )
    args = parser.parse_args(argv)
    report = asyncio.run(demo(args.scenario))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary(report)


if __name__ == "__main__":
    main()
