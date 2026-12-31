"""Explain scored workbench observations. Neither validation nor selection consults these counts."""

from typing import Literal

from pydantic import Field

from .comparison import pair_metrics
from .skill_bundle import Strict, encode, parse


class Risk(Strict):
    name: str = Field(min_length=1, max_length=80)
    field: str = Field(min_length=1)
    kind: Literal["high", "low", "error"]
    priority: Literal["critical", "watch"]
    where: str = ""
    equals: str = ""

    def applies(self, ref):
        return self.field in ref and (
            not self.where
            or self.where in ref
            and encode(ref[self.where]) == encode(parse(self.equals))
        )


def validated_rules(grader, items, rules):
    """Use only the development references to validate scope and numeric direction."""
    if not rules:
        return []
    if grader != "strict_json":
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
        validated.append(rule)
    return validated


def explain(t, ref, answer):
    # Respect the original grader's outcome (including its size and type checks).
    invalid = "invalid_object" in t.fields.values()
    obj = {} if invalid else parse(answer)
    statuses = {**t.fields, **dict.fromkeys(t.extra, "extra")}
    for key, status in t.fields.items():
        if status == "wrong_value" and type(ref[key]) in (int, float):
            statuses[key] = "high" if obj[key] > ref[key] else "low"
    return {
        "passed": t.passed,
        "status": statuses,
        "values": {k: encode(v) for k, v in obj.items()},
        "invalid": answer if invalid else None,
        "invalid_reason": (
            "答卷超过 4096 字节"
            if len(answer.encode()) > 4096
            else "请核对 JSON 格式，答卷须为单个对象且字段名不能重复"
        )
        if invalid
        else "",
    }


def classify(rule, side, ref):
    status = side["status"][rule.field]
    if rule.kind == "error":
        return status != "correct"
    if type(ref[rule.field]) not in (float, int) or status not in ("high", "low", "correct"):
        return None
    return status == rule.kind


def development_risks(rules, grade, expected, answer):
    ref = parse(expected)
    side = explain(grade, ref, answer)
    return [
        {
            "name": rule.name,
            "priority": rule.priority,
            "field": rule.field,
            "status": side["status"][rule.field],
            "hit": classify(rule, side, ref),
        }
        for rule in rules
        if rule.applies(ref)
    ]


def _counts(rule, pairs):
    hits = [hit for pair in pairs for hit in pair["hits"] if hit["name"] == rule.name]
    measured = [(h["before"], h["after"]) for h in hits if None not in (h["before"], h["after"])]
    return {
        "name": rule.name,
        "applicable": len(hits),
        "unmeasured": len(hits) - len(measured),
        "introduced": sum(not a and b for a, b in measured),
        "removed": sum(a and not b for a, b in measured),
        "persistent": sum(a and b for a, b in measured),
    }


def paired_risk(config, observations):
    """Original top-level grades and the gate's own checks have different denominators.

    The caller has already checked both frozen panels. Keep raw held-out content
    local, exposing only ordinal positions, statuses and names of lost checks.
    """
    rules = [Risk.model_validate(r) for r in config.get("risk_rules", [])]
    critical = set(config["critical_fields"])
    pairs, grades = [], []
    for index, row in enumerate(observations, 1):
        expected, old, new, before, after, protected = row
        if any(
            g is None or g.status != "scored" or type(g.passed) is not bool for g in (before, after)
        ):
            return {"status": "unmeasured"}
        grades.append((before, after))
        hits = []
        if rules:
            ref = parse(expected)
            a, b = explain(before, ref, old), explain(after, ref, new)
            hits = [
                {
                    "name": r.name,
                    "before": classify(r, a, ref),
                    "after": classify(r, b, ref),
                    "before_status": a["status"][r.field],
                    "after_status": b["status"][r.field],
                }
                for r in rules
                if r.applies(ref)
            ]
        pairs.append(
            {
                "position": index,
                "before": before.passed,
                "after": after.passed,
                "protected": sorted(protected),
                "critical": sorted((before.correct - after.correct) & critical),
                "hits": hits,
            }
        )
    if not pairs:
        return {"status": "unmeasured"}
    return {
        "status": "measured",
        **pair_metrics(grades),
        "pairs": pairs,
        "protected_losses": sum(bool(p["protected"]) for p in pairs),
        "critical_losses": sum(bool(p["critical"]) for p in pairs) if critical else None,
        "risks": [_counts(r, pairs) for r in rules],
    }
