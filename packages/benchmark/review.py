"""Paired evaluation of already collected outputs. No model or tool execution."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from .materials import canonical, digest
from .reporting import LABELS, paired, ratio

ARMS = ("baseline", "candidate")
SPLITS = ("holdout", "dev", "validation", "regression")
POLICY_VERSION = "paired-v1"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    @field_validator("id", "family", "baseline", "candidate", "model", check_fields=False)
    @classmethod
    def identifier(cls, value):
        if isinstance(value, str) and (not value or value.strip() != value):
            raise ValueError("标识不能为空或包含首尾空格")
        return value


class Trial(Strict):
    repeat: int = Field(default=1, ge=1, le=100)
    status: Literal["ok", "timeout", "error", "unavailable"] = "ok"
    answer: JsonValue = None
    checks: dict[str, bool] = Field(default_factory=dict)
    elapsed_ms: float | None = Field(default=None, ge=0, le=1e10)
    input_tokens: int | None = Field(default=None, ge=0, le=10**10)
    output_tokens: int | None = Field(default=None, ge=0, le=10**10)
    cost_cny: float | None = Field(default=None, ge=0, le=1e9)

    @model_validator(mode="after")
    def has_answer(self):
        if self.status == "ok" and "answer" not in self.model_fields_set:
            raise ValueError("已执行的记录必须提供 answer")
        return self


class Case(Strict):
    id: str = Field(min_length=1, max_length=150)
    family: str = Field(min_length=1, max_length=150)
    split: Literal["dev", "validation", "holdout", "regression"]
    title: str = Field(default="", max_length=500)
    expected: JsonValue
    critical: bool = False
    required_checks: list[str] = Field(default_factory=list, max_length=50)
    baseline: list[Trial]
    candidate: list[Trial]


class Policy(Strict):
    min_holdout_families: int = Field(default=1, ge=1)
    min_fixed_families: int = Field(default=1, ge=1)
    min_gain_pp: float = Field(default=0, ge=0, le=100)
    max_candidate_cny: float | None = Field(default=None, ge=0)
    max_p95_ms: float | None = Field(default=None, ge=0)
    max_flip_rate: float | None = Field(default=None, ge=0, le=1)


class Review(Strict):
    title: str = Field(min_length=1, max_length=100)
    kind: Literal["Prompt", "Skill", "Agent", "Harness", "FinQA"]
    model: str = Field(min_length=1, max_length=120)
    baseline: str = Field(min_length=1, max_length=120)
    candidate: str = Field(min_length=1, max_length=120)
    repeats: int = Field(default=1, ge=1, le=100)
    grader: Literal["exact", "numeric"] = "exact"
    abs_tol: float = Field(default=0, ge=0)
    rel_tol: float = Field(default=0, ge=0, lt=1)
    policy: Policy = Field(default_factory=Policy)
    cases: list[Case] = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def design(self):
        if self.baseline == self.candidate:
            raise ValueError("两个版本的标识必须不同")
        if self.grader == "exact" and (self.rel_tol or self.abs_tol):
            raise ValueError("精确评分不使用数值容差")
        if len(self.cases) * self.repeats > 10000:
            raise ValueError("计划配对数超过 10000")
        seen, families = set(), {}
        for case in self.cases:
            if len(set(case.required_checks)) != len(case.required_checks) or any(
                not key.strip() for key in case.required_checks
            ):
                raise ValueError("必需过程检查名称不能为空或重复")
            if case.id in seen or families.setdefault(case.family, case.split) != case.split:
                raise ValueError("题号重复，或同一题族跨越不同数据划分")
            seen.add(case.id)
            if self.grader == "numeric" and not number(case.expected):
                raise ValueError("数值评分需要有限的数字答案")
            for arm in ARMS:
                runs = getattr(case, arm)
                ids = {t.repeat for t in runs}
                if len(ids) != len(runs) or max(ids, default=0) > self.repeats:
                    raise ValueError("重复序号冲突或超出计划")
        return self


def number(x):
    return (type(x) is int and abs(x) <= 2**53 - 1) or (type(x) is float and math.isfinite(x))


def plan_hash(review):
    """Exclude observed outputs. Bind thresholds, references, labels and planned repeats."""
    plan = review.model_dump(exclude={"cases": {"__all__": set(ARMS)}})
    return digest([POLICY_VERSION, plan])


def grade(review, case, trial):
    if trial is None or trial.status != "ok":
        return None, trial.status if trial else "missing"
    if any(k not in trial.checks for k in case.required_checks):
        return None, "missing_check"
    if any(not trial.checks[k] for k in case.required_checks):
        return False, "check_failed"
    if review.grader == "numeric":
        ok = number(trial.answer) and abs(trial.answer - case.expected) <= max(
            review.abs_tol, abs(case.expected) * review.rel_tol
        )
    else:
        ok = canonical(trial.answer) == canonical(case.expected)
    return ok, "ok" if ok else "wrong_answer"


def resources(trials, planned):
    def known(field):
        return [getattr(t, field) for t in trials if getattr(t, field) is not None]

    latency = sorted(known("elapsed_ms"))
    costs = known("cost_cny")
    inputs, outputs = known("input_tokens"), known("output_tokens")
    return {
        "planned": planned,
        "attempts": len(trials),
        "input_tokens": sum(inputs) if len(inputs) == planned else None,
        "output_tokens": sum(outputs) if len(outputs) == planned else None,
        "known_cny": round(sum(costs), 9) if costs else None,
        "cost_cny": round(sum(costs), 9) if len(costs) == planned else None,
        "cost_samples": len(costs),
        "latency_samples": len(latency),
        **{
            f"p{p}_ms": latency[math.ceil(p * planned / 100) - 1]
            if len(latency) == planned
            else None
            for p in (50, 95)
        },
    }


def measure(cases, repeats, rows):
    planned = {(c.id, i) for c in cases for i in range(1, repeats + 1)}
    scores = {arm: {k: rows[k][arm]["passed"] for k in planned} for arm in ARMS}
    metrics = paired(scores["baseline"], scores["candidate"], planned)
    metrics.pop("changes")
    metrics.update(
        planned=len(planned),
        cases=len(cases),
        families=len({c.family for c in cases}),
        fixed_families=len({rows[k]["family"] for k in planned if rows[k]["outcome"] == "fixed"}),
    )
    for arm, values in scores.items():
        complete = []
        for c in cases:
            seq = [values[c.id, i] for i in range(1, repeats + 1)]
            if None not in seq:
                complete.append(seq)
        trials = [r for c in cases for r in getattr(c, arm)]
        metrics[arm] = {
            **resources(trials, len(planned)),
            "correct": sum(v is True for v in values.values()),
            "scored": sum(v is not None for v in values.values()),
            "paired_correct": metrics["kept"]
            + metrics["fixed" if arm == "candidate" else "regressed"],
            "complete_cases": len(complete),
            "flip_rate": ratio(sum(len(set(x)) > 1 for x in complete), len(complete))
            if repeats > 1
            else None,
            "all_pass_rate": ratio(sum(all(x) for x in complete), len(complete)),
            "reasons": dict(
                Counter(rows[k][arm]["reason"] for k in planned if values[k] is not True)
            ),
        }
    return metrics


def decision(policy, splits, rows, source):
    if source == "simulation":
        return "demo", ["离线模拟只验证评测流程，不作为版本升级依据。"]
    if source == "diagnostic":
        return "diagnostic", ["对同一次回答离线重算，不能据此判断 Agent 或新版本的效果。"]
    issues = []
    holdout = splits.get("holdout")
    if not holdout:
        issues.append("没有独立验收题。")
    if any(m["missing"] for m in splits.values()):
        issues.append("存在未配对记录或缺失的执行证据。")
    if any(m["regressed"] for m in splits.values()):
        issues.append("有原本通过的题目出现退化。")
    if any(r["critical"] and r["candidate"]["passed"] is not True for r in rows):
        issues.append("候选未通过全部关键题。")
    if holdout and holdout["paired"]:
        if holdout["families"] < policy.min_holdout_families:
            issues.append("独立验收题族数量不足。")
        if holdout["net_pp"] <= 0 or holdout["net_pp"] < policy.min_gain_pp:
            issues.append("独立验收未取得符合要求的净提升。")
        elif holdout["fixed_families"] < policy.min_fixed_families:
            issues.append("修复覆盖的独立验收题族不足。")
    for field, limit, label in (
        ("cost_cny", policy.max_candidate_cny, "总费用"),
        ("p95_ms", policy.max_p95_ms, "P95 耗时"),
        ("flip_rate", policy.max_flip_rate, "通过状态翻转率"),
    ):
        if limit is None:
            continue
        value = splits["all"]["candidate"][field]
        if value is None or value > limit:
            issues.append(f"候选{label}缺少记录或超出上限。")
    if issues:
        return "keep", issues
    return "review", ["独立验收有净提升，所有划分均无退化。建议人工复核，未自动替换原版。"]


def evaluate(review: Review, *, source="import", note="", extra=None):
    groups = defaultdict(list)
    rows = {}
    for case in review.cases:
        groups[case.split].append(case)
        arms = {arm: {t.repeat: t for t in getattr(case, arm)} for arm in ARMS}
        for i in range(1, review.repeats + 1):
            row = {
                "id": case.id,
                "family": case.family,
                "split": case.split,
                "repeat": i,
                "critical": case.critical,
                "title": case.title,
                "expected": case.expected,
                "required_checks": case.required_checks,
            }
            for arm in ARMS:
                trial = arms[arm].get(i)
                passed, reason = grade(review, case, trial)
                row[arm] = {
                    **(trial.model_dump() if trial else {}),
                    "passed": passed,
                    "reason": reason,
                }
            row["outcome"] = LABELS.get(tuple(row[a]["passed"] for a in ARMS), "missing")
            rows[case.id, i] = row
    groups["all"] = review.cases
    splits = {k: measure(groups[k], review.repeats, rows) for k in (*SPLITS, "all") if k in groups}
    verdict, reasons = decision(review.policy, splits, rows.values(), source)
    return {
        **review.model_dump(exclude={"cases"}),
        "policy_version": POLICY_VERSION,
        "source": source,
        "note": note,
        "extra": extra or {},
        "sha256": digest(review.model_dump()),
        "plan_sha256": plan_hash(review),
        "splits": splits,
        "rows": list(rows.values()),
        "verdict": verdict,
        "reasons": reasons,
    }
