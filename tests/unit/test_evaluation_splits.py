"""Tests for deterministic, persisted evaluation dataset partitions."""

from dataclasses import dataclass, replace

import pytest

from packages.evaluation.splits import (
    FrozenDatasetSplit,
    cases_for_ids,
    compute_dataset_hash,
    create_frozen_split,
    validate_frozen_split,
)


@dataclass(frozen=True)
class Case:
    id: int
    question: str
    expected_answer: str
    weight: float = 1.0
    case_type: str = "seed"
    inferred_intent: str | None = None
    inferred_target_fields: dict | None = None
    inferred_tool_params: dict | None = None
    confidence: float = 1.0
    parent_case_id: int | None = None


def make_cases(count: int) -> list[Case]:
    return [
        Case(id=index, question=f"question-{index}", expected_answer=f"answer-{index}")
        for index in range(1, count + 1)
    ]


def test_split_is_stable_across_repeated_calls_and_input_order():
    cases = make_cases(20)

    first = create_frozen_split(cases, seed=31415)
    second = create_frozen_split(list(reversed(cases)), seed=31415)

    assert first == second
    assert first.dataset_hash == compute_dataset_hash(cases)
    assert first.dataset_hash == compute_dataset_hash(reversed(cases))


def test_separated_split_is_60_20_20_disjoint_and_complete():
    cases = make_cases(10)
    split = create_frozen_split(cases, seed=7)

    assert split.mode == "separated"
    assert len(split.train_ids) == 6
    assert len(split.validation_ids) == 2
    assert len(split.locked_test_ids) == 2

    train = set(split.train_ids)
    validation = set(split.validation_ids)
    locked_test = set(split.locked_test_ids)
    assert train.isdisjoint(validation)
    assert train.isdisjoint(locked_test)
    assert validation.isdisjoint(locked_test)
    assert train | validation | locked_test == {case.id for case in cases}

    validate_frozen_split(split, cases)
    assert [case.id for case in cases_for_ids(cases, split.train_ids)] == list(split.train_ids)


def test_small_dataset_is_explicit_demo_without_locked_test():
    cases = make_cases(5)
    split = create_frozen_split(cases, seed=9)

    expected_ids = tuple(case.id for case in cases)
    assert split.mode == "demo"
    assert split.train_ids == expected_ids
    assert split.validation_ids == expected_ids
    assert split.locked_test_ids == ()
    validate_frozen_split(split, cases)


def test_persisted_snapshot_round_trip_and_dataset_hash_drift_detection():
    cases = make_cases(12)
    original = create_frozen_split(cases, seed=123)

    restored = FrozenDatasetSplit.from_dict(original.to_dict())
    assert restored == original
    validate_frozen_split(restored, list(reversed(cases)))

    changed = list(cases)
    changed[0] = replace(changed[0], question="changed after split was frozen")
    with pytest.raises(ValueError, match="dataset changed"):
        validate_frozen_split(restored, changed)

    skill_metadata_changed = list(cases)
    skill_metadata_changed[0] = replace(
        skill_metadata_changed[0],
        inferred_intent="changed-tool",
        inferred_target_fields={"bond_id": "different"},
    )
    with pytest.raises(ValueError, match="dataset changed"):
        validate_frozen_split(restored, skill_metadata_changed)


def test_unknown_referenced_id_is_rejected():
    cases = make_cases(10)
    valid = create_frozen_split(cases, seed=4)
    malformed = replace(
        valid,
        train_ids=valid.train_ids + (999,),
    )

    with pytest.raises(ValueError, match="missing test cases"):
        validate_frozen_split(malformed, cases)


def test_overlapping_partitions_are_rejected():
    cases = make_cases(10)
    valid = create_frozen_split(cases, seed=5)
    overlap = valid.train_ids[0]
    malformed = replace(
        valid,
        validation_ids=valid.validation_ids + (overlap,),
    )

    with pytest.raises(ValueError, match="must be disjoint"):
        validate_frozen_split(malformed, cases)


def test_split_missing_an_available_case_is_rejected():
    cases = make_cases(10)
    valid = create_frozen_split(cases, seed=6)
    assert len(valid.train_ids) > 1
    malformed = replace(valid, train_ids=valid.train_ids[1:])

    with pytest.raises(ValueError, match="cover every available test case"):
        validate_frozen_split(malformed, cases)


def test_empty_dataset_cannot_be_split():
    with pytest.raises(ValueError, match="empty evaluation dataset"):
        create_frozen_split([])


def test_malformed_demo_and_unknown_split_versions_are_rejected():
    cases = make_cases(5)
    valid = create_frozen_split(cases, seed=2)

    with pytest.raises(ValueError, match="Demo dataset split"):
        validate_frozen_split(replace(valid, locked_test_ids=(cases[0].id,)), cases)
    with pytest.raises(ValueError, match="unsupported mode"):
        validate_frozen_split(replace(valid, mode="mystery"), cases)
    with pytest.raises(ValueError, match="unsupported strategy"):
        validate_frozen_split(replace(valid, strategy="future-v2"), cases)


def test_derived_case_families_never_cross_partitions():
    cases = []
    for root_id in (1, 4, 7, 10):
        cases.extend(
            [
                Case(root_id, f"seed-{root_id}", f"answer-{root_id}"),
                Case(
                    root_id + 1,
                    f"variant-a-{root_id}",
                    f"answer-{root_id}",
                    parent_case_id=root_id,
                ),
                Case(
                    root_id + 2,
                    f"variant-b-{root_id}",
                    f"answer-{root_id}",
                    parent_case_id=root_id + 1,
                ),
            ]
        )

    split = create_frozen_split(cases, seed=41)
    partitions = [
        set(split.train_ids),
        set(split.validation_ids),
        set(split.locked_test_ids),
    ]

    assert split.mode == "separated"
    for root_id in (1, 4, 7, 10):
        family = {root_id, root_id + 1, root_id + 2}
        assert sum(family.issubset(partition) for partition in partitions) == 1
    validate_frozen_split(split, cases)

    root_family = {1, 2, 3}
    source_partition = next(
        partition for partition in partitions if root_family.issubset(partition)
    )
    destination_partition = next(
        partition for partition in partitions if partition is not source_partition
    )
    moved_id = 3
    malformed_partitions = [set(partition) for partition in partitions]
    malformed_partitions[partitions.index(source_partition)].remove(moved_id)
    malformed_partitions[partitions.index(destination_partition)].add(moved_id)
    malformed = replace(
        split,
        train_ids=tuple(sorted(malformed_partitions[0])),
        validation_ids=tuple(sorted(malformed_partitions[1])),
        locked_test_ids=tuple(sorted(malformed_partitions[2])),
    )
    with pytest.raises(ValueError, match="same seed"):
        validate_frozen_split(malformed, cases)


def test_too_few_independent_families_falls_back_to_demo_mode():
    cases = [
        Case(1, "seed-1", "a"),
        Case(2, "v1", "a", parent_case_id=1),
        Case(3, "v2", "a", parent_case_id=1),
        Case(4, "seed-2", "b"),
        Case(5, "v3", "b", parent_case_id=4),
        Case(6, "v4", "b", parent_case_id=4),
    ]

    split = create_frozen_split(cases, seed=9)

    assert split.mode == "demo"
    assert split.locked_test_ids == ()
