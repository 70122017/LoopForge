"""Aggregate scored trials and compare paired outcomes without dropping gaps."""

from collections import Counter, defaultdict
from math import ceil

from .execution import TOKEN_FIELDS
from .grading import SIDES
from .materials import GROUPS, SOURCE

COMPARISONS = {
    "B-A": "Prompt 改版",
    "C-A": "整套 Harness",
    "D-C": "挂载 Skill",
    "E-D": "更换 Skill",
}
LABELS = {
    (True, True): "kept",
    (False, True): "fixed",
    (True, False): "regressed",
    (False, False): "failed",
}


def ratio(a, b):
    return a / b if b else None


def paired(old, new, planned):
    counts = Counter()
    changes = []
    for key in sorted(planned):
        before, after = old.get(key), new.get(key)
        name = LABELS.get((before, after), "missing")
        counts[name] += 1
        if name in {"fixed", "regressed", "missing"}:
            changes.append({"case_id": key[0], "repeat": key[1], "outcome": name})
    n = len(planned) - counts["missing"]
    return {
        **{k: counts[k] for k in [*LABELS.values(), "missing"]},
        "paired": n,
        "coverage": ratio(n, len(planned)),
        "net_pp": ratio(100 * (counts["fixed"] - counts["regressed"]), n),
        "changes": changes,
    }


def task_metrics(scores):
    result = {}
    for side in SIDES:
        counts = Counter()
        for s in scores:
            if "levels" in s:
                counts.update(s["levels"][side])
        tp, fp, fn = (counts[k] for k in ("tp", "fp", "fn"))
        result[side] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "f1": ratio(2 * tp, 2 * tp + fp + fn),
            "rank_mae": ratio(counts["absolute_error"], counts["rank_pairs"]),
        }
    office = [s for s in scores if "fields" in s]
    result["minutes"] = {
        "invented_amounts": sum(s["invented_amounts"] for s in office),
        "field_accuracy": {
            k: ratio(sum(s["fields"][k] for s in office), len(office))
            for k in ("initial_price", "agreed_price", "status")
        },
    }
    return result


def group_metrics(rows, repeats):
    done = [r for r in rows if r["score"]["passed"] is not None]
    scores = [r["score"] for r in done]
    observations = [r["response"] for r in done]
    n = len(done)
    wins = sum(s["passed"] for s in scores)
    trials = defaultdict(list)
    for row in done:
        trials[row["case_id"]].append((row["repeat"], row["score"]["passed"]))
    complete = [v for v in trials.values() if len(v) == repeats]
    latency = sorted(o["latency_ms"] for o in observations)
    costs = [o["cost"] for o in observations]
    cost = sum(costs) if costs and None not in costs else None
    calls = sum(o["calls"] for o in observations)
    statuses = Counter(r["response"]["status"] for r in rows)
    mounted = [o for o in observations if o["skill_mounted"]]
    return {
        "planned": len(rows),
        "executed": n,
        "successes": wins,
        "pass_rate": ratio(wins, n),
        "answer_pass_rate": ratio(sum(s["answer_passed"] for s in scores), n),
        "tool_violations": sum(s["tools"]["passed"] is False for s in scores),
        "unknown_traces": sum(s["tools"]["passed"] is None for s in scores),
        "coverage": ratio(n, len(rows)),
        "not_run": statuses["not_run"],
        "unavailable": statuses["unavailable"],
        "reasons": dict(
            Counter(
                r["response"]["reason"] or r["score"]["reason"]
                for r in rows
                if not r["score"]["passed"]
            )
        ),
        "first_pass_rate": ratio(
            sum(v for runs in trials.values() for i, v in runs if i == 1),
            sum(i == 1 for runs in trials.values() for i, _ in runs),
        ),
        "first_success_repeat": {
            cid: min((i for i, v in runs if v), default=None) for cid, runs in trials.items()
        },
        "complete_cases": len(complete),
        "all_pass_rate": ratio(sum(all(v for _, v in runs) for runs in complete), len(complete)),
        "flip_rate": ratio(sum(len({v for _, v in runs}) > 1 for runs in complete), len(complete))
        if repeats > 1
        else None,
        "p50_ms": latency[ceil(0.5 * n) - 1] if n else None,
        "p95_ms": latency[ceil(0.95 * n) - 1] if n else None,
        "calls": calls,
        "mean_calls": ratio(calls, n),
        **{k: sum(o[k] for o in observations) for k in TOKEN_FIELDS},
        "cost": cost,
        "cost_per_success": ratio(cost, wins) if cost is not None else None,
        "skill": {
            "mounted": len(mounted),
            "read": sum(o["skill_read"] is True for o in mounted),
            "not_read": sum(o["skill_read"] is False for o in mounted),
            "unknown": sum(o["skill_read"] is None for o in mounted),
        },
        **task_metrics(scores),
    }


def summarize(rows, frozen):
    repeats = frozen["config"]["repeats"]
    planned = {(cid, i) for cid in frozen["cases"] for i in range(1, repeats + 1)}
    groups = {}
    by_case = {}
    cases = {}
    for g in GROUPS:
        group = [r for r in rows if r["group"] == g]
        groups[g] = group_metrics(group, repeats)
        by_case[g] = {(r["case_id"], r["repeat"]): r["score"]["passed"] for r in group}
    comparisons = {}
    for pair in COMPARISONS:
        new, old = pair.split("-")
        comparisons[pair] = paired(by_case[old], by_case[new], planned)
    for cid in sorted(frozen["cases"]):
        cases[cid] = {g: [by_case[g].get((cid, i)) for i in range(1, repeats + 1)] for g in GROUPS}
    return {
        "source": SOURCE,
        "external_requests": 0,
        "planned": len(planned) * len(GROUPS),
        "executed": sum(g["executed"] for g in groups.values()),
        "simulated_calls": sum(g["calls"] for g in groups.values()),
        "groups": groups,
        "comparisons": comparisons,
        "cases": cases,
    }


def fmt(value, percent=False):
    if value is None:
        return "—"
    return f"{value:.1%}" if percent else f"{value:.2f}" if isinstance(value, float) else str(value)


def report(summary, rows, frozen):
    lines = [
        "# LoopForge 固定版本评测 · 离线模拟",
        "",
        "**仅验证评测流程。** 所有回答、加载事件、耗时和 Token 均为模拟数据。没有调用真实模型或官方 Harness，不能用分差判断模型能力或预测行情。",
        "",
        f"计划 {summary['planned']} 次，已执行 {summary['executed']} 次，模拟模型调用 {summary['simulated_calls']} 次，外部请求 0 次。未配置价格，费用未知。",
        "",
        "## 五组结果",
        "",
        "|组|执行 / 计划|答案正确率|任务通过率|首次通过率|每次均通过|翻转率|P50 / P95 毫秒|平均调用|输入 / 输出 Token|",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for g, m in summary["groups"].items():
        lines.append(
            f"|{g}|{m['executed']} / {m['planned']}|{fmt(m['answer_pass_rate'], True)}|"
            f"{fmt(m['pass_rate'], True)}|{fmt(m['first_pass_rate'], True)}|"
            f"{fmt(m['all_pass_rate'], True)}|{fmt(m['flip_rate'], True)}|"
            f"{fmt(m['p50_ms'])} / {fmt(m['p95_ms'])}|{fmt(m['mean_calls'])}|"
            f"{m['input_tokens']} / {m['output_tokens']}|"
        )
    lines.extend(
        [
            "",
            "任务通过要求答案正确且符合工具约束。每次均通过和翻转率只统计完成全部重复的题。缓存输入与推理 Token 已计入对应总量。完整用量、首次成功序号及未执行原因见 summary.json。",
            "",
            "## 同题同次对照",
            "",
            "|组别|比较条件|均正确|修复|退化|均错误|缺失|覆盖率|净变化（百分点）|",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for pair, c in summary["comparisons"].items():
        lines.append(
            f"|{pair}|{COMPARISONS[pair]}|{c['kept']}|{c['fixed']}|{c['regressed']}|{c['failed']}|{c['missing']}|{fmt(c['coverage'], True)}|{fmt(c['net_pp'])}|"
        )
    lines.extend(
        [
            "",
            "按题号和重复序号配对，净变化为修复数减退化数后除以有效配对数。同题重复不增加独立样本数。C 与 A 的差异包含工具与多轮交互。所有版本均已冻结，本轮没有搜索或择优。",
            "",
            "## 逐题复查",
            "",
            "按重复序号排列。✓ 通过，× 失败，· 未执行或不可用。holdout 是模拟保留题。",
            "",
            "|题号|划分|A 基础直答|B 改版直答|C 模拟框架|D 加 v1|E 换 v2|",
            "|---|---|---|---|---|---|---|",
        ]
    )
    symbols = {True: "✓", False: "×", None: "·"}
    for cid, c in summary["cases"].items():
        data = "|".join(" ".join(symbols[v] for v in c[g]) for g in GROUPS)
        lines.append(f"|{cid}|{frozen['cases'][cid]['split']}|{data}|")
    lines.extend(
        [
            "",
            "## 业务指标",
            "",
            "支撑和阻力各列命中 / 误报 / 漏报、F1 和同序价格平均绝对误差。价格按值一对一匹配，整题另核对次数、顺序与工具约束。空分母显示为 —。",
            "",
            "|组|支撑|阻力|初报 / 成交 / 状态准确率|应留空却填入的金额数|Skill 读取 / 未读 / 未知|",
            "|---|---|---|---|---|---|",
        ]
    )
    for g, m in summary["groups"].items():
        sides = "|".join(
            f"{s['tp']} / {s['fp']} / {s['fn']} · {fmt(s['f1'])} · {fmt(s['rank_mae'])}"
            for s in [m[k] for k in SIDES]
        )
        office = m["minutes"]
        fields = " / ".join(
            fmt(office["field_accuracy"][k], True)
            for k in ("initial_price", "agreed_price", "status")
        )
        skill = m["skill"]
        reads = (
            f"{skill['read']} / {skill['not_read']} / {skill['unknown']}"
            if skill["mounted"]
            else "—"
        )
        lines.append(f"|{g}|{sides}|{fields}|{office['invented_amounts']}|{reads}|")
    lines.extend(
        [
            "",
            "## 失败与缺失",
            "",
            "按原因归并，括号内为组和重复序号。原始回答与调用明细见 results.jsonl。",
            "",
        ]
    )
    failures = defaultdict(list)
    for row in rows:
        score = row["score"]
        if not score["passed"]:
            reason = row["response"]["reason"] or score["reason"]
            failures[row["case_id"], reason].append(f"{row['group']}{row['repeat']}")
    for (cid, reason), labels in sorted(failures.items()):
        lines.append(f"- {cid} · {reason}（{', '.join(sorted(labels))}）")
    return "\n".join(lines) + "\n"
