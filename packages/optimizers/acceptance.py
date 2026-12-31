"""One-shot group acceptance for deferred web searches. Never invoke on page load."""

import hashlib
import json
import random
from collections import defaultdict

from apps.api.app.models import Candidate, Execution, Project, Report, Run, RunPhase, TaskStatus
from packages.benchmark.reporting import paired, ratio
from packages.evaluation.splits import FrozenDatasetSplit, cases_for_ids, validate_frozen_split
from packages.loop_core.budget import BudgetConfig
from packages.optimizers import AcceptanceBudget

ARMS = {("legacy", None): "B", ("gepa", "current_best"): "C", ("gepa", "pareto"): "D"}


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def frozen_identity(run, split, cases, start, winner):
    """Use content, not auto-incremented case IDs, to compare separate web tasks."""
    config = run.run_config
    plan = config["optimizer"]
    by_id = {c.id: c for c in cases}
    partitions = [
        [(by_id[i].question, by_id[i].expected_answer) for i in ids]
        for ids in (split.train_ids, split.validation_ids, split.locked_test_ids)
    ]
    model_keys = ("provider", "model_name", "api_base", "temperature", "max_tokens", "seed")
    if plan.get("acceptance_budget"):
        model_keys += ("output_limit", "json_output", "thinking_disabled")
    models = [{k: config[role].get(k) for k in model_keys} for role in ("test_model", "gepa_model")]
    settings = [
        partitions,
        start.content,
        run.task.optimization_goal,
        config["grader"],
        models,
        config.get("optimizer_seed"),
        config.get("target_seed"),
        split.seed,
        plan.get("max_target_calls"),
        plan.get("max_optimizer_calls"),
        config.get("max_tokens"),
        config.get("max_seconds"),
    ]
    # Keep the fingerprint of pre-G02 deferred runs compatible.
    if plan.get("reflection", "standard") != "standard":
        raise ValueError("三组统一验收仅适用于原始反思协议")
    if plan.get("training_review"):
        settings.append(plan["training_review"])
    if config.get("cohort_batch_protocol"):
        settings.append(config["cohort_batch_protocol"])
    if plan.get("acceptance_budget"):
        settings.extend(
            [
                plan["acceptance_budget"],
                run.task.project.adapter_type,
                (run.task.project.adapter_config or {}).get("full_output"),
                split.strategy,
                split.family_hashes,
                run.max_rounds,
                config["max_candidates_per_round"],
                {
                    k: config.get(k)
                    for k in (
                        "regression_threshold",
                        "regression_metric_tolerances",
                        "regression_absolute_tolerances",
                        "minimum_improvement",
                        "critical_case_ids",
                        "critical_case_min_score",
                        "execution_source",
                        "optimization_direction",
                    )
                },
            ]
        )
    return {
        "comparison": _digest(settings),
        "engine": plan["engine"],
        "selection": plan.get("selection"),
        "winner": _digest([winner.id, winner.artifact_version.content]) if winner else None,
    }


def _reviewed_schedule(run, report, protocol):
    trace = (report.candidate_comparison or {}).get("search") or {}
    if trace.get("batch_protocol") != protocol:
        raise ValueError("GEPA 抽题协议不一致")
    attempts = trace.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != run.current_round:
        raise ValueError("GEPA 抽题记录不完整，停止验收")
    cfg = run.run_config
    excluded = (cfg["optimizer"].get("training_review") or {}).get("excluded_positions", [])
    positions = {
        ident: i for i, ident in enumerate(cfg["dataset_split"]["train_ids"], 1) if i not in excluded
    }
    schedule = []
    for number, row in enumerate(attempts, 1):
        batch = [positions.get(ident) for ident in row.get("training_ids", [])]
        if (
            row.get("round") != number or not batch or None in batch
            or batch != row.get("training_positions")
        ):
            raise ValueError("GEPA 开发题批次不一致，停止验收")
        schedule.append(batch)
    return schedule


async def accept_frozen_group(runner, run_ids):
    """Explicit backend operation. Validate and claim B/C/D together before any calls."""
    if len(run_ids) != 3 or len(set(run_ids)) != 3:
        raise ValueError("统一验收需要三个不同的运行，分别为旧版、current_best 和 pareto")
    with runner.db_session_factory() as db:
        jobs = []
        arms, comparisons = set(), set()
        for ident in sorted(run_ids):
            run = db.get(Run, ident)
            if not run or run.phase != RunPhase.COMPLETED:
                raise ValueError("有运行尚未完成")
            cfg = run.run_config
            if not (cfg.get("optimizer") or {}).get("defer_locked"):
                raise ValueError("没有待统一验收的冻结结果")
            report = db.query(Report).filter_by(run_id=ident).one()
            summary = json.loads(report.summary)
            if summary.get("recommendation") != "pending_acceptance":
                raise ValueError("该组已解封，不可重复验收")
            winner_id = summary["validation_winner_id"]
            winner = (
                db.query(Candidate).filter_by(run_id=ident, id=winner_id).one()
                if winner_id
                else None
            )
            cases = runner._load_test_cases(db, run.task_id)
            split = FrozenDatasetSplit.from_dict(cfg["dataset_split"])
            validate_frozen_split(split, cases)
            locked = cases_for_ids(cases, split.locked_test_ids)
            if (
                not locked
                or db.query(Execution)
                .filter(
                    Execution.run_id == ident, Execution.test_case_id.in_(split.locked_test_ids)
                )
                .first()
            ):
                raise ValueError("缺少未使用的锁定题")
            identity = frozen_identity(run, split, cases, run.start_artifact_version, winner)
            if identity != cfg.get("frozen_search"):
                raise ValueError("冻结后的版本、题单或配置发生变化")
            comparisons.add(identity["comparison"])
            arms.add((identity["engine"], identity["selection"]))
            jobs.append((run, report, summary, winner, locked))
        if len(comparisons) != 1 or arms != set(ARMS):
            raise ValueError("组别不全，或各组冻结题单、起点、评分器、模型或预算不一致")
        jobs.sort(key=lambda job: _arm(job[0]))
        protocol = jobs[0][0].run_config.get("cohort_batch_protocol")
        if protocol:
            schedules = [_reviewed_schedule(run, report, protocol) for run, report, *_ in jobs[1:]]
            # Unequal early stopping is allowed; shared rounds must see the same examples.
            if any(c != d for c, d in zip(*schedules)):
                raise ValueError("GEPA 两组共同轮次的开发题批次不一致，停止验收")
        limits = jobs[0][0].run_config["optimizer"].get("acceptance_budget")
        if limits:
            limits = AcceptanceBudget.model_validate(limits)
            pool = runner.budget_factory(BudgetConfig(**limits.model_dump(), max_optimizer_calls=0))
            pool.require_batch(len(jobs[0][4]) * (1 + sum(job[3] is not None for job in jobs)))
            budgets = [pool] * len(jobs)
        else:
            budgets = [_legacy_budget(runner, *job) for job in jobs]
        for run, report, summary, *_ in jobs:
            # Atomic compare-and-swap prevents two callers from releasing the same cohort.
            summary["recommendation"] = "acceptance_in_progress"
            updated = (
                db.query(Report)
                .filter(Report.id == report.id, Report.summary == report.summary)
                .update(
                    {Report.summary: json.dumps(summary, ensure_ascii=False)},
                    synchronize_session=False,
                )
            )
            if updated != 1:
                raise ValueError("此组验收已由其他进程启动")
            run.phase = RunPhase.REPORTING
            run.task.status = TaskStatus.RUNNING
        db.commit()
        try:
            results = {}
            baseline = None
            for job, budget in zip(jobs, budgets, strict=True):
                result = await _evaluate_one(runner, db, *job, budget, baseline)
                results[_arm(job[0])] = result
                if limits and baseline is None:
                    baseline = result["baseline_executions"]
            cohort = _comparison(jobs, results, pool.snapshot()) if limits else None
            for job, budget in zip(jobs, budgets, strict=True):
                run, report, summary, winner, _ = job
                _finish(run, report, summary, winner, budget, results[_arm(run)], cohort)
            db.commit()
            return cohort
        except Exception:
            db.rollback()
            for job, budget in zip(jobs, budgets, strict=True):
                run, report, summary, *_ = job
                if run.phase == RunPhase.REPORTING:
                    summary["recommendation"] = "acceptance_incomplete"
                    report.summary = json.dumps(summary, ensure_ascii=False)
                    run.phase, run.task.status = RunPhase.FAILED, TaskStatus.FAILED
                    run.stop_reason = "group_acceptance_incomplete"
                    failed = budget.snapshot()
                    run.run_config = {**run.run_config, "failed_budget": failed}
                    if limits:
                        report.resource_consumption = {
                            **report.resource_consumption, "failed_cohort_budget": failed,
                        }
            db.commit()
            raise


def _arm(run):
    plan = run.run_config["optimizer"]
    return ARMS[plan["engine"], plan.get("selection")]


def _legacy_budget(runner, run, report, summary, winner, locked):
    cfg = run.run_config
    budget = runner.budget_factory(
        BudgetConfig(
            max_rounds=run.max_rounds,
            max_seconds=cfg.get("max_seconds"),
            max_tokens=cfg.get("max_tokens"),
            max_target_calls=cfg["optimizer"].get("max_target_calls"),
            max_optimizer_calls=cfg["optimizer"].get("max_optimizer_calls"),
            max_candidates_per_round=cfg["max_candidates_per_round"],
        )
    )
    budget.restore(report.resource_consumption["budget"])
    budget.require_batch(len(locked) * (2 if winner else 1))
    return budget


async def _evaluate_one(runner, db, run, report, summary, winner, locked, budget, baseline):
    cfg = run.run_config
    metrics = runner._load_eval_config(cfg, "prompt")
    definitions = runner._ensure_metric_definitions(db, run, metrics)
    project = db.get(Project, run.task.project_id)
    adapter = runner._create_adapter(project, runner._load_test_llm_config(cfg))
    if not cfg["optimizer"].get("acceptance_budget"):
        budget.restore(report.resource_consumption["budget"])
    try:
        if getattr(adapter, "llm", None) is not None:
            adapter.llm.before_retry = lambda tag: budget.record_call("target", retry=True)
        return await runner._evaluate_locked_test(
            db=db,
            run=run,
            adapter=adapter,
            llm_client=None,
            start_version=run.start_artifact_version,
            best_candidate=winner,
            locked_test_cases=locked,
            eval_config=metrics,
            metric_definitions=definitions,
            metric_references=cfg["metric_references"],
            budget=budget,
            regression_threshold=cfg.get("regression_threshold", 0.95),
            regression_metric_tolerances=cfg.get("regression_metric_tolerances", {}),
            regression_absolute_tolerances=cfg.get("regression_absolute_tolerances", {}),
            regression_metric_names={"accuracy"},
            require_usage=runner._requires_usage(metrics, cfg),
            shared_baseline=baseline,
        )
    finally:
        await runner._close_resource(adapter)


def _paired_by_family(old, new, planned, families, seed):
    """Percentile interval on paired deltas; resample entire companies, not questions."""
    result = paired(old, new, planned)
    groups = defaultdict(list)
    for key, family in zip(planned, families, strict=True):
        if old[key] is not None and new[key] is not None:
            groups[family].append(int(new[key]) - int(old[key]))
    result.update(families=len(groups), family_interval_pp=None)
    if len(groups) < 2 or result["missing"]:
        return result
    units = [(sum(values), len(values)) for values in groups.values()]
    rng = random.Random(seed)
    draws = []
    for _ in range(2000):
        sample = rng.choices(units, k=len(units))
        draws.append(100 * sum(v for v, _ in sample) / sum(n for _, n in sample))
    draws.sort()
    result["family_interval_pp"] = [draws[49], draws[1949]]
    return result


def _comparison(jobs, results, usage):
    """Compare frozen versions before applying the release decision. Never return answers."""
    original = results["B"]["baseline_outcomes"]
    planned = [(i + 1, 1) for i in range(len(original))]
    split = FrozenDatasetSplit.from_dict(jobs[0][0].run_config["dataset_split"])
    families = split.family_hashes[-len(planned) :] or split.locked_test_ids
    scores = {"A": dict(zip(planned, original, strict=True))}
    for arm, result in results.items():
        values = result.get("candidate_outcomes", original)
        scores[arm] = dict(zip(planned, values, strict=True))
    return {
        "planned": len(planned),
        "baseline_source_run_id": jobs[0][0].id,
        "arms": {_arm(job[0]): job[0].id for job in jobs},
        "unchanged": [a for a, result in results.items() if "candidate_outcomes" not in result],
        "accuracy": {
            a: ratio(
                sum(v is True for v in rows.values()), sum(v is not None for v in rows.values())
            )
            for a, rows in scores.items()
        },
        "pairs": {
            f"{new}-{old}": _paired_by_family(
                scores[old], scores[new], planned, families, split.seed
            )
            for new, old in ("BA", "CA", "DA", "DC")
        },
        "acceptance_budget": usage,
        "search_budgets": {_arm(job[0]): job[1].resource_consumption["budget"] for job in jobs},
    }


def _finish(run, report, summary, winner, budget, result, cohort):
    if cohort and any(p["missing"] for p in cohort["pairs"].values()):
        result["passed"] = False
        result["constraint_violations"].append("四组验收存在缺失，保留原版")
    if cohort and result["passed"]:
        interval = cohort["pairs"][_arm(run) + "-A"]["family_interval_pp"]
        if interval is None or interval[0] <= 0:
            result["passed"] = False
            result["constraint_violations"].append("按题族重采样后，净提升证据不足")
    selected = winner if result["passed"] else None
    report.recommended_candidate_id = selected.id if selected else None
    score = summary["validation_winner_score"] if selected else summary["baseline_score"]
    summary.update(
        recommendation="use_candidate" if selected else "keep_baseline",
        best_score=score,
        improvement=score - summary["baseline_score"],
        locked_partition_role="group_acceptance",
        locked_test_baseline_score=result["baseline_score"],
        locked_test_candidate_score=result["candidate_score"],
        locked_test_passed=result["passed"],
        locked_test_constraint_violations=result["constraint_violations"],
        locked_test_regression_violations=result["regression_violations"],
    )
    report.summary = json.dumps(summary, ensure_ascii=False)
    run.phase, run.task.status = RunPhase.COMPLETED, TaskStatus.COMPLETED
    if cohort:
        # Search accounting is per run. This separate object is shared, never additive.
        report.resource_consumption = {**report.resource_consumption, "cohort": cohort}
        return
    run.tokens_consumed = budget.state.tokens_used
    run.elapsed_seconds = budget.elapsed_seconds
    report.resource_consumption = {
        **report.resource_consumption,
        "budget": budget.snapshot(),
        "total_tokens": run.tokens_consumed,
        "target_calls": budget.state.calls["target"],
        "target_model_tokens": run.tokens_consumed
        - report.resource_consumption["optimizer_and_judge_tokens"],
        "retries_included": budget.state.retries,
        "elapsed_seconds": run.elapsed_seconds,
    }
