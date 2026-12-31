"""Versioned answer contracts shared by the runner and read-only rescoring."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

LABELS = {
    "exact": "文本精确匹配",
    "json": "JSON 结构匹配",
    "numeric": "数值容差",
    "rules": "规则校验",
    "tool": "工具轨迹核对",
    "judge": "模型评分",
}


def _distinct(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("JSON 不能包含重复键")
        result[k] = v
    return result


def _decimal(text):
    text = text.strip()
    if len(text) > 300 or not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", text
    ):
        raise ValueError("需要纯数值，请先统一单位")
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise ValueError("数值超出范围") from None
    if abs(number.adjusted()) > 1000:
        raise ValueError("数值超出范围")
    return number


def _parse(text):
    try:
        return json.loads(
            text,
            object_pairs_hook=_distinct,
            parse_float=_decimal,
            parse_int=_decimal,
            parse_constant=_decimal,
        )
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("需要合法 JSON") from None


def _same(a, b):
    # Python otherwise treats true as 1 and false as 0.
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def _json_checks(actual, target, path=""):
    """Track successful subchecks even when a sibling keeps the whole answer wrong."""
    if _same(actual, target):
        yield path or "$"
    if isinstance(target, dict) and isinstance(actual, dict):
        if actual.keys() == target.keys():
            yield path + "#keys"
        for key in target.keys() & actual.keys():
            escaped = key.replace("~", "~0").replace("/", "~1").replace("#", "~2")
            yield from _json_checks(actual[key], target[key], path + "/" + escaped)
    elif isinstance(target, list) and isinstance(actual, list):
        if len(actual) == len(target):
            yield path + "#length"
        for i, (item, expected) in enumerate(zip(actual, target, strict=False)):
            yield from _json_checks(item, expected, f"{path}/{i}")


def _rules(text):
    value = _parse(text)
    if (
        not isinstance(value, dict)
        or not value
        or set(value) - {"contains", "excludes", "required_keys", "max_length"}
    ):
        raise ValueError("规则仅支持 contains、excludes、required_keys、max_length")
    for key, items in value.items():
        if key == "max_length":
            if not isinstance(items, Decimal) or not 0 < items <= 1000000 or items != int(items):
                raise ValueError("max_length 需要正整数，最多 1000000")
        elif (
            not isinstance(items, list)
            or not items
            or not all(isinstance(i, str) and i.strip() for i in items)
        ):
            raise ValueError(f"{key} 需要非空字符串数组")
    if set(value.get("contains", [])) & set(value.get("excludes", [])):
        raise ValueError("同一关键词不能同时要求包含和禁止")
    return value


def _calls(text):
    calls = _parse(text)
    if not isinstance(calls, list) or not calls:
        raise ValueError("工具轨迹需要非空数组")
    for call in calls:
        if (
            not isinstance(call, dict)
            or set(call) != {"tool", "params"}
            or not isinstance(call["tool"], str)
            or not call["tool"].strip()
            or not isinstance(call["params"], dict)
        ):
            raise ValueError("每步需提供 tool 名称和 params 对象")
    return calls


class Grader(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)
    kind: Literal["exact", "json", "numeric", "rules", "tool", "judge"]
    abs_tol: float = Field(default=0, ge=0)
    rel_tol: float = Field(default=0, ge=0, lt=1)
    numeric_key: Literal["answer"] | None = None
    version: Literal[1] = 1

    @model_validator(mode="after")
    def check_tolerance(self):
        if self.kind != "numeric" and (self.abs_tol or self.rel_tol or self.numeric_key):
            raise ValueError("只有数值评分支持容差和数值字段")
        return self

    def reference(self, text: str):
        if not text.strip():
            raise ValueError("参考答案不能为空")
        parse = {"numeric": _decimal, "json": _parse, "rules": _rules, "tool": _calls}.get(
            self.kind
        )
        return parse(text) if parse else text

    def passed_checks(self, answer: str | None, expected: str) -> set[str]:
        """Local regression guards only. Never award partial credit or alter grade()."""
        target = self.reference(expected)
        if answer is None:
            return set()
        if self.kind == "rules":
            checks = set()
            for key, values in target.items():
                items = [int(values)] if key == "max_length" else values
                for index, value in enumerate(items):
                    rule = {key: value if key == "max_length" else [value]}
                    if self.grade(answer, json.dumps(rule))[0]:
                        checks.add(f"{key}[{index}]")
            return checks
        try:
            if self.kind == "json":
                return {"#json", *_json_checks(_parse(answer), target)}
            if self.kind == "numeric":
                if self.numeric_key:
                    data = _parse(answer)
                    if not isinstance(data, dict) or not isinstance(data.get(self.numeric_key), Decimal):
                        return set()
                else:
                    _decimal(answer)
                return {"#numeric"}
        except (ValueError, RecursionError):
            return set()
        return set()

    def wrong_fields(self, answer: str | None, expected: str) -> list[str]:
        """Top-level JSON differences for the analyst, including missing and extra keys."""
        if self.kind != "json":
            return []
        target = self.reference(expected)
        try:
            actual = _parse(answer or "")
        except ValueError:
            return ["#json"]
        if not isinstance(target, dict) or not isinstance(actual, dict):
            return [] if _same(actual, target) else ["$"]
        return sorted(
            key for key in target.keys() | actual.keys()
            if key not in target or key not in actual or not _same(actual[key], target[key])
        )

    def grade(self, answer: str | None, expected: str) -> tuple[float, str]:
        """Malformed references must stop a run. Malformed answers are failures."""
        target = self.reference(expected)
        if self.kind == "judge":
            raise ValueError("模型评分需交给评审模型")
        if answer is None:
            return 0.0, "no_answer"
        try:
            if self.kind == "numeric":
                if self.numeric_key:
                    data = _parse(answer)
                    if not isinstance(data, dict) or not isinstance(data.get(self.numeric_key), Decimal):
                        return 0.0, "invalid_number"
                    value = data[self.numeric_key]
                else:
                    value = _decimal(answer)
                with localcontext() as ctx:
                    ctx.prec = 2400
                    tolerance = max(
                        Decimal(str(self.abs_tol)), abs(target) * Decimal(str(self.rel_tol))
                    )
                    passed = abs(value - target) <= tolerance
                failure = "out_of_tolerance"
            elif self.kind == "json":
                passed = _same(_parse(answer), target)
                failure = "json_mismatch"
            elif self.kind == "rules":
                if any(word not in answer for word in target.get("contains", [])):
                    return 0.0, "required_text"
                if any(word in answer for word in target.get("excludes", [])):
                    return 0.0, "forbidden_text"
                if "max_length" in target and len(answer) > target["max_length"]:
                    return 0.0, "too_long"
                if "required_keys" in target:
                    obj = _parse(answer)
                    if not isinstance(obj, dict) or not set(target["required_keys"]).issubset(obj):
                        return 0.0, "missing_keys"
                return 1.0, "ok"
            elif self.kind == "tool":
                passed = _same(_calls(answer), target)
                failure = "tool_mismatch"
            else:
                passed = answer == target
                failure = "wrong_answer"
        except (ValueError, RecursionError):
            return 0.0, "invalid_number" if self.kind == "numeric" else "invalid_json"
        return float(passed), "ok" if passed else failure
