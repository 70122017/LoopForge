"""Deterministic FinQA cohort commitments. Only acceptance receives the held-out cases."""

import json
from collections import Counter
from dataclasses import asdict

from apps.api.app.api.routes.optimization import RunRequest, _validate_plan
from packages.benchmark import finqa_g02 as g02
from packages.benchmark.materials import canonical, digest, load
from packages.evaluation.graders import Grader
from packages.optimizers import GEPA_VERSION
from packages.optimizers.official_gepa import BATCH_PROTOCOL
from packages.optimizers.search_value import EDITOR, PAIRS, Case, fingerprint

pilot = g02.pilot
MANIFEST = pilot.EXAMPLES / "finqa_g04.json"
MANIFEST_SHA = "4a05340ed2cbb9d2978463a4d86a4a9806bd677a8c09354dff7fe51aa8eeaf60"
ROOT = pilot.ROOT / "benchmark_runs/finqa-g04-01"
PROTOCOL = "G04-v1"
LIMITS = {
    "search": {"GK": {"target": 180, "optimizer": 10}, "S": {"target": 30, "optimizer": 1}},
    "acceptance": {"target": 104},
}
STAGES = {
    "search": {"calls": 221, "micro_cny": 2_000_000},
    "acceptance": {"calls": 104, "micro_cny": 2_000_000},
}
TARGET = {
    "model": pilot.MODEL,
    "thinking": {"type": "disabled"},
    "temperature": 0.0,
    "max_tokens": pilot.OUTPUT,
    "response_format": {"type": "json_object"},
}
EDIT = {
    "model": pilot.MODEL,
    "thinking": {"type": "disabled"},
    "temperature": 0.7,
    "max_tokens": 4096,
    "seed": 13,
}
GRADER = Grader(**g02.GRADER)


def settings():
    return {
        "protocol": PROTOCOL,
        "endpoint": pilot.ENDPOINT,
        "target": TARGET,
        "edit": EDIT,
        "grader": GRADER.model_dump(mode="json"),
        "direct_editor_sha256": fingerprint(EDITOR),
        "direct_max_bytes": 64000,
        "original_sha256": fingerprint(pilot.RULE),
        "goal": g02.GOAL,
        "gepa": GEPA_VERSION,
        "batch_protocol": BATCH_PROTOCOL,
        "selection": "pareto",
        "reflection": "standard",
        "optimizer_seed": 13,
        "batch_size": 3,
        "run_limits": g02.RUN_LIMITS,
        "limits": LIMITS,
        "stages": STAGES,
        "pairs": [list(pair) for pair in PAIRS],
        "prices": {**pilot.PRICES, "checked": "2026-12-21"},
        "retries": 0,
        "disputed_validation_position": 1,
    }


def _company(row):
    return row["id"].split("/")[0]


def _question(row):
    return " ".join(row["qa"]["question"].casefold().split())


def _report(row):
    return row["id"].split("/page_")[0]


def select_new(records, prior):
    companies = {_company(r) for r in prior}
    questions = {_question(r) for r in prior}
    pool, excluded = [], Counter()
    for row in records:
        if _company(row) in companies:
            excluded["prior_company"] += 1
        elif not _question(row) or _question(row) in questions:
            excluded["prior_or_empty_question"] += 1
        elif not g02.classify(row):
            excluded["difficulty"] += 1
        elif len(canonical(pilot.body(row)).encode()) > 7000:
            excluded["size"] += 1
        else:
            try:
                g02.reference(row)
            except (ValueError, SyntaxError, ArithmeticError):
                excluded["reference"] += 1
                continue
            pool.append(row)
    selected, reports = [], set()
    order = sorted(pool, key=lambda r: digest([PROTOCOL, r["id"]]))
    for kind in ("both", "multi", "mixed"):
        for row in order:
            if g02.classify(row) != kind:
                continue
            firm, report, question = _company(row), _report(row), _question(row)
            if firm in companies or report in reports or question in questions:
                excluded["duplicate_in_pool"] += 1
                continue
            companies.add(firm)
            reports.add(report)
            questions.add(question)
            selected.append(row)
    return selected, {
        "source": len(records),
        "prior_companies": len({_company(row) for row in prior}),
        "pool": len(pool),
        "pool_reports": len({_report(row) for row in pool}),
        "pool_companies": len({_company(row) for row in pool}),
        "selected": dict(Counter(map(g02.classify, selected))),
        "excluded": dict(excluded),
    }


def _case(i, part, row):
    question = pilot.body(row)["messages"][1]["content"]
    return Case(i, part, _company(row), question, str(g02.reference(row)))


def prepare(*, release=False):
    old = g02.verified_selection()
    review = g02.training_review(old["train"])
    raw = pilot.TRAIN.read_bytes()
    if digest(raw) != pilot.TRAIN_SHA:
        raise ValueError("FinQA source changed")
    records = json.loads(raw)
    prior = {r["id"] for r in load(pilot.PICKS)}
    prior.update(r["id"] for rows in old.values() for r in rows)
    used = [r for r in records if r["id"] in prior]
    if len(used) != len(prior) or len(prior) != 126:
        raise ValueError("历史题目来源不完整")
    new, audit = select_new(records, used)
    dev = [r for i, r in enumerate(old["train"], 1) if i not in review.excluded_positions]
    if (len(dev), len(old["validation"]), len(new)) != (18, 12, 26):
        raise ValueError("G04 题数变化")
    train = [_case(i, "train", row) for i, row in enumerate(dev, 1)]
    val = [_case(i, "validation", row) for i, row in enumerate(old["validation"], 19)]
    manifest = {
        "settings": settings(),
        "source_sha256": pilot.TRAIN_SHA,
        "g02_sha256": g02.MANIFEST_SHA,
        "review_sha256": g02.REVIEW_SHA,
        "audit": audit,
        "train": [digest(asdict(c)) for c in train],
        "validation": [digest(asdict(c)) for c in val],
        "locked_source_ids_sha256": digest([r["id"] for r in new]),
        "locked_test": [
            digest(asdict(_case(i, "locked_test", row))) for i, row in enumerate(new, 31)
        ],
    }
    locked = [_case(i, "locked_test", row) for i, row in enumerate(new, 31)] if release else []
    return manifest, train, val, locked


def check_cases(part, cases):
    manifest = load(MANIFEST)
    if digest(manifest) != MANIFEST_SHA or [digest(asdict(c)) for c in cases] != manifest[part]:
        raise ValueError("题单与预先固定的分区、顺序或答案不一致")


def verified(*, release=False):
    manifest, train, val, locked = prepare(release=release)
    if digest(manifest) != MANIFEST_SHA or manifest != load(MANIFEST):
        raise ValueError("G04 题单或协议与冻结记录不一致")
    return train, val, locked


def job(train, validation):
    # The shared runner requires three explicit partitions. It never receives the
    # actual holdout, even for local grading. Transport also rejects the sentinel.
    sentinel = Case(-1, "locked_test", "reserved", "G04 — deferred, never execute", "0")
    body = RunRequest(
        project_name="FinQA G04",
        task_name="GEPA Pareto",
        prompt_content=pilot.RULE,
        optimization_goal=g02.GOAL,
        grader=GRADER,
        optimizer_seed=13,
        **g02.RUN_LIMITS,
        optimizer={
            **g02.ARMS["D"],
            **g02.SEARCH,
            "defer_locked": True,
            "acceptance_budget": {**g02.ACCEPTANCE, "max_target_calls": 104},
        },
        llm=g02.MODEL,
        test_llm={**g02.MODEL, "json_output": True, "output_limit": pilot.OUTPUT},
        test_cases=[
            {
                "question": c.question,
                "expected_answer": c.reference,
                "family_id": c.family,
                "partition": c.partition,
            }
            for c in [*train, *validation, sentinel]
        ],
    )
    if error := _validate_plan(body):
        raise ValueError(error)
    return body
