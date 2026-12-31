"""Local, approval-only explanation of frozen strict JSON results. Never changes scores."""

from typing import Literal

from pydantic import Field

from packages.evaluation.skill_bundle import Strict, encode, parse


class Risk(Strict):
    name: str = Field(min_length=1, max_length=80)
    field: str = Field(min_length=1)
    kind: Literal["high", "low", "error"]
    priority: Literal["critical", "watch"]
    where: str = ""
    equals: str = ""

    def applies(self, ref):
        return self.field in ref and (
            not self.where or self.where in ref and encode(ref[self.where]) == self.equals
        )


def freeze_rules(context, items, rules):
    if not rules:
        return
    if (
        context["mode"] not in ("imported", "automatic")
        or context["grader"] != "strict_json"
        or set(context["variants"]) != {"V1", "V2"}
    ):
        raise ValueError("unsupported_risk")
    names = set()
    validated = []
    for raw in rules:
        rule = Risk.model_validate(raw)
        name = rule.name.strip()
        if not name or name in names or bool(rule.where) != bool(rule.equals):
            raise ValueError("invalid_risk")
        names.add(name)
        values = [
            item.expected[rule.field] for item in items.values() if rule.applies(item.expected)
        ]
        if not values:
            raise ValueError("risk_scope")
        if rule.kind != "error" and any(type(v) not in (float, int) for v in values):
            raise ValueError("risk_number")
        validated.append(rule.model_dump())
    context["risk_rules"] = validated


def explain(t, ref):
    # Respect the original grader's outcome (including its size and type checks).
    invalid = "invalid_object" in t.fields.values()
    obj = {} if invalid else parse(t.answer)
    statuses = {**t.fields, **dict.fromkeys(t.extra, "extra")}
    for key, status in t.fields.items():
        if status == "wrong_value" and type(ref[key]) in (int, float):
            statuses[key] = "high" if obj[key] > ref[key] else "low"
    return {
        "passed": t.passed,
        "status": statuses,
        "values": {k: encode(v) for k, v in obj.items()},
        "invalid": t.answer if invalid else None,
        "invalid_reason": (
            "答卷超过 4096 字节"
            if len(t.answer.encode()) > 4096
            else "请核对 JSON 格式，答卷须为单个对象且字段名不能重复"
        )
        if invalid
        else "",
    }


def classify(rule, side):
    status = side["status"][rule.field]
    if rule.kind == "error":
        return status != "correct"
    if status not in ("high", "low", "correct"):
        return None
    return status == rule.kind


def details(job, archive):
    ctx = job.snapshot["context"]
    if ctx["mode"] not in ("imported", "automatic") or ctx["grader"] != "strict_json":
        return None
    rules = [Risk.model_validate(v) for v in ctx.get("risk_rules", [])]
    items = [
        parse(line)
        for line in job.snapshot["spec"]["files"]["dataset.jsonl"].splitlines()
        if line.strip()
    ]
    refs = {v["id"]: v["expected"] for v in items}
    grid = {(t.key.case, t.key.repeat, t.variant): t for t in archive.trials.values()}
    pairs = []
    for uid, ref in refs.items():
        applicable = [rule for rule in rules if rule.applies(ref)]
        for rep in range(1, archive.report.repeats + 1):
            before, after = [explain(grid[uid, rep, arm], ref) for arm in ("V1", "V2")]
            pairs.append(
                {
                    "case": uid,
                    "repeat": rep,
                    "before": before,
                    "after": after,
                    "hits": [
                        {
                            "name": rule.name,
                            "before": classify(rule, before),
                            "after": classify(rule, after),
                        }
                        for rule in applicable
                    ],
                }
            )
    return {
        "questions": {
            v["id"]: {
                "prompt": v["prompt"],
                "inputs": {
                    k: val if isinstance(val, str) else encode(val) for k, val in v["input"].items()
                },
            }
            for v in items
        },
        "rules": ctx.get("risk_rules", []),
        "references": {uid: {k: encode(v) for k, v in ref.items()} for uid, ref in refs.items()},
        "pairs": pairs,
    }
