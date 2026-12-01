"""Deterministic dataset splits for reproducible optimization runs.

The optimizer is allowed to inspect only the train partition. Validation is
used for candidate selection and regression checks. The locked acceptance
partition is withheld until a final candidate has been selected, then used as
a one-shot release gate (not claimed as a reporting-only academic test set).
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence


@dataclass(frozen=True)
class FrozenDatasetSplit:
    """A split snapshot that can be stored verbatim in ``Run.run_config``."""

    train_ids: tuple[int, ...]
    validation_ids: tuple[int, ...]
    locked_test_ids: tuple[int, ...]
    seed: int
    dataset_hash: str
    mode: str = "separated"
    strategy: str = "deterministic_family_shuffle_v2"

    def to_dict(self) -> dict:
        return {
            "train_ids": list(self.train_ids),
            "validation_ids": list(self.validation_ids),
            "locked_test_ids": list(self.locked_test_ids),
            "seed": self.seed,
            "dataset_hash": self.dataset_hash,
            "mode": self.mode,
            "strategy": self.strategy,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "FrozenDatasetSplit":
        return cls(
            train_ids=tuple(int(v) for v in value.get("train_ids", []) or []),
            validation_ids=tuple(int(v) for v in value.get("validation_ids", []) or []),
            locked_test_ids=tuple(int(v) for v in value.get("locked_test_ids", []) or []),
            seed=int(value.get("seed", 0) or 0),
            dataset_hash=str(value.get("dataset_hash", "") or ""),
            mode=str(value.get("mode", "separated") or "separated"),
            strategy=str(
                value.get("strategy", "deterministic_shuffle_v1")
                or "deterministic_shuffle_v1"
            ),
        )


def compute_dataset_hash(test_cases: Iterable[object]) -> str:
    """Hash evaluation-relevant fields without serializing private metadata."""

    records = []
    for case in sorted(test_cases, key=lambda item: int(getattr(item, "id"))):
        case_type = getattr(case, "case_type", None)
        confidence = getattr(case, "confidence", 1.0)
        weight = getattr(case, "weight", 1.0)
        records.append(
            {
                "id": int(getattr(case, "id")),
                "case_type": str(getattr(case_type, "value", case_type) or ""),
                "question": str(getattr(case, "question", "") or ""),
                "expected_answer": str(getattr(case, "expected_answer", "") or ""),
                "inferred_intent": str(getattr(case, "inferred_intent", "") or ""),
                "inferred_target_fields": getattr(
                    case, "inferred_target_fields", None
                ),
                "inferred_tool_params": getattr(case, "inferred_tool_params", None),
                "confidence": float(0.0 if confidence is None else confidence),
                "parent_case_id": getattr(case, "parent_case_id", None),
                "weight": float(1.0 if weight is None else weight),
            }
        )
    payload = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _case_families(test_cases: Sequence[object]) -> list[tuple[int, ...]]:
    """Group a seed and all of its derived descendants into one split unit."""

    parent_by_id = {
        int(getattr(case, "id")): (
            int(getattr(case, "parent_case_id"))
            if getattr(case, "parent_case_id", None) is not None
            else None
        )
        for case in test_cases
    }

    def root_id(case_id: int) -> int:
        current = case_id
        seen = {case_id}
        while parent_by_id.get(current) is not None:
            parent = parent_by_id[current]
            if parent in seen:
                raise ValueError("Evaluation case lineage contains a cycle")
            seen.add(parent)
            if parent not in parent_by_id:
                return parent
            current = parent
        return current

    grouped: dict[int, list[int]] = {}
    for case_id in sorted(parent_by_id):
        grouped.setdefault(root_id(case_id), []).append(case_id)
    return [tuple(grouped[root]) for root in sorted(grouped)]


def _take_family_groups(
    pool: list[tuple[int, ...]],
    *,
    target_case_count: int,
    minimum_remaining_groups: int,
) -> list[tuple[int, ...]]:
    """Take whole families while staying as close as possible to a target size."""

    selected: list[tuple[int, ...]] = []
    selected_count = 0
    while len(pool) > minimum_remaining_groups:
        next_group = pool[0]
        current_distance = abs(selected_count - target_case_count)
        next_distance = abs(selected_count + len(next_group) - target_case_count)
        if selected and next_distance >= current_distance:
            break
        selected.append(pool.pop(0))
        selected_count += len(next_group)
    if not selected and len(pool) > minimum_remaining_groups:
        selected.append(pool.pop(0))
    return selected


def create_frozen_split(
    test_cases: Sequence[object],
    *,
    seed: int = 0,
    minimum_separated_cases: int = 6,
) -> FrozenDatasetSplit:
    """Create a deterministic 60/20/20 split.

    Very small datasets are explicitly marked ``demo``.  They reuse all cases
    for train and validation and have no locked test set, so reports cannot
    mistake their scores for a held-out evaluation.
    """

    if not test_cases:
        raise ValueError("Cannot split an empty evaluation dataset")

    ordered_ids = [
        int(getattr(case, "id"))
        for case in sorted(test_cases, key=lambda item: int(getattr(item, "id")))
    ]
    dataset_hash = compute_dataset_hash(test_cases)
    families = _case_families(test_cases)

    if len(ordered_ids) < minimum_separated_cases or len(families) < 3:
        ids = tuple(ordered_ids)
        return FrozenDatasetSplit(
            train_ids=ids,
            validation_ids=ids,
            locked_test_ids=(),
            seed=seed,
            dataset_hash=dataset_hash,
            mode="demo",
        )

    shuffled_families = families[:]
    random.Random(seed).shuffle(shuffled_families)
    count = len(ordered_ids)
    test_count = max(1, int(round(count * 0.20)))
    validation_count = max(1, int(round(count * 0.20)))
    locked_groups = _take_family_groups(
        shuffled_families,
        target_case_count=test_count,
        minimum_remaining_groups=2,
    )
    validation_groups = _take_family_groups(
        shuffled_families,
        target_case_count=validation_count,
        minimum_remaining_groups=1,
    )
    locked_test_ids = tuple(
        sorted(case_id for group in locked_groups for case_id in group)
    )
    validation_ids = tuple(
        sorted(case_id for group in validation_groups for case_id in group)
    )
    train_ids = tuple(
        sorted(case_id for group in shuffled_families for case_id in group)
    )
    return FrozenDatasetSplit(
        train_ids=train_ids,
        validation_ids=validation_ids,
        locked_test_ids=locked_test_ids,
        seed=seed,
        dataset_hash=dataset_hash,
    )


def validate_frozen_split(split: FrozenDatasetSplit, test_cases: Sequence[object]) -> None:
    """Reject dataset drift or malformed persisted split snapshots."""

    if split.dataset_hash != compute_dataset_hash(test_cases):
        raise ValueError("Evaluation dataset changed after the run split was frozen")

    available = {int(getattr(case, "id")) for case in test_cases}
    partitions = (set(split.train_ids), set(split.validation_ids), set(split.locked_test_ids))
    partition_values = (split.train_ids, split.validation_ids, split.locked_test_ids)
    if split.mode not in {"demo", "separated"}:
        raise ValueError("Frozen dataset split has an unsupported mode")
    if split.strategy not in {
        "deterministic_shuffle_v1",
        "deterministic_family_shuffle_v2",
    }:
        raise ValueError("Frozen dataset split has an unsupported strategy")
    if any(len(values) != len(set(values)) for values in partition_values):
        raise ValueError("Frozen dataset partitions cannot contain duplicate test cases")
    if any(not partition.issubset(available) for partition in partitions):
        raise ValueError("Frozen dataset split references missing test cases")
    covered = set().union(*partitions)
    if covered != available:
        raise ValueError("Frozen dataset split must cover every available test case")
    if split.mode == "demo":
        if partitions[0] != available or partitions[1] != available or partitions[2]:
            raise ValueError(
                "Demo dataset split must reuse every case for train and validation "
                "and keep locked test empty"
            )
    else:
        if not all(partitions):
            raise ValueError("Separated dataset split requires train, validation, and locked test cases")
        if partitions[0] & partitions[1] or partitions[0] & partitions[2] or partitions[1] & partitions[2]:
            raise ValueError("Separated dataset partitions must be disjoint")
        partition_by_id = {
            case_id: partition_name
            for partition_name, values in zip(
                ("train", "validation", "locked_test"), partition_values
            )
            for case_id in values
        }
        for family in _case_families(test_cases):
            family_partitions = {partition_by_id[case_id] for case_id in family}
            if len(family_partitions) > 1:
                raise ValueError(
                    "Derived cases from the same seed must stay in one partition"
                )


def cases_for_ids(test_cases: Sequence[object], ids: Sequence[int]) -> list[object]:
    by_id = {int(getattr(case, "id")): case for case in test_cases}
    return [by_id[case_id] for case_id in ids if case_id in by_id]
