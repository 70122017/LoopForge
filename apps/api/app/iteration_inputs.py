"""Project-scoped partition checks and transactional reservations for workbench runs."""

import secrets
from collections import Counter, defaultdict

from fastapi import HTTPException

from apps.api.app import models as m
from packages.evaluation.comparison import fingerprint
from packages.evaluation.splits import (
    FrozenDatasetSplit,
    family_hash,
    partition_input_key,
    validate_frozen_split,
)


def _rendered(question):
    return fingerprint(["model_question", partition_input_key(question)])


def _check_input(previous, requested):
    if previous == "locked_test" or previous != requested:
        raise HTTPException(409, "同项目已有迭代使用或预占这些输入，不可跨分区或重复提交验收题")


def _check_family(previous, requested):
    if previous != requested:
        raise HTTPException(409, "同项目已有迭代使用或预占该题族，不可跨分区")


def _check_legacy(db, project_id, inputs, families):
    # Older IterationInput rows contain only the structured digest. The original
    # rendered question and family are still available in the frozen task.
    business = m.Run.run_config["business_iteration"]
    runs = (
        db.query(m.Run.task_id, m.Run.run_config)
        .join(m.OptimizationTask)
        .filter(
            m.OptimizationTask.project_id == project_id,
            business["seal"].as_string().is_not(None),
            business["reservation"].as_string().is_(None),
        )
    )
    for task_id, config in runs:
        split = FrozenDatasetSplit.from_dict(config["dataset_split"])
        partitions = {
            **dict.fromkeys(split.train_ids, "train"),
            **dict.fromkeys(split.validation_ids, "validation"),
            **dict.fromkeys(split.locked_test_ids, "locked_test"),
        }
        cases = (
            db.query(m.TestCase)
            .join(m.Dataset)
            .filter(m.Dataset.task_id == task_id, m.TestCase.id.in_(partitions))
            .all()
        )
        try:
            validate_frozen_split(split, cases)
        except ValueError as exc:
            raise HTTPException(409, "旧迭代的冻结题单不一致，无法核对分区") from exc
        for case in cases:
            key = _rendered(case.question)
            if key in inputs:
                _check_input(partitions[case.id], inputs[key])
        for case_id, family in split.families_by_id().items():
            if family in families:
                _check_family(partitions[case_id], families[family])


def check(db, business, items, cases):
    """Check preview and confirmation identically. Persist only after approval."""
    project_id = business["project_id"]
    inputs, families = {}, {}
    input_hashes, locked_families = {}, {}
    for (uid, row), case in zip(items.items(), cases, strict=True):
        # Keep the old answer/ID/order-independent key alongside the final user message.
        keys = [fingerprint([row.prompt.strip(), row.input]), _rendered(case.question)]
        if any(key in inputs for key in keys):
            raise HTTPException(422, "存在重复的业务输入，请核对题面与输入内容")
        inputs.update(dict.fromkeys(keys, case.partition))
        input_hashes[uid] = keys
        family = family_hash(case.family_id)
        families[family] = case.partition  # The plan already checked within-run isolation.
        if case.partition == "locked_test":
            locked_families[uid] = family

    _check_legacy(db, project_id, inputs, families)
    for previous in db.query(m.IterationInput).filter(
        m.IterationInput.project_id == project_id,
        m.IterationInput.input_sha.in_(inputs),
    ):
        _check_input(previous.partition, inputs.pop(previous.input_sha))
    for previous in db.query(m.IterationFamily).filter(
        m.IterationFamily.project_id == project_id,
        m.IterationFamily.family_sha.in_(families),
    ):
        _check_family(previous.partition, families[previous.family_sha])
        if previous.partition != "locked_test":
            del families[previous.family_sha]
    business.update(input_hashes=input_hashes, locked_families=locked_families)
    return inputs, families


def reserve(db, business, inputs, families):
    # Identical resubmissions can share the same preview seal after a release.
    # A delayed cleanup must never delete a newer run's reservations.
    project_id = business["project_id"]
    business["reservation"] = fingerprint([business["seal"], secrets.token_hex(16)])
    db.add_all(
        m.IterationInput(
            project_id=project_id,
            input_sha=key,
            partition=partition,
            seal=business["reservation"],
        )
        for key, partition in inputs.items()
    )
    counts = Counter(business["locked_families"].values())
    for family, partition in sorted(families.items()):
        key = {"project_id": project_id, "family_sha": family, "partition": partition}
        count = counts[family]
        if count and db.query(m.IterationFamily).filter_by(**key).update(
            {m.IterationFamily.locked_count: m.IterationFamily.locked_count + count}
        ):
            continue
        db.add(m.IterationFamily(**key, locked_count=count))
    db.flush()


def release_unused(db, business, used_ids):
    """Keep dispatched inputs and other runs' reservations, even in the same family."""
    unused = defaultdict(list)
    for uid, family in business.get("locked_families", {}).items():
        if uid not in used_ids:
            unused[family].extend(business["input_hashes"][uid])
    scope = {"project_id": business["project_id"], "partition": "locked_test"}
    for family, keys in sorted(unused.items()):
        deleted = (
            db.query(m.IterationInput)
            .filter_by(**scope, seal=business["reservation"])
            .filter(m.IterationInput.input_sha.in_(keys))
            .delete(synchronize_session=False)
        )
        if deleted:
            # Two unique keys per case. Only release the family after its last case.
            refs = db.query(m.IterationFamily).filter_by(**scope, family_sha=family)
            refs.update(
                {m.IterationFamily.locked_count: m.IterationFamily.locked_count - deleted // 2}
            )
            refs.filter_by(locked_count=0).delete(synchronize_session=False)


def settle_holdout(db, run, used_ids):
    business = run.run_config.get("business_iteration") or {}
    if business.get("api", {}).get("scope") == "temporary":
        from apps.api.app.personal_models import release_iteration

        release_iteration(db, run.id)
    if "input_hashes" in business and "locked_dispatched" not in run.run_config:
        release_unused(db, business, used_ids)
        run.run_config = {**run.run_config, "locked_dispatched": sorted(used_ids)}
