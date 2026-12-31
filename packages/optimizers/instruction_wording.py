"""Deterministic, reversible presentations of ordered AND clauses. No examples or labels."""

from __future__ import annotations

import json
import re

from packages.benchmark.materials import unique_object
from packages.optimizers.instruction_minimal import Clause, DecisionList

STYLES = ("steps", "table", "json")
HEADER = "顺序 | 必须同时满足的条件 | 处理方式"


def render(rules: DecisionList, labels: dict[str, str], style: str) -> str:
    if style not in STYLES or len(set(labels.values())) != len(labels) or not rules.clauses:
        raise ValueError("invalid layout or ambiguous action labels")
    rows = []
    for i, clause in enumerate(rules.clauses, 1):
        terms = dict(clause.terms)
        if not terms or len(terms) != len(clause.terms):
            raise ValueError("missing or repeated field")
        action = labels[clause.action]
        conditions = [f"{k}={v}" for k, v in clause.terms]
        if style == "steps":
            rows.append(f"{i}. 若{' 且 '.join(conditions)}，则{action}。")
        elif style == "table":
            rows.append(f"{i} | {'、'.join(conditions)} | {action}")
        else:
            rows.append({"全部满足": terms, "处理方式": action})
    fallback = labels[rules.default]
    if style == "json":
        return json.dumps(
            {"按顺序首次命中": rows, "其余": fallback}, ensure_ascii=False, separators=(",", ":")
        )
    if style == "table":
        return "\n".join([HEADER, *rows, f"其余 | 以上均未命中 | {fallback}"])
    return "\n".join([*rows, f"其余{fallback}。"])


def parse(text: str, labels: dict[str, str], style: str) -> DecisionList:
    """Read the displayed literals back, rejecting noncanonical text and extra instructions."""
    actions = {v: k for k, v in labels.items()}
    clauses = []
    try:
        if style == "json":
            obj = json.loads(text, object_pairs_hook=unique_object)
            for row in obj["按顺序首次命中"]:
                terms = tuple(row["全部满足"].items())
                clauses.append(Clause(terms, actions[row["处理方式"]]))
            default = obj["其余"]
        elif style in ("steps", "table"):
            *lines, last = text.splitlines()
            if style == "table":
                lines = lines[1:]
                default = last.removeprefix("其余 | 以上均未命中 | ")
                pattern, sep = r"\d+ \| (.+) \| (.+)", "、"
            else:
                default = last.removeprefix("其余").removesuffix("。")
                pattern, sep = r"\d+\. 若(.+)，则(.+)。", " 且 "
            for line in lines:
                match = re.fullmatch(pattern, line)
                if not match:
                    raise ValueError("invalid clause")
                terms = tuple(tuple(t.split("=")) for t in match[1].split(sep))
                clauses.append(Clause(terms, actions[match[2]]))
        else:
            raise ValueError("unknown style")
        parsed = DecisionList(tuple(clauses), actions[default])
        if render(parsed, labels, style) != text:
            raise ValueError("noncanonical wording")
        return parsed
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid decision list") from exc
