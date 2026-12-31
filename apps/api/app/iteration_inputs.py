"""Project-scoped partition checks and transactional reservations for workbench runs."""

import secrets
from collections import Counter, defaultdict

from fastapi import HTTPException

from apps.api.app import models as m
from packages.evaluation.comparison import fingerprint
from packages.evaluation.splits import (
    FrozenDatasetSplit,
    family_hash,
    optimization_question_key,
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


def partition_index(items, rows, *, business=None, allow_repeats=False):
    """Match external input and final user message. Store only hashes for cross-plan checks."""
    inputs, families = {}, {}
    input_hashes, locked_families = {}, {}
    seen, duplicate = {}, None
    for pos, ((uid, row), (question, part)) in enumerate(zip(items.items(), rows, strict=True), 1):
        keys = [fingerprint([row.prompt.strip(), row.input]), _rendered(question)]
        # Include the optimizer's additional comparison, but keep exactly two
        # persisted hash keys per input for reservation and release.
        normalized = ("optimization", optimization_question_key(question))
        for key in (*keys, normalized):
            previous, partition = seen.setdefault(key, (pos, part))
            if previous == pos:
                continue
            if not allow_repeats or part != "train" or partition != "train":
                raise HTTPException(422, f"第 {previous} 题和第 {pos} 题的输入重复，请核对后去重")
            if duplicate is None:
                duplicate = [previous, pos]
        inputs.update(dict.fromkeys(keys, part))
        input_hashes[uid] = keys
        family = family_hash(row.family)
        families[family] = part  # Explicit plans already checked within-run isolation.
        if part == "locked_test":
            locked_families[uid] = family
    if business is not None:
        business.update(input_hashes=input_hashes, locked_families=locked_families)
    index = {"inputs": inputs, "families": families}
    if duplicate:
        index["duplicate_rows"] = duplicate
    return index


def iteration_notice(index):
    """Describe the first conflict without exposing any question or reference."""
    if not index.get("duplicate_rows"):
        return {}
    first, second = index["duplicate_rows"]
    return {
        "iteration_warning": (
            f"按改稿规则，第 {first} 题和第 {second} 题的输入重复。可单独评测，但不能继续自动迭代。"
            "检查时会忽略大小写和多余空格。"
            "需要改稿时请先核对答案，去重后再评测。想让同一题多答几遍，请设置「每题每版作答次数」。"
        )
    }


def check_project(db, project_id, index):
    """Check again on confirmation. Only dispatched/claimed tests are single use.

    An approved initial evaluation fixes intended partitions, including train-only
    plans. In particular a second evaluation cannot expose a reserved answer to
    development while its first iteration is still pending.
    """
    inputs, families = index["inputs"].copy(), index["families"].copy()
    snapshot = m.EvaluationPlan.snapshot["context"]
    for (previous,) in db.query(snapshot["split_index"]).filter(
        m.EvaluationPlan.project_id == project_id,
        m.EvaluationPlan.run_id.isnot(None),
        snapshot["mode"].as_string() == "automatic",
    ):
        if previous is None:  # Historical previews did not store an index.
            continue
        for key in previous["inputs"].keys() & inputs.keys():
            if previous["inputs"][key] != inputs[key]:
                raise HTTPException(409, "同项目已确认的评测中，这些输入属于其他分区")
        for key in previous["families"].keys() & families.keys():
            _check_family(previous["families"][key], families[key])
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
    return inputs, families


def check(db, business, items, cases):
    """Check preview and confirmation identically. Persist only after approval."""
    rows = ((c.question, c.partition) for c in cases)
    index = partition_index(items, rows, business=business)
    return check_project(db, business["project_id"], index)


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
