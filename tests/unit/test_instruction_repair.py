"""Field-level feedback must rely on actual changes, never proposal claims."""

import pytest

from packages.benchmark.materials import canonical
from packages.optimizers.instruction_evolution import DevCase, Task, Version, feedback, grade
from packages.optimizers.instruction_repair import _transition, repair_feedback

TASK = Task(
    contract="根据工单内容分派。",
    editable="一般工单留在一线。",
    critical=("owner", "open"),
    allowed_literals=("front", "ops", "audit"),
)


def incident(*, failed_overrides=None, parent_overrides=None):
    rows = [
        ("账号", "账号不可用", "ops"),
        ("账号", "账号锁定", "ops"),
        ("合同", "合同已签", "audit"),
        ("合同", "合同已生效", "audit"),
        ("合同", "合同草稿", "front"),
        ("账号", "账号可用", "front"),
        ("其他", "快递问题", "front"),
    ]
    cases = [
        DevCase(
            partition="dev",
            ident=f"item-{i}",
            family=f"case-{i}",
            condition=kind,
            question=q,
            expected={"owner": owner, "open": True},
        )
        for i, (kind, q, owner) in enumerate(rows)
    ]

    def version(region, overrides):
        answers = {
            c.ident: grade(
                canonical({"owner": "front", "open": True} | overrides.get(i, {})), c.expected
            )
            for i, c in enumerate(cases)
        }
        return Version(region, region, answers)

    parent = version(TASK.editable, parent_overrides or {})
    overrides = {i: {"owner": "ops" if i < 2 else "audit"} for i in range(5)}
    failed = version("账号交运维，合同交审核。", overrides | (failed_overrides or {}))
    patch = {
        "action": "patch",
        "parent_hash": parent.key,
        "find": parent.region,
        "replace": failed.region,
        "evidence_ids": [c.ident for c in cases[:4]],
        "preserve_ids": ["item-6"],
        "prediction": "草稿留一线",
    }
    return cases, parent, failed, patch


def test_original_feedback_broadcasts_damage_and_prioritizes_wrong_group():
    cases, parent, failed, patch = incident()
    rejected = {
        "patch": patch,
        "harm": {
            "item-4": {
                "before": parent.rows["item-4"]["actual"],
                "after": failed.rows["item-4"]["actual"],
                "expected": cases[4].expected,
            }
        },
    }
    old = feedback(TASK, cases, parent, 2, rejected)
    assert old["focus"]["priority"]["condition"] == "账号"
    assert [(g["contrast"], g["retry"]) for g in old["groups"]] == [("item-4", True)] * 2


def routed(*, enum_fields=("owner",), **kwargs):
    cases, parent, failed, patch = incident(**kwargs)
    return repair_feedback(TASK, cases, parent, failed, patch, attempt=2, enum_fields=enum_fields)


def test_wrong_group_no_longer_takes_priority_or_borrows_the_damaged_case():
    packet = routed()
    contract, account = packet["groups"]
    assert packet["focus"]["priority"] == contract
    assert contract["condition"] == "合同" and contract["retry"]
    assert contract["counterexamples"] == ["item-4"]
    assert contract["contrast"] == "item-4"
    assert account["condition"] == "账号" and not account["retry"]
    assert account["contrast"] == "item-5"
    assert packet["last_rejection"]["attribution"] == [
        {
            "field": "owner",
            "id": "item-4",
            "reason": "same_condition_and_transition",
            "fixed_ids": ["item-2", "item-3"],
        }
    ]
    assert packet["parent"] == TASK.editable
    assert packet["last_rejection"]["fixed"] == [f"item-{i}" for i in range(4)]


def test_unfixed_citations_do_not_establish_attribution():
    data = routed(failed_overrides={2: {}, 3: {}})
    assert not any(g["retry"] for g in data["groups"])
    assert data["last_rejection"]["attribution"][0]["reason"] == "no_matching_repair"
    assert "item-4" in data["protected_behaviors"]
    assert all(g["contrast"] != "item-4" for g in data["groups"])


def test_multiple_counterexamples_split_by_field_condition_and_actual_transition():
    packet = routed(
        failed_overrides={
            4: {"owner": "audit", "open": False},
            5: {"owner": "ops"},
            6: {"owner": "audit"},
        }
    )
    linked = {
        (a["id"], a["field"]): a["fixed_ids"] for a in packet["last_rejection"]["attribution"]
    }
    assert linked == {
        ("item-4", "owner"): ["item-2", "item-3"],
        ("item-4", "open"): [],
        ("item-5", "owner"): ["item-0", "item-1"],
        ("item-6", "owner"): [],
    }
    assert {g["condition"]: g["counterexamples"] for g in packet["groups"]} == {
        "合同": ["item-4"],
        "账号": ["item-5"],
    }
    # Category fits one group and action fits another. Neither is enough.
    wrong_action = routed(failed_overrides={4: {"owner": "ops"}})
    assert not any(g["retry"] for g in wrong_action["groups"])


def test_critical_field_on_a_partially_wrong_case_is_never_a_preserve_id():
    data = routed(parent_overrides={4: {"open": False}})
    contract = data["focus"]["priority"]
    assert contract["condition"] == "合同" and contract["counterexamples"] == ["item-4"]
    assert contract["contrast"] != "item-4"
    assert data["protected_behaviors"]["item-4"] == ["owner"]
    assert data["last_rejection"]["critical_losses"] == {"item-4": ["owner"]}
    assert all(g["contrast"] != "item-4" for g in data["groups"])


def test_undeclared_strings_and_numbers_do_not_match_by_literal_value():
    packet = routed(enum_fields=())
    assert packet["last_rejection"]["attribution"][0]["reason"] == "unsupported_transition"
    assert not any(g["retry"] for g in packet["groups"])
    assert _transition({"actual": {"n": 3}}, {"actual": {"n": 4}}, "n", {"n"}) is None
    assert _transition({"actual": {"n": True}}, {"actual": {"n": 0}}, "n", set()) is None
    assert _transition({"actual": {"n": False}}, {"actual": {"n": True}}, "n", set()) == (
        False,
        True,
    )


def test_format_only_loss_stays_visible_and_unassigned():
    data = routed(failed_overrides={4: {"extra": True}})
    assert data["last_rejection"]["attribution"] == [
        {
            "id": "item-4",
            "field": None,
            "reason": "format_loss",
            "fixed_ids": [],
        }
    ]
    assert not any(g["retry"] for g in data["groups"])


def test_unsupported_parent_or_wrong_partition_is_not_used():
    cases, parent, failed, patch = incident()
    with pytest.raises(ValueError, match="stale_parent"):
        repair_feedback(TASK, cases, parent, failed, patch | {"parent_hash": "other"}, attempt=2)
    with pytest.raises(ValueError, match="失败稿"):
        repair_feedback(TASK, cases, parent, parent, patch, attempt=2)
    with pytest.raises(ValueError, match="开发"):
        repair_feedback(
            TASK,
            [cases[0].model_copy(update={"partition": "validation"}), *cases[1:]],
            parent,
            failed,
            patch,
            attempt=2,
        )
