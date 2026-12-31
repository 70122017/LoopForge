"""Reusable G05a development + public regression suite, no network or private splits."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from itertools import combinations, zip_longest
from pathlib import Path
from typing import Literal

from pydantic import Field

from packages.benchmark.g05_evolution import simulated_reply
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import (
    DevCase,
    Strict,
    Task,
    Text,
    Version,
    compare,
    grade,
)
from packages.optimizers.instruction_rules import (
    ANALYZE,
    HYPOTHESES,
    Observation,
    RuleEvolution,
    Vocabulary,
)

DEFAULT = Path(__file__).resolve().parents[2] / "examples/benchmark/g05_rules/suite.json"
Row = tuple[Text, dict[Text, Text], Text]
TOKEN = r"[\w-]+"
CLAUSE = re.compile(rf"若({TOKEN}={TOKEN}(?:且{TOKEN}={TOKEN})*)，则({TOKEN})。")
FALLBACK = re.compile(rf"其余({TOKEN})。")
STRATEGIES = ("B", "B2", "C")


class Fixture(Strict):
    name: Text
    carrier: Literal["prompt", "skill"]
    goal: Text
    facts: dict[Text, tuple[Text, ...]]
    group_by: Text
    field: Text
    actions: tuple[Text, ...]
    editable: Text
    dev: list[Row] = Field(min_length=1)
    regression: list[Row] = Field(min_length=1)


class Suite(Strict):
    version: Literal["g05-rules-dev-v1"]
    tasks: list[Fixture] = Field(min_length=1)


def read_suite(path=DEFAULT):
    # Reject duplicate keys before strict JSON-mode validation (arrays -> tuples).
    data = load(path)
    suite = Suite.model_validate_json(canonical(data))
    if len({f.name for f in suite.tasks}) != len(suite.tasks):
        raise ValueError("重复的任务名")
    return suite


def extract(question):
    return {
        k: Observation(value=v, quote=canonical(k) + ":" + canonical(v))
        for k, v in json.loads(question).items()
        if k != "count" and v is not None
    }


def decide(region, attrs):
    """Interpret only the public, limited Chinese grammar. No access to the training table."""
    remaining = region
    while clause := CLAUSE.match(remaining):
        pairs = [term.split("=") for term in clause[1].split("且")]
        if all(attrs.get(k) == v for k, v in pairs):
            return clause[2]
        remaining = remaining[clause.end() :]
    if default := FALLBACK.fullmatch(remaining):
        return default[1]
    raise ValueError("正文不符合离线规则语法")


def material(f: Fixture):
    if f.group_by not in f.facts or "count" in f.facts or f.field == "count":
        raise ValueError("非法字段配置")
    for token in [*f.facts, *f.actions, *(v for values in f.facts.values() for v in values)]:
        if not re.fullmatch(TOKEN, token) or "且" in token:
            raise ValueError("模拟语法仅支持不含连接词的枚举值")
    remaining = f.editable
    while clause_match := CLAUSE.match(remaining):
        terms = [t.split("=") for t in clause_match[1].split("且")]
        if (
            clause_match[2] not in f.actions
            or len(dict(terms)) != len(terms)
            or any(v not in f.facts.get(k, ()) for k, v in terms)
        ):
            raise ValueError("原稿条件或动作与声明不符")
        remaining = remaining[clause_match.end() :]
    default = FALLBACK.fullmatch(remaining)
    if not default or default[1] not in f.actions:
        raise ValueError("原稿缺少有效默认动作")
    prefix = (
        "---\nname: review\n---\n" if f.carrier == "skill" else ""
    ) + "按顺序匹配，命中即停。\n"
    task = Task(
        contract=f.goal,
        prefix=prefix,
        editable=f.editable,
        suffix=f"\n只返回 JSON，动作字段为 {f.field}，照录 count。",
        critical=(f.field, "count"),
        allowed_literals=f.actions,
    )
    vocabulary = Vocabulary(facts=f.facts, actions={f.field: f.actions})
    dev, probes, seen = [], {}, set()
    for split, records in (("dev", f.dev), ("regression", f.regression)):
        for n, (source, attrs, label) in enumerate(records, 1):
            signature = canonical(attrs)
            if (
                attrs.keys() != f.facts.keys()
                or signature in seen
                or label not in f.actions
                or any(v not in f.facts[k] for k, v in attrs.items())
            ):
                raise ValueError("重复输入或非法枚举值")
            seen.add(signature)
            # Copying a numeric field is an invariant unrelated to rule discovery.
            count = 1 + n % 4
            question = canonical({**attrs, "count": count})
            expected = {f.field: label, "count": count}
            if split == "dev":
                dev.append(
                    DevCase(
                        partition="dev",
                        ident=f"D{n:02}",
                        family=source,
                        question=question,
                        condition=attrs[f.group_by],
                        expected=expected,
                    )
                )
            else:
                probes[f"P{n:02}"] = (source, question, expected)
    if {c.family for c in dev} & {v[0] for v in probes.values()}:
        raise ValueError("开发与回归来源重叠")
    return task, vocabulary, dev, probes


class LocalTarget:
    def __init__(self, task):
        self.task = task

    async def chat(self, messages, *, tag, max_retries):
        system, question = (msg["content"] for msg in messages)
        if not system.startswith(self.task.prefix) or not system.endswith(self.task.suffix):
            raise ValueError("正文越过编辑边界")
        region = system[len(self.task.prefix) : -len(self.task.suffix)]
        data = json.loads(question)
        output = {self.task.critical[0]: decide(region, data), "count": data["count"]}
        return simulated_reply(messages, canonical(output))


def alternatives(packet):
    """Mine short conjunctions shared by the cited failures, with no branch or answer-key lookup."""
    rows = {c["id"]: c for c in packet["cases"]}
    width = {"最常见错误": 1, "相邻例外": 2, "剩余错误": 3}[packet["focus"]["strategy"]]
    for g in packet["groups"]:
        if not g["eligible"] or g["field"] not in packet["vocabulary"]["actions"]:
            continue
        evidence = [rows[i] for i in g["ids"]]
        first, field = evidence[0], g["field"]
        common = [
            (k, obs["value"])
            for k, obs in first["facts"].items()
            if all(r["facts"].get(k, {}).get("value") == obs["value"] for r in evidence)
        ]
        common.sort(key=lambda kv: (kv[1] != g["condition"], kv[0]))
        # The same breadth schedule is used for both R and E. Each edit may cover every group.
        options = []
        for size in sorted(range(1, min(3, len(common)) + 1), key=lambda n: abs(n - width)):
            for terms in combinations(common, size):
                options.append(
                    {
                        "field": field,
                        "from": first["actual"][field],
                        "to": first["expected"][field],
                        "otherwise": "keep_parent",
                        "all_of": dict(terms),
                        "evidence_ids": g["ids"],
                        "preserve_ids": [r["id"] for r in rows.values() if r["passed"]],
                    }
                )
        if options:
            yield options


def risky(rule, row):
    return (
        row["actual"][rule["field"]] == rule["from"]
        and row["expected"][rule["field"]] != rule["to"]
        and all(row["facts"].get(k, {}).get("value") == v for k, v in rule["all_of"].items())
    )


def clause(rule):
    conditions = "且".join(f"{k}={v}" for k, v in sorted(rule["all_of"].items()))
    return f"若{conditions}，则{rule['to']}。"


class LocalEditor:
    """Deterministic development heuristics, not a model or a claim of real-world quality."""

    async def chat(self, messages, *, tag, max_retries):
        system, content = (m["content"] for m in messages)
        packet = json.loads(content)
        groups = list(alternatives(packet))
        if system == HYPOTHESES:
            interleaved = [r for group in zip_longest(*groups) for r in group if r]
            reply = {"rules": interleaved[:3]}
        elif system == ANALYZE:
            # Simulate free analysis by searching for a condition without a known counterexample.
            suggestions = [
                next((r for r in group if not any(risky(r, c) for c in packet["cases"])), group[0])
                for group in groups
            ]
            reply = {"analysis": canonical(suggestions)}
        else:
            analysis = packet.get("analysis")
            if isinstance(analysis, dict):
                chosen = [r["rule"] for r in analysis["selected"]]
            elif isinstance(analysis, str):
                chosen = json.loads(analysis)
            else:
                chosen = [group[0] for group in groups]
            reply = self.write(packet, chosen)
        return simulated_reply(messages, canonical(reply))

    @staticmethod
    def write(packet, chosen):
        old = packet["editable_region"]
        default = FALLBACK.search(old)
        if not chosen or not default or any(r["from"] != default[1] for r in chosen):
            return {"action": "no_change", "reason": "当前离线写入器只扩充默认分支"}
        clauses = list(dict.fromkeys(clause(r) for r in chosen))
        return {
            "action": "patch",
            "parent_hash": packet["parent_hash"],
            "find": default[0],
            "replace": "".join(clauses) + default[0],
            "evidence_ids": sorted({i for r in chosen for i in r["evidence_ids"]}),
            "preserve_ids": [r["id"] for r in packet["cases"] if r["passed"]],
            "prediction": "保留先前优先级，仅在默认分支新增" + "".join(clauses),
        }


async def regress(task, snapshots, probes, *, focus="E3"):
    # Freeze the winners before reading any public regression scores. No feedback to the editor.
    target = LocalTarget(task)
    cache, versions = {}, {}
    for label, snapshot in snapshots.items():
        key, text = snapshot["hash"], snapshot["text"]
        if key != digest(text.encode()):
            raise ValueError("待复查的版本摘要不符")
        if key not in cache:
            rows = {}
            for ident, (_, question, expected) in probes.items():
                messages = [
                    {"role": "system", "content": text},
                    {"role": "user", "content": question},
                ]
                reply = await target.chat(messages, tag="regression", max_retries=1)
                rows[ident] = grade(reply.content, expected)
            cache[key] = Version("", text, rows)
        versions[label] = cache[key]
    return {
        "partition": "public_regression",
        "cases": len(probes),
        "calls": len(probes) * len(cache),
        "correct": {k: v.correct for k, v in versions.items()},
        "rows": {k: v.rows for k, v in cache.items()},
        "comparisons": {
            f"{focus}-{k}": compare(v, versions[focus], task.critical)
            for k, v in versions.items()
            if k != focus
        },
    }


async def run_fixture(f):
    task, vocabulary, dev, probes = material(f)

    def engine(strategy):
        return RuleEvolution(
            task,
            dev,
            vocabulary=vocabulary,
            extract=extract,
            strategy=strategy,
            target=LocalTarget(task),
            proposer=LocalEditor(),
            max_calls=6 * len(dev) + 10,
            max_tokens=500_000,
        )

    pair = await engine("B").paired()
    if pair["trigger"]:
        keys = {"parent": pair["trigger"]["parent"]}
        keys.update({arm: result["retained"] for arm, result in pair["arms"].items()})
        frozen = {
            arm: {"hash": key, "text": pair["versions"][key]["text"]} for arm, key in keys.items()
        }
        pair["regression"] = await regress(task, frozen, probes, focus="C")
    runs = {}
    for mode in STRATEGIES:
        report = await engine(mode).run()
        report["regression"] = await regress(task, report["versions"], probes)
        runs[mode] = report
    return {"name": f.name, "carrier": f.carrier, "pair": pair, "runs": runs}


def brief(report):
    tasks = []
    for t in report["tasks"]:
        pair = t["pair"]
        runs = {}
        for mode, run in t["runs"].items():
            comparison = run["regression"]["comparisons"]["E3-R3"]
            runs[mode] = {
                "dev": {k: v["correct"] for k, v in run["versions"].items()},
                "regression": run["regression"]["correct"],
                "outcome": run["outcome"],
                "dev_calls": run["calls"],
                "simulated_characters": run["tokens"],
                "regression_calls": run["regression"]["calls"],
                "editor_calls": sum(r["role"] != "g05_answer" for r in run["receipts"]),
                "E3_vs_P0": {
                    k: run["regression"]["comparisons"]["E3-P0"][k]
                    for k in ("fixed", "regressed", "critical_losses")
                },
                "E3_vs_R3": {k: comparison[k] for k in ("fixed", "regressed", "critical_losses")},
                "attempts": [[e["slot"], e["reason"]] for e in run["attempts"]],
            }
        tasks.append(
            {
                "name": t["name"],
                "carrier": t["carrier"],
                "dev_size": t["runs"]["C"]["cases"],
                "regression_size": t["runs"]["C"]["regression"]["cases"],
                "pair": pair["status"],
                "arms": pair["arms"],
                "paired_regression": pair.get("regression", {}).get("correct"),
                "runs": runs,
            }
        )
    paired = [t for t in tasks if t["pair"] == "paired"]
    totals = {
        "tasks": len(tasks),
        "paired": len(paired),
        "complete_repairs": {
            k: sum(t["arms"][k]["complete_repair"] for t in paired) for k in STRATEGIES
        },
        "cumulative": {
            k: sum(t["runs"][k]["outcome"] == "cumulative" for t in tasks) for k in STRATEGIES
        },
        "net_regression_wins_over_R3": {
            k: sum(
                t["runs"][k]["regression"]["E3"] > t["runs"][k]["regression"]["R3"] for t in tasks
            )
            for k in STRATEGIES
        },
    }
    return {**{k: v for k, v in report.items() if k != "tasks"}, "totals": totals, "tasks": tasks}


async def run_suite(path=DEFAULT):
    suite = read_suite(path)
    report = {
        "source": "deterministic_local_rules",
        "usage_unit": "simulated_characters",
        "external_requests": 0,
        "independent_acceptance": False,
        "version": suite.version,
        "implementation": {
            p.name: digest(p.read_bytes())
            for p in (
                Path(__file__),
                Path(__file__).with_name("g05_evolution.py"),
                *(
                    Path(__file__).resolve().parents[1] / "optimizers" / name
                    for name in (
                        "instruction_evolution.py",
                        "instruction_repair.py",
                        "instruction_rules.py",
                    )
                ),
            )
        },
        "fixture_hash": digest(suite.model_dump(mode="json")),
        "tasks": [await run_fixture(f) for f in suite.tasks],
    }
    for t in report["tasks"]:
        for run in [t["pair"], *t["runs"].values()]:
            for rec in run["receipts"]:
                rec.pop("elapsed_ms")
    report["trace_hash"] = digest(report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT)
    parser.add_argument("--json", action="store_true", help="输出完整逐题答卷、提案与计量")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--out", type=Path, help="新建运行目录，存放完整记录和摘要")
    mode.add_argument("--verify", type=Path, help="重新计算，逐项核对已有运行记录")
    args = parser.parse_args(argv)
    report = asyncio.run(run_suite(args.suite))
    summary = brief(report)
    if args.verify:
        for name, data in (("trace", report), ("summary", summary)):
            if digest(load(args.verify / f"{name}.json")) != digest(data):
                parser.error(f"{name} 与当前执行不一致，检查材料、实现和结果是否变动")
        if not args.json:
            print("回放一致")
    if args.out:
        args.out.mkdir(parents=True, exist_ok=False)
        for name, data in (("trace", report), ("summary", summary)):
            (args.out / f"{name}.json").write_text(canonical(data) + "\n", encoding="utf-8")
    if args.json:
        print(canonical(report))
        return
    print("G05a · 本地规则模拟 · 外部请求 0 · 公开回归，不作独立验收")
    for t in summary["tasks"]:
        print(t["name"], t["pair"], "开发", t["dev_size"], "回归", t["regression_size"])
        if t["arms"]:
            print("同一失败稿后的保留成绩", {k: v["correct"] for k, v in t["arms"].items()})
            print("配对保留版的公开回归", t["paired_regression"])
        for mode, r in t["runs"].items():
            print(
                mode,
                r["outcome"],
                "开发",
                r["dev"],
                "回归",
                r["regression"],
                "模拟调用",
                r["dev_calls"],
            )
    print("记录摘要", report["trace_hash"])


if __name__ == "__main__":
    main()
