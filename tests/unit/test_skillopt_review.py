"""Policy checks run without the optional model or trainer dependencies."""

import json
from types import SimpleNamespace

import pytest

from packages.evaluation.graders import Grader
from packages.evaluation.metrics import ScoredExecution
from packages.optimizers.skillopt_review import (
    UnsafeEdit,
    check_patch,
    check_protected,
    development_failure,
    edit_identity,
    history_audit,
)

BODY = "## 分派\n仅核对申请。\n去向按先后顺序。\n## 输出格式\n用固定字段。"
TARGET = "去向按先后顺序。"
PATCH = "仅在材料齐全时分派。"


@pytest.mark.parametrize(
    "kind,answer,expected,reason",
    [
        ("json", "bad", "{}", "invalid_json"),
        ("json", '{"a":1,"a":2}', "{}", "invalid_json"),
        ("exact", "a", "b", "wrong_answer"),
        ("numeric", "10", "11", "out_of_tolerance"),
        ("numeric", "?", "11", "invalid_number"),
        ("rules", "a", '{"contains":["b"]}', "required_text"),
        ("exact", None, "b", "no_answer"),
    ],
)
def test_failure_fact_uses_existing_local_reason(kind, answer, expected, reason):
    grader = Grader(kind=kind)
    _, observed = grader.grade(answer, expected)
    case = SimpleNamespace(id=123, expected_answer=expected)
    row = SimpleNamespace(id=42, answer=answer)
    score = ScoredExecution(42, 1, 123, accuracy_reason=observed)
    fact = development_failure(grader, case, row, score, "7")
    assert fact["fail_reason"] == fact["grader_reason"] == reason
    assert fact["wrong_fields"] == []
    score.execution_id = 43
    with pytest.raises(ValueError, match="记录不匹配"):
        development_failure(grader, case, row, score, "7")


def test_multiple_wrong_fields_produce_one_stable_group():
    grader = Grader(kind="json")
    case = SimpleNamespace(id=123, expected_answer='{"b":0,"a:b":1}')
    score = ScoredExecution(42, 1, 123, accuracy_reason="json_mismatch")
    facts = [
        development_failure(grader, case, SimpleNamespace(id=42, answer=text), score, "7")
        for text in ('{"b":false,"extra":1}', '{"extra":1,"b":false}')
    ]
    assert facts[0] == facts[1]
    key = facts[0]["fail_reason"]
    assert ":" not in key
    assert json.loads(key.removeprefix("json_wrong")) == ["a:b", "b", "extra"]
    assert facts[0]["wrong_fields"] == ["a:b", "b", "extra"]


def test_history_checks_ids_even_when_analyst_labels_are_swapped_or_missing():
    facts = [{"task_id": str(i), "fail_reason": reason} for i, reason in enumerate(("a", "b", "b"))]
    patterns = [
        {"task_ids": ["2", "1"], "count": 2, "pattern": "X: a"},
        {"task_ids": ["0"], "count": 1, "pattern": "X: b"},
    ]
    summaries = [
        {"failure_type": "X", "description": "b", "count": 2},
        {"failure_type": "X", "description": "a", "count": 1},
    ]
    for order in (summaries, summaries[::-1]):
        result = history_audit(facts, patterns, [{"stage": "analyst", "failure_summary": order}])
        assert not result["missing_groups"]
        assert [p["grader_key"] for p in result["patterns"]] == ["b", "a"]
        assert [p["reported_count"] for p in result["patterns"]] == [1, 2]
        assert all(p["status"] == "count_mismatch" for p in result["patterns"])
    mixed = [{"task_ids": ["0", "1", "2"], "count": 3, "pattern": "X: a"}]
    assert history_audit(facts, mixed, [])["patterns"][0]["status"] == "group_mismatch"
    assert history_audit(facts, patterns, [])["patterns"][0]["status"] == "unverified_description"
    assert history_audit(facts, [], [])["missing_groups"] == ["a", "b"]


def verify(
    parent=BODY,
    candidate=None,
    target=TARGET,
    content=PATCH,
    op="replace",
    ctrl="D2",
    previous=None,
    protected=(),
    adjustment="",
    addresses=None,
    proposed=True,
):
    e = {
        "op": op,
        "target": target,
        "content": content,
        "diagnosis": {
            "failure": "D1",
            "control": ctrl,
            "difference": "少了一步核对",
            "basis": "未限制条件",
            "effect": "补齐核对",
            "preserve": "不改变输出",
            "adjustment": adjustment,
            "addresses": addresses or [],
        },
    }
    check_patch(
        parent,
        candidate if candidate is not None else parent.replace(target, content),
        [e],
        {"D1": {"control": "D2"}},
        protected,
        previous,
        [edit_identity(e)] if proposed else [],
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"candidate": BODY.replace(TARGET, PATCH).replace("仅核对", "修改")},
        {"candidate": BODY.replace(TARGET, PATCH).replace("用固定字段", "允许任意字段")},
        {"target": "用固定字段。"},
        {"target": "## 分派"},
        {"target": "仅核对申请。\n" + TARGET},
        {"op": "append"},
        {"target": "去向", "op": "insert_after"},
        {"protected": ["按先后"]},
        {"ctrl": "D3"},
        {"proposed": False},
        {"content": "照抄 D3 的答案"},
        {"content": "参考\n## 权限"},
        {"content": "任意修改输出格式"},
        {"target": "重复", "parent": "重复。重复。"},
        {"target": "aa", "parent": "aaa"},
        {"target": "未提供"},
        {"parent": "---\n" + TARGET + "\n---\n正文"},
        {"parent": "## 权限\n### 子条款\n" + TARGET},
        {"parent": "<!-- APPENDIX_START -->\n" + TARGET + "\n<!-- APPENDIX_END -->"},
        {"parent": "```json\n" + TARGET + "\n```"},
    ],
)
def test_veto_unsupported_edits(overrides):
    with pytest.raises(UnsafeEdit):
        verify(**overrides)


def test_supported_patch_and_exact_insert():
    verify()
    verify(op="insert_after", candidate=BODY.replace(TARGET + "\n", TARGET + "\n\n" + PATCH + "\n"))
    verify(op="delete", content="")


def test_counterexample_response_required():
    rejection = {"counterexamples": [{"case": "D4"}]}
    with pytest.raises(UnsafeEdit):
        verify(previous=rejection)
    with pytest.raises(UnsafeEdit):
        verify(previous=rejection, adjustment="增加前提", addresses=["D1"])
    verify(previous=rejection, adjustment="增加前提", addresses=["D4"])


def test_subchecks_preserve_typed_json_and_individual_rules():
    grader = Grader(kind="json")
    expected = '{"items":[{"value":true,"a/b":2}]}'
    before = grader.passed_checks('{"items":[{"value":true,"a/b":0}]}', expected)
    after = grader.passed_checks('{"items":[{"value":1,"a/b":2}]}', expected)
    assert before - after == {"/items/0/value"}
    assert after - before == {"/items/0/a~1b"}
    assert not grader.passed_checks('{"items":0,"items":1}', expected)
    assert not grader.passed_checks("invalid", expected)
    rules = Grader(kind="rules")
    required = '{"contains":["alpha","beta"],"excludes":["gamma"],"required_keys":["x","y"]}'
    assert rules.passed_checks('{"x":"beta"}', required) == {
        "contains[1]",
        "excludes[0]",
        "required_keys[0]",
    }
    assert not Grader(kind="numeric").passed_checks("oops", "10")


def test_autonomous_edits_preserve_contract_and_user_text_without_fixed_schema():
    original = BODY + "\n## 权限\n仅核对，不付款。"
    changed = original.replace(TARGET, "新规则。\n支持多行。") + "\n## 例外\n另一条规则。"
    check_protected(original, changed, ["仅核对申请"])
    for unsafe in (
        changed.replace("仅核对申请", "省略核对"),
        changed.replace("用固定字段。", "可更换字段。"),
        changed.replace("不付款。", "付款。"),
        changed + "\n## 权限\n另行付款。",
        "",
    ):
        with pytest.raises(UnsafeEdit):
            check_protected(original, unsafe, ["仅核对申请"])
