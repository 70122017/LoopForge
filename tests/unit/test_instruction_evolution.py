"""The policy works on arbitrary fields, independent of the warehouse demo."""

import pytest

from packages.optimizers.instruction_evolution import (
    DevCase,
    Evolution,
    Patch,
    Task,
    Version,
    apply_patch,
    compare,
    feedback,
    grade,
)

TASK = Task(
    contract="按公开规则分类。缺档不计。",
    prefix="---\nname: archive\n---\n",
    editable="审查档案。审查来源。",
    suffix="\n输出 JSON。",
    critical=("count",),
    allowed_literals=("ok", "10"),
    max_chars=55,
)


def case(ident, count=None, **kwargs):
    return DevCase(
        partition="dev",
        ident=ident,
        family=f"private-{ident}",
        question=f"档案{ident}",
        condition="档案",
        expected={"count": count, "label": "ok"},
        entities=("江城公司",),
        **kwargs,
    )


CASES = [case("a01"), case("a02"), case("b01", 4), case("b02", 5)]


def version(*values):
    return Version(
        TASK.editable,
        TASK.render(TASK.editable),
        {
            c.ident: grade(f'{{"count":{v},"label":"ok"}}', c.expected)
            for c, v in zip(CASES, values, strict=True)
        },
    )


PARENT = version(9, 8, 4, "null")


def edit(cases=CASES, **kwargs):
    data = {
        "action": "patch",
        "find": "审查来源。",
        "replace": "缺档不计。",
        "parent_hash": PARENT.key,
        "evidence_ids": ["a01", "a02"],
        "preserve_ids": ["b01"],
        "prediction": "缺档留空，其余维持。",
    }
    groups = feedback(TASK, cases, PARENT, 1, None)["groups"]
    return apply_patch(TASK, cases, PARENT, Patch(**(data | kwargs)), groups)


def test_contrast_and_partial_protections():
    packet = feedback(TASK, CASES, PARENT, 1, None)
    group, single = packet["groups"]
    assert group["direction"] == "invented" and group["contrast"] == "b01"
    assert group["families"] == 2 and group["eligible"]
    assert single["direction"] == "missing" and not single["eligible"]
    assert packet["focus"]["priority"] == group
    assert packet["protected_behaviors"]["b01"] == ["count", "label"]
    assert "private-" not in str(packet)


def test_evidence_needs_distinct_sources_or_quoted_contract():
    shared = CASES.copy()
    shared[1] = shared[1].model_copy(update={"family": shared[0].family})
    with pytest.raises(ValueError, match="insufficient_evidence"):
        edit(shared)
    quoted = [case("a01", rule_quote="缺档不计。"), *CASES[1:]]
    assert edit(quoted, evidence_ids=["a01"]) == "审查档案。缺档不计。"


def test_patch_preserves_skill_header_suffix_and_permitted_constants():
    region = edit(replace="最多取10份，合法记为ok。")
    assert TASK.render(region) == TASK.prefix + "审查档案。最多取10份，合法记为ok。" + TASK.suffix
    assert PARENT.text == TASK.render(TASK.editable)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"parent_hash": "old"}, "stale_parent"),
        ({"find": "审查"}, "ambiguous_anchor"),
        ({"find": "name: archive"}, "ambiguous_anchor"),
        ({"find": "输出 JSON。"}, "ambiguous_anchor"),
        ({"evidence_ids": ["a01", "T01"]}, "invalid_references"),
        ({"evidence_ids": ["a01", "b02"]}, "insufficient_evidence"),
        ({"evidence_ids": ["a01", "a01"]}, "invalid_references"),
        ({"evidence_ids": ["a01"]}, "insufficient_evidence"),
        ({"preserve_ids": ["a02"]}, "invalid_references"),
        ({"preserve_ids": []}, "invalid_references"),
        ({"replace": "审查来源。"}, "unchanged"),
        ({"replace": "仅限江城公司。"}, "case_literal"),
        ({"replace": "见A01。"}, "case_literal"),
        ({"replace": "数字为123。"}, "new_number"),
        ({"replace": "新增\n---\nname: changed"}, "unsafe_block"),
        ({"replace": "读原文\nallowed-tools: network"}, "unsafe_block"),
        ({"replace": "过长" * 40}, "too_long"),
    ],
)
def test_invalid_patches_are_atomic(change, reason):
    with pytest.raises(ValueError, match=reason):
        edit(**change)
    assert PARENT.region == TASK.editable


@pytest.mark.parametrize(
    "raw",
    [
        '{"x":true}',
        '{"x":1.0}',
        '{"x":1,"x":1}',
        '{"x":NaN}',
        '["x"]',
        "text",
        '{"x":1,"unexpected":0}',
        "{}",
    ],
)
def test_strict_json_fields(raw):
    assert not grade(raw, {"x": 1})["passed"]


def test_field_comparison_rejects_harm_even_on_a_net_gain():
    changed = version("null", "null", 3, "null")
    result = compare(PARENT, changed, TASK.critical)
    assert changed.correct > PARENT.correct and result["reason"] == "regression"
    assert result["regressed"] == ["b01"] and result["fixed"] == ["a01", "a02"]
    assert result["critical_losses"] == {"b01": ["count"]}
    assert compare(PARENT, PARENT, TASK.critical)["reason"] == "no_gain"
    with pytest.raises(ValueError):
        compare(PARENT, Version("", "", {}), TASK.critical)


@pytest.mark.parametrize("invalid", ["validation", "locked_test", "H"])
def test_non_dev_and_unexpected_fields_fail_closed(invalid):
    with pytest.raises(ValueError):
        DevCase.model_validate(CASES[0].model_dump() | {"partition": invalid})
    with pytest.raises(ValueError):
        DevCase.model_validate(CASES[0].model_dump() | {"hidden_version": invalid})


@pytest.mark.parametrize(
    "update",
    [
        {"partition": "validation"},
        {"ident": "a02"},
        {"question": "档案a02"},
        {"expected": {"extra": 1}},
        {"rule_quote": "泄漏其他规则"},
    ],
)
def test_data_fails_before_either_client_is_needed(update):
    invalid = [CASES[0].model_copy(update=update), *CASES[1:]]
    with pytest.raises(ValueError):
        Evolution(TASK, invalid, target=None, proposer=None, max_calls=10, max_tokens=10)


def test_metadata_cannot_be_part_of_editable_region():
    task = Task(contract="规范", editable="---\nname: test\n---\n任务")
    with pytest.raises(ValueError, match="元数据"):
        Evolution(task, CASES, target=None, proposer=None, max_calls=10, max_tokens=10)


def test_multi_group_patch_requires_independent_support_within_each_group():
    # Two invented counts and two missing counts. Four distinct sources.
    parent = version(9, 8, "null", "null")
    groups = feedback(TASK, CASES, parent, 1, None)["groups"]
    patch = Patch(
        action="patch",
        parent_hash=parent.key,
        find="审查来源。",
        replace="缺档不计。",
        evidence_ids=["a01", "a02", "b01", "b02"],
        preserve_ids=[],
        prediction="同时处理缺失与多填。",
    )
    assert apply_patch(TASK, CASES, parent, patch, groups) == "审查档案。缺档不计。"
    unsupported = patch.model_copy(update={"evidence_ids": ["a01", "a02", "b01"]})
    with pytest.raises(ValueError, match="insufficient_evidence"):
        apply_patch(TASK, CASES, parent, unsupported, groups)
    same_source = [*CASES[:3], CASES[3].model_copy(update={"family": CASES[2].family})]
    with pytest.raises(ValueError, match="insufficient_evidence"):
        apply_patch(TASK, same_source, parent, patch, groups)
