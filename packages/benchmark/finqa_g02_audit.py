"""Verify the local G02 search receipts and emit a de-identified validation summary."""

import json
from collections import defaultdict

from apps.api.app.core.database import SessionLocal
from apps.api.app.models import Execution, Report, Run, RunPhase, TestCase
from packages.benchmark import finqa_g02 as exp
from packages.benchmark.finqa_g02_search import LIMIT_CALLS, LIMIT_MICRO_CNY, OUT, SETTINGS
from packages.benchmark.materials import digest, load
from packages.evaluation.graders import Grader
from packages.optimizers.acceptance import _reviewed_schedule


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read_receipts(directory, *, arms=exp.ARMS, max_calls=LIMIT_CALLS, money=LIMIT_MICRO_CNY):
    ledger = directory / "usage.jsonl"
    receipts = [json.loads(line) for line in ledger.read_text().splitlines()]
    attempts = sorted(directory.glob("attempt-*.json"))
    require(0 < len(receipts) == len(attempts) <= max_calls, "incomplete ledger")
    total = 0
    for n, (path, row) in enumerate(zip(attempts, receipts, strict=True), 1):
        attempt = load(path)
        require(row["n"] == n and attempt.items() <= row.items(), "unmatched receipt")
        require(row["arm"] in arms and row["role"] in ("target", "optimizer"), "scope")
        require(
            row["model"] == exp.pilot.MODEL and 0 <= row["cached"] <= row["input"],
            "unexpected model or cache count",
        )
        cost = 2 * row["input"] + 8 * row["output"]
        require(cost == row["cost_micro_cny"] <= row["reserved_micro_cny"], "cost mismatch")
        require(total + row["reserved_micro_cny"] <= money, "budget exceeded")
        total += cost
        require(total == row["cumulative_micro_cny"], "cumulative cost mismatch")
    return receipts


def usage(rows):
    totals = {key: sum(row[key] for row in rows) for key in ("input", "output", "cached")}
    peak = 2 * totals["input"] + 8 * totals["output"]
    return {
        "requests": len(rows),
        **totals,
        "peak_uncached_cny": peak / 1e6,
        "peak_with_cache_cny": round((peak - 1.96 * totals["cached"]) / 1e6, 8),
    }


def audit_arm(db, arm, rows, ident):
    run = db.get(Run, ident)
    require(run.phase == RunPhase.COMPLETED, "incomplete run")
    cfg = run.run_config
    report = db.query(Report).filter_by(run_id=ident).one()
    summary = json.loads(report.summary)
    accepted = summary.get("locked_partition_role") == "group_acceptance"
    require(accepted or summary["recommendation"] == "pending_acceptance", "not a sealed search")
    require(cfg["optimizer"].items() >= exp.ARMS[arm].items(), "unexpected arm")
    split = cfg["dataset_split"]
    val = split["validation_ids"]
    train = split["train_ids"]
    review = cfg["optimizer"]["training_review"]
    eligible = {i for n, i in enumerate(train, 1) if n not in review["excluded_positions"]}
    require((len(eligible), len(val), len(split["locked_test_ids"])) == (18, 12, 60), "partitions")
    target = [r for r in rows if r["role"] == "target"]
    optimizer_count = len(rows) - len(target)
    require(len(target) <= 180 and optimizer_count <= 10, "arm budget")
    totals = usage(rows)
    require(
        len(target) == report.resource_consumption["target_calls"]
        and optimizer_count == report.resource_consumption["optimizer_calls"],
        "role counts differ",
    )
    require(
        totals["input"] + totals["output"] == report.resource_consumption["total_tokens"],
        "token mismatch",
    )
    versions = {c.artifact_version_id: c.artifact_version.content for c in run.candidates}
    start = run.start_artifact_version_id
    versions[start] = run.start_artifact_version.content
    grader = Grader(**cfg["grader"])
    outcomes = defaultdict(dict)
    expressions = defaultdict(dict)
    baseline_hashes = []
    query = db.query(Execution).filter_by(run_id=ident)
    if accepted:
        # Keep the original search evidence reproducible after the one-shot gate.
        query = query.filter(~Execution.test_case_id.in_(split["locked_test_ids"]))
    records = query.order_by(Execution.id).all()
    for ex, receipt in zip(records, target, strict=True):
        case_id = ex.test_case_id
        require(case_id in eligible or case_id in val, "excluded or locked case executed")
        case = db.get(TestCase, case_id)
        version = ex.artifact_version_id
        request = {
            "model": exp.pilot.MODEL,
            "thinking": {"type": "disabled"},
            "temperature": 0.0,
            "max_tokens": exp.pilot.OUTPUT,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": versions[version]},
                {"role": "user", "content": case.question},
            ],
        }
        require(
            digest(request) == receipt["request_sha256"] and not ex.is_error,
            "target request differs from the recorded version or failed",
        )
        if case_id in val:
            if version == start:
                baseline_hashes.append(receipt["request_sha256"])
            pos = val.index(case_id) + 1
            require(pos not in outcomes[version], "duplicate validation case")
            outcomes[version][pos] = bool(grader.grade(ex.answer, case.expected_answer)[0])
            expressions[version][pos] = exp.pilot.score(
                {"finish_reason": "stop", "message": {"content": ex.answer}},
                float(case.expected_answer),
            )["expression_passed"]
    require(len(baseline_hashes) == 12, "missing validation baseline")
    require(all(len(x) == 12 for x in outcomes.values()), "partial validation")
    baseline = outcomes[start]
    winner = summary["validation_winner_id"]
    selected = start
    candidates = []
    for c in sorted(run.candidates, key=lambda c: c.round_number):
        result = outcomes.get(c.artifact_version_id)
        if c.id == winner:
            selected = c.artifact_version_id
        candidates.append(
            {
                "id": c.id,
                "round": c.round_number,
                "parent": c.parent_candidate_id,
                "validation_passed": sum(result.values()) if result else None,
                "regression_passed": c.regression_passed if result else None,
                "selected": c.id == winner,
            }
        )
    final = outcomes[selected]
    require((winner is None) == (selected == start), "unknown winner")
    require(
        abs(sum(final.values()) / 12 - summary["validation_winner_score"]) < 1e-8,
        "winner score mismatch",
    )
    trace = report.candidate_comparison["search"]
    result = {
        "run_id": ident,
        "rounds": run.current_round,
        "stop_reason": run.stop_reason,
        "usage": {**totals, "target": len(target), "optimizer": optimizer_count},
        "original_passed": sum(baseline.values()),
        "selected_passed": sum(final.values()),
        "original_misses": [i for i in baseline if not baseline[i]],
        "fixed": [i for i in baseline if not baseline[i] and final[i]],
        "regressed": [i for i in baseline if baseline[i] and not final[i]],
        "selected_misses": [i for i in final if not final[i]],
        "expression_diagnostic": {
            name: {
                "passed": [i for i, ok in expressions[vid].items() if ok],
                "not_computable": [i for i, ok in expressions[vid].items() if ok is None],
            }
            for name, vid in (("original", start), ("selected", selected))
        },
        "winner": winner,
        "candidates": candidates,
        "frozen_prompt": versions[selected],
        "validation_request_set_sha256": digest(baseline_hashes),
    }
    if arm != "B":
        result["training_schedule"] = _reviewed_schedule(run, report, cfg["cohort_batch_protocol"])
        result["non_greedy_parent_rounds"] = trace["non_greedy_parent_rounds"]
        result["parents"] = [x["parent_index"] for x in trace["attempts"]]
        result["greedy_alternatives"] = [x["current_best_index"] for x in trace["attempts"]]
        result["decisions"] = [x["decision"] for x in trace["attempts"]]
    return result, cfg["frozen_search"]["comparison"]


def audit(directory=OUT):
    preview = load(directory / "preflight.json")
    require(preview["shared_settings_sha256"] == SETTINGS, "unexpected preflight")
    receipts = read_receipts(directory)
    arms = {}
    comparisons = set()
    with SessionLocal() as db:
        for arm in "BCD":
            ident = load(directory / f"{arm}.json")["run_id"]
            rows = [r for r in receipts if r["arm"] == arm]
            arms[arm], identity = audit_arm(db, arm, rows, ident)
            comparisons.add(identity)
    require(len(comparisons) == 1, "differing search cohorts")
    require(
        len({a["validation_request_set_sha256"] for a in arms.values()}) == 1,
        "differing validation requests",
    )
    c, d = (arms[k]["training_schedule"] for k in "CD")
    require(all(x == y for x, y in zip(c, d)), "unpaired sampling")
    return {
        "experiment": "G02-search-01",
        "date": "2026-12-21",
        "scope": "validation only; not an independent acceptance result",
        "models": sorted({r["model"] for r in receipts}),
        "usage": usage(receipts),
        "usage_sha256": digest((directory / "usage.jsonl").read_bytes()),
        "shared_comparison_sha256": comparisons.pop(),
        "locked_executions": 0,
        "paired_gepa_rounds": min(len(c), len(d)),
        "arms": arms,
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
