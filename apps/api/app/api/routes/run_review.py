"""Read-only comparison of execution records from one LoopForge run."""

from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy.orm import Session

from apps.api.app.models import Candidate, Execution, MetricDefinition, MetricResult, Run, TestCase
from packages.benchmark.reporting import LABELS
from packages.benchmark.review import Case, Trial, measure
from packages.evaluation.graders import Grader
from packages.evaluation.iteration_grading import GRADER_LABELS, load_grader
from packages.evaluation.splits import FrozenDatasetSplit, family_roots, validate_frozen_split
from packages.optimizers import TrainingReview

QUALITY = {"accuracy", "answer_correctness", "tool_selection_accuracy", "parameter_accuracy"}


def _partition(run, records, db):
    frozen = run.run_config.get("dataset_split")
    ids = {record.test_case_id for record in records}
    if frozen is not None:
        split = FrozenDatasetSplit.from_dict(frozen)
        ids.update(split.train_ids + split.validation_ids + split.locked_test_ids)
    query = db.query(TestCase).filter(TestCase.id.in_(ids))
    if db.info.get("actor"):
        from apps.api.app.models import Dataset

        query = query.join(Dataset).filter(Dataset.task_id == run.task_id)
    cases = query.order_by(TestCase.id).all()
    if not ids or len(cases) != len(ids):
        raise HTTPException(409, "执行记录或题目不完整，暂时无法复查。")
    if frozen is None:
        return cases, dict.fromkeys(ids, "history"), {}
    try:
        validate_frozen_split(split, cases)
    except ValueError as exc:
        raise HTTPException(409, "题目与本次运行冻结的题单不一致，已停止复查。") from exc
    if split.mode in {"demo", "fixed"}:
        return cases, dict.fromkeys(ids, split.mode), {}
    return cases, {
        **dict.fromkeys(split.train_ids, "dev"),
        **dict.fromkeys(split.validation_ids, "validation"),
        **dict.fromkeys(split.locked_test_ids, "holdout"),
    }, split.families_by_id()


def _observation(record, expected, required, scores, threshold, reason_code, rescore):
    if record is None:
        return [], {"passed": None, "reason": "missing"}
    trial = Trial(
        answer=record.answer,
        status="error" if record.is_error else "ok",
        elapsed_ms=record.latency_ms,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
    )
    # Match LoopRunner's failure-analysis threshold when quality scores exist.
    # Never mix answer matching and judge scores within the same run.
    if record.is_error:
        passed, reason = None, "error"
    elif rescore:
        passed, reason = rescore.grade(record.answer, expected)
        passed = bool(passed)
    elif required:
        if not required.issubset(scores):
            passed, reason = None, "missing_score"
        else:
            passed = all(scores[name] >= threshold for name in required)
            reason = "ok" if passed else reason_code or "low_score"
    elif expected is None or record.answer is None:
        passed, reason = None, "unavailable"
    else:
        passed = record.answer == expected
        reason = "ok" if passed else "wrong_answer"
    return [trial], {"answer": record.answer, "scores": scores, "passed": passed, "reason": reason}


def _skillopt_retest(run, candidate, records, partition, scores):
    """Separate only a complete, explicitly recorded ordinary gate and final retest."""
    try:
        [report] = run.reports
        search = report.candidate_comparison["search"]
        [step] = [s for s in search["attempts"] if s.get("candidate_id") == candidate.id]
        gate, final = step["validation_batch"], step["final_validation_batch"]
        if (
            search["review_protocol"] != "official_defaults_v1"
            or step["version_id"] != candidate.artifact_version_id
            or step["upstream_action"] not in {"accept", "accept_new_best"}
            or search["upstream"]["final_validation_reused"] is not False
            or search["upstream"]["current_version_id"] != step["version_id"]
            or not 0 <= gate < final == search["upstream"]["final_validation_batch"]
        ):
            return {}
        available = {
            r.id: r
            for r in records
            if r.artifact_version_id == step["version_id"]
            and partition[r.test_case_id] == "validation"
        }
        cases = {uid for uid, part in partition.items() if part == "validation"}
        retest = {}
        for index in (gate, final):
            batch = search["batches"][index]
            if (
                batch["partition"] != "validation"
                or batch["candidate_id"] != candidate.id
                or batch["version_id"] != step["version_id"]
                or batch["final_validation"] is not (index == final)
                or len(batch["case_ids"]) != len(cases)
                or set(batch["case_ids"]) != cases
            ):
                return {}
            for uid, eid, value in zip(
                batch["case_ids"], batch["execution_ids"], batch["scores"], strict=True
            ):
                row = available.pop(eid)
                if row.test_case_id != uid or row.is_error or scores[eid]["accuracy"] != value:
                    return {}
                if index == final:
                    retest[uid] = row
        return {} if available else retest
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return {}


def compare_run(db: Session, run_id: int, candidate_id: int | None = None, rescore_json=False):
    candidate = (
        db.query(Candidate).filter_by(run_id=run_id, id=candidate_id).first()
        if candidate_id is not None
        else None
    )
    run = db.get(Run, run_id)
    if not run or (candidate_id is not None and not candidate):
        raise HTTPException(404, "该运行没有此候选版本。")
    baseline, target = (
        run.start_artifact_version_id,
        candidate.artifact_version_id if candidate else None,
    )
    if not baseline or baseline == target:
        raise HTTPException(409, "本次运行缺少可区分的基线版本。")
    if target and db.info.get("actor"):
        from apps.api.app.access import check_version

        check_version(db, run.task_id, target)
    records = (
        db.query(Execution)
        .filter(Execution.run_id == run_id, Execution.artifact_version_id.in_([baseline, target]))
        .all()
    )
    cases, partition, families = _partition(run, records, db)
    if not families:
        try:
            families = {uid: str(root) for uid, root in family_roots(cases).items()}
        except ValueError as exc:
            raise HTTPException(409, "题目派生关系存在循环，无法核对题族。") from exc
    plan = run.run_config.get("optimizer") or {}
    official = plan.get("engine") in {"gepa", "skillopt"}
    review = plan.get("training_review")
    if review:
        by_id = {c.id: c for c in cases}
        train = [by_id[i] for i in run.run_config["dataset_split"]["train_ids"]]
        try:
            review = TrainingReview.model_validate(review)
            eligible = {c.id for c in review.eligible(train)}
        except ValueError as exc:
            raise HTTPException(409, "开发题复核信息不一致。") from exc
        excluded = {c.id for c in train} - eligible
        if any(r.test_case_id in excluded for r in records):
            raise HTTPException(409, "已隔离的开发题出现执行记录，请检查搜索。")
        cases = [c for c in cases if c.id not in excluded]
    if official:
        # Parent/child minibatches are resampled and have no paired repeat index.
        # Keep every observation in the search trace, outside the paired report.
        cases = [c for c in cases if partition[c.id] != "dev"]
        records = [r for r in records if partition[r.test_case_id] != "dev"]
    definitions = dict(
        db.query(MetricDefinition.id, MetricDefinition.name)
        .filter(MetricDefinition.run_id == run_id, MetricDefinition.name.in_(QUALITY))
        .all()
    )
    scores = defaultdict(dict)
    reasons = {}
    if definitions:
        for metric in db.query(MetricResult).filter(
            MetricResult.metric_definition_id.in_(definitions),
            MetricResult.execution_id.in_([r.id for r in records]),
        ):
            scores[metric.execution_id][definitions[metric.metric_definition_id]] = metric.score
            if (metric.detail or {}).get("reason"):
                reasons[metric.execution_id] = metric.detail["reason"]
    retest = {}
    by_case = {(r.test_case_id, r.artifact_version_id): r for r in records}
    if len(by_case) != len(records) and candidate and plan.get("engine") == "skillopt":
        retest = _skillopt_retest(run, candidate, records, partition, scores)
        records = [r for r in records if r is not retest.get(r.test_case_id)]
        by_case = {(r.test_case_id, r.artifact_version_id): r for r in records}
    if len(by_case) != len(records):
        raise HTTPException(409, "同一版本有多次执行且没有配对序号，无法可靠对比。")
    required = set(definitions.values())
    threshold = run.run_config.get("reflection_quality_threshold", 0.5)
    note = (
        f"沿用原运行的逐题质量分，各项均达到 {threshold} 计为通过。"
        if required
        else "旧记录没有逐题质量分，按答案与参考文本完全一致复查，措辞差异也会计为不匹配。"
    )
    can_rescore = not definitions and not run.run_config.get("dataset_split")
    rescore = None
    if rescore_json:
        if not can_rescore:
            raise HTTPException(409, "仅未保存评分和划分的历史记录支持临时复算。")
        rescore = Grader(kind="json")
        for item in cases:
            try:
                rescore.reference(item.expected_answer or "")
            except ValueError as exc:
                raise HTTPException(
                    422, f"题目 #{item.id} 的参考答案不是有效 JSON，无法统一复算。"
                ) from exc
        note = "临时按 JSON 结构复算。忽略对象键顺序和排版，保留数组顺序及值类型。"
    elif run.run_config.get("grader"):
        grader = load_grader(run.run_config["grader"])
        note = f"使用{GRADER_LABELS[grader.kind]}。"
        if grader.kind == "judge":
            note += f"分数达到 {threshold} 计为通过。"
        if grader.kind == "numeric":
            if grader.numeric_key:
                note += "只核对 JSON 的 answer 数值字段。"
            note += (
                f"绝对容差 {grader.abs_tol}，相对容差 {grader.rel_tol}，取两者允许误差的较大值。"
            )
    if "fixed" in partition.values():
        note += "固定题单仅用于本次测评，不作为独立验收。"
    elif "holdout" not in partition.values():
        note += "本次运行没有独立验收题。"
    if review:
        note += f"开发题复核 {review.version}：{len(excluded)} 题隔离，不计作缺失。"
    if official:
        engine = "SkillOpt" if plan["engine"] == "skillopt" else "GEPA"
        note += f"{engine} 重复采样的开发题只记录在搜索明细中，逐题对比仅含验证与锁定验收。"
    if retest:
        hits = sum(scores[r.id]["accuracy"] >= threshold for r in retest.values())
        note += f"验证对比采用选稿时的答卷。末次复验 {hits}/{len(retest)}，单独列出。"
    note += "复查不改变原优化得分或推荐。"
    rows, groups = {}, defaultdict(list)
    for item in cases:
        split = partition[item.id]
        locked = split == "holdout"
        key = str(item.id)
        row = {
            "id": key,
            "repeat": 1,
            "split": split,
            "family": families[item.id],
            "title": "锁定验收题" if locked else item.question,
            "expected": None if locked else item.expected_answer,
        }
        trials = {}
        for name, version in (("baseline", baseline), ("candidate", target)):
            if version is None:
                continue
            record = by_case.get((item.id, version))
            trials[name], obs = _observation(
                record,
                item.expected_answer,
                required,
                scores.get(record.id, {}) if record else {},
                threshold,
                reasons.get(record.id) if record else None,
                rescore,
            )
            row[name] = {k: obs[k] for k in ("passed", "reason")} if locked else obs
        if item.id in retest:
            record = retest[item.id]
            _, row["final_validation"] = _observation(
                record,
                item.expected_answer,
                required,
                scores[record.id],
                threshold,
                reasons.get(record.id),
                rescore,
            )
        if not candidate:
            rows[key, 1] = row
            continue
        row["outcome"] = LABELS.get(
            (row["baseline"]["passed"], row["candidate"]["passed"]), "missing"
        )
        rows[key, 1] = row
        case = Case(
            id=key,
            family=row["family"],
            split=split if split in {"holdout", "validation"} else "dev",
            expected=item.expected_answer,
            **trials,
        )
        groups[split].append(case)
        groups["all"].append(case)
    if not candidate:
        return {"run_id": run.id, "rows": list(rows.values()), "note": note}
    return {
        "source": "run",
        "can_rescore": can_rescore,
        "rescored": rescore_json,
        "run_id": run.id,
        "candidate_id": candidate.id,
        "baseline": run.start_artifact_version.version_label
        if run.start_artifact_version
        else f"版本 #{baseline}",
        "candidate": candidate.artifact_version.version_label
        if candidate.artifact_version
        else f"版本 #{target}",
        "note": note,
        "splits": {k: measure(group, 1, rows) for k, group in groups.items()},
        "rows": list(rows.values()),
    }
