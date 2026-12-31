"""Expose the workbench's strict file contract to the site's ordinary text runner."""

from typing import Literal

from .comparison import fingerprint, score_file, score_text
from .graders import LABELS, Grader, _json_checks, _same
from .skill_bundle import parse

GRADER_LABELS = {**LABELS, "strict_json": "严格字段与类型匹配"}


def strict_object(answer):
    # Keep the same UTF-8 byte ceiling and duplicate-key policy as Bundle.score.
    try:
        obj = parse(answer) if answer is not None and len(answer.encode()) <= 4096 else None
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


class StrictJsonGrader(Grader):
    kind: Literal["strict_json"]

    def reference(self, text):
        value = parse(text)
        if (
            not isinstance(value, dict)
            or not value
            or any(isinstance(v, (dict, list)) for v in value.values())
        ):
            raise ValueError("严格字段评分需要非空的单层 JSON 对象")
        return value

    def passed_checks(self, answer, expected):
        obj = strict_object(answer)
        return set() if obj is None else {"#json", *_json_checks(obj, self.reference(expected))}

    def wrong_fields(self, answer, expected):
        actual, target = strict_object(answer), self.reference(expected)
        if actual is None:
            return ["#json"]
        return sorted(
            k
            for k in target.keys() | actual.keys()
            if k not in target or k not in actual or not _same(actual[k], target[k])
        )

    def grade(self, answer, expected):
        passed = _same(strict_object(answer), self.reference(expected))
        return float(passed), "ok" if passed else "json_mismatch"


def load_grader(config):
    cls = StrictJsonGrader if config.get("kind") == "strict_json" else Grader
    return cls.model_validate(config)


def observation(key, contract, grader, answer, expected):
    if grader.kind != "strict_json":
        return score_text(key, contract, grader, answer, expected)
    actual, gold = strict_object(answer), grader.reference(expected)
    result = score_file(key, contract, actual, gold, official=_same(actual, gold), source="text")
    result.answer_sha = fingerprint(expected)
    result.grader_sha = fingerprint(grader.model_dump())
    if answer is None:
        result.status, result.reason = "missing_evidence", "no_answer"
    return result
