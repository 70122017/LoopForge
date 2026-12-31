"""G02: offline by default. Live opt-in is restricted to the original prompt on 24 dev cases."""

import argparse
import json
import re
import sys
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from packages.evaluation.graders import Grader
from packages.optimizers import TrainingReview

from . import finqa_pilot as pilot
from .materials import canonical, digest, load

MANIFEST = pilot.EXAMPLES / "finqa_g02.json"
MANIFEST_SHA = "2e4a6f70bc09c983e7a565daa42112c7d4a4d91c66c7154e03cdb907e8b8200d"
REVIEW = pilot.EXAMPLES / "finqa_g02_feedback_v1.json"
REVIEW_SHA = "2eed7ca82f6f07cca376e9a2da85fce12ef7776b64de015fffb7104310edd507"
DEV_AUDIT = pilot.ROOT / "docs/checkpoints/2026-12-19/finqa-g02-dev.json"
DEV_AUDIT_SHA = "5b43ce5ca3b8a9149ef8877ed037bdf0551c52b5a9e6ecf6f176d72ab13bcf04"
SEED = 20261219
QUOTAS = {
    "train": {"both": 4, "multi": 10, "mixed": 10},
    "validation": {"both": 2, "multi": 5, "mixed": 5},
    "locked_test": {"both": 10, "multi": 25, "mixed": 25},
}
OPERATORS = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}
SEARCH = {"max_target_calls": 180, "max_optimizer_calls": 10}
ACCEPTANCE = {"max_target_calls": 240, "max_tokens": 2_000_000, "max_seconds": 7200}
GRADER = {"kind": "numeric", "numeric_key": "answer", "abs_tol": 1e-5, "rel_tol": 0.001}
RUN_LIMITS = {
    "max_rounds": 10,
    "max_candidates_per_round": 1,
    "max_tokens": 2_000_000,
    "max_seconds": 7200,
}
ARMS = {
    "B": {"engine": "legacy"},
    "C": {"engine": "gepa", "selection": "current_best"},
    "D": {"engine": "gepa", "selection": "pareto"},
}
MODEL = {
    "provider": "openai",
    "model_name": pilot.MODEL,
    "api_base": pilot.ENDPOINT.removesuffix("/chat/completions"),
    "thinking_disabled": True,
}
GOAL = (
    "Improve numerical accuracy on financial reports. Preserve the JSON output contract, "
    "units and decimal percentages. Do not embed examples or answers in the instructions."
)


def formula(program):
    """Translate only binary arithmetic and backward references, never eval code."""
    steps = []

    def operand(token):
        token = token.strip()
        if re.fullmatch(r"#\d+", token) and int(token[1:]) < len(steps):
            return steps[int(token[1:])]
        if token == "const_m1":
            return "(-1)"
        token = token.removeprefix("const_")
        if not re.fullmatch(r"-?\d+(?:\.\d+)?", token):
            raise ValueError("Unsupported operand")
        return token

    for raw in re.split(r"(?<=\)),\s*", program.strip()):
        step = re.fullmatch(r"(\w+)\(([^,()]+),\s*([^,()]+)\)", raw)
        if not step or step[1] not in OPERATORS or len(steps) >= 12:
            raise ValueError("Unsupported program")
        expr = f"({operand(step[2])}{OPERATORS[step[1]]}{operand(step[3])})"
        if len(expr) > 180:
            raise ValueError("Expression too long")
        steps.append(expr)
    return steps[-1]


def classify(record):
    qa = record["qa"]
    sources = {k.split("_")[0] for k in qa["gold_inds"]}
    multi = qa["program"].count("(") >= 3
    mixed = sources == {"text", "table"}
    if not multi and not mixed:
        return None
    return "both" if multi and mixed else "multi" if multi else "mixed"


def reference(record):
    qa = record["qa"]
    pick = {
        "id": record["id"],
        "formula": formula(qa["program"]),
        "steps": qa["program"].count("("),
        "source": "+".join(sorted({k.split("_")[0] for k in qa["gold_inds"]})),
    }
    return pilot.verify(pick, record)


def company_partitions(eligible):
    # Balance rare multi-step + mixed-source companies before allocating the rest.
    order = [
        "locked_test",
        "train",
        "locked_test",
        "validation",
        "locked_test",
        "train",
        "locked_test",
        "locked_test",
    ]
    firms = {}
    for kind in ("both", "multi", "mixed"):
        pool = {firm for firm, group, _ in eligible if group == kind} - firms.keys()
        for firm in sorted(pool, key=lambda name: digest([SEED, name])):
            firms[firm] = order[len(firms) % len(order)]
    return firms


def select(records, excluded):
    buckets = {part: {kind: [] for kind in targets} for part, targets in QUOTAS.items()}
    eligible = []
    for record in records:
        firm = record["id"].split("/")[0]
        if firm in excluded or not (kind := classify(record)):
            continue
        try:
            reference(record)
        except (ValueError, SyntaxError, ArithmeticError):
            continue
        if len(canonical(pilot.body(record)).encode()) > 7000:
            continue
        eligible.append((firm, kind, record))
    partitions = company_partitions(eligible)
    for firm, kind, record in eligible:
        buckets[partitions[firm]][kind].append(record)

    selected = {k: [] for k in QUOTAS}
    questions, reports, companies = set(), set(), Counter()
    for part, targets in QUOTAS.items():
        for kind, count in targets.items():
            pool = sorted(buckets[part][kind], key=lambda r: digest([SEED, r["id"]]))
            for record in pool:
                firm = record["id"].split("/")[0]
                report = record["id"].split("/page_")[0]
                question = " ".join(record["qa"]["question"].casefold().split())
                if (
                    not question
                    or question in questions
                    or report in reports
                    or companies[firm] >= 3
                ):
                    continue
                reports.add(report)
                questions.add(question)
                companies[firm] += 1
                selected[part].append(record)
                count -= 1
                if not count:
                    break
            if count:
                raise ValueError(f"Insufficient eligible rows for {part}/{kind}: short by {count}")
        selected[part].sort(key=lambda r: digest([SEED, "order", r["id"]]))
    return selected


def prepare():
    raw = pilot.TRAIN.read_bytes()
    if digest(raw) != pilot.TRAIN_SHA or digest(pilot.PICKS.read_bytes()) != pilot.PICKS_SHA:
        raise ValueError("FinQA train or previous pilot changed")
    excluded = {p["id"].split("/")[0] for p in load(pilot.PICKS)}
    selected = select(json.loads(raw), excluded)
    manifest = {
        "version": 1,
        "seed": SEED,
        "train_sha256": pilot.TRAIN_SHA,
        "excluded_pilot_sha256": pilot.PICKS_SHA,
        "quotas": QUOTAS,
        "grader": GRADER,
        "search": SEARCH,
        "acceptance": ACCEPTANCE,
        "run_limits": RUN_LIMITS,
        "arms": ARMS,
        "model": MODEL,
        "goal": GOAL,
        "optimizer_seed": 13,
        "partitions": {
            part: [digest([r["id"], pilot.body(r), reference(r)]) for r in rows]
            for part, rows in selected.items()
        },
    }
    return manifest, selected


def verified_selection():
    manifest, selected = prepare()
    if digest(MANIFEST.read_bytes()) != MANIFEST_SHA or manifest != load(MANIFEST):
        raise ValueError("G02 manifest changed; refusing to change the cohort")
    return selected


def development_jobs():
    """A only. Return no validation or acceptance inputs to the HTTP client."""
    return [
        ({"id": r["id"], "expected": reference(r)}, pilot.body(r))
        for r in verified_selection()["train"]
    ]


def probe_decision(rows):
    if len(rows) != 24 or any(row.get("passed") is None or row.get("error") for row in rows):
        return "pause_incomplete"
    misses = [row for row in rows if not row["passed"]]
    if len(misses) <= 2:
        return "pause_ceiling"
    if sum(row.get("expression_passed") is True for row in misses) * 2 > len(misses):
        return "pause_arithmetic"
    if any(row.get("expression_passed") is None for row in misses):
        return "review_missing_expression"
    return "review_before_search"


def search_settings(arm):
    return {
        **RUN_LIMITS,
        "split_seed": SEED,
        "optimizer_seed": 13,
        "optimizer": {
            **ARMS[arm],
            **SEARCH,
            "defer_locked": True,
            "acceptance_budget": dict(ACCEPTANCE),
        },
    }


def training_review(train):
    """Bind the independent review to the original train order; never use model scores."""
    review = load(REVIEW)
    if digest(REVIEW.read_bytes()) != REVIEW_SHA or review["manifest_sha256"] != MANIFEST_SHA:
        raise ValueError("G02 training review changed or belongs to a different cohort")
    excluded = review["excluded_from_search"]
    ids = [row["id"] for row in train]
    if not set(excluded) < set(ids) or len(set(ids)) != len(ids):
        raise ValueError("G02 review must refer only to unique development cases")
    positions = [i for i, ident in enumerate(ids, 1) if ident in excluded]
    rows = [(pilot.body(r)["messages"][1]["content"], str(reference(r))) for r in train]
    version = review["version"]
    return TrainingReview(
        version=version,
        excluded_positions=positions,
        fingerprint=TrainingReview.signature(version, positions, rows),
    )


def _payload(arm, selected, review):
    settings = search_settings(arm)
    settings["optimizer"]["training_review"] = review.model_dump()
    return {
        **settings,
        "project_name": "FinQA G02",
        "task_name": f"G02 {arm} · {review.version}",
        "prompt_content": pilot.RULE,
        "optimization_goal": GOAL,
        "grader": dict(GRADER),
        "llm": dict(MODEL),
        "test_llm": {**MODEL, "json_output": True, "output_limit": pilot.OUTPUT},
        "test_cases": [
            {
                "question": pilot.body(r)["messages"][1]["content"],
                "expected_answer": str(reference(r)),
                "family_id": r["id"].split("/")[0],
                "partition": part,
            }
            for part, rows in selected.items()
            for r in rows
        ],
    }


def search_payload(arm):
    """Prepare a reviewed request in memory only. Never submit or export it."""
    selected = verified_selection()
    return _payload(arm, selected, training_review(selected["train"]))


def preflight_search():
    """Run the web request validators and reconcile the A ledger without starting a job."""
    # The local database fallback announces itself at import. Keep stdout JSON-only.
    with redirect_stdout(sys.stderr):
        from apps.api.app.api.routes.optimization import RunRequest, _validate_plan
    from packages.optimizers.official_gepa import BATCH_PROTOCOL

    selected = verified_selection()
    train = selected["train"]
    review = training_review(train)
    audit = load(DEV_AUDIT)
    if digest(DEV_AUDIT.read_bytes()) != DEV_AUDIT_SHA or audit["manifest_sha256"] != MANIFEST_SHA:
        raise ValueError("G02 development audit changed")
    misses = []
    for i, (record, result) in enumerate(zip(train, audit["results"], strict=True), 1):
        if (i, record["id"], digest(pilot.body(record)), reference(record)) != (
            result["index"],
            result["id"],
            result["request_sha256"],
            result["expected"],
        ):
            raise ValueError("G02 development audit does not match the frozen inputs")
        if not result["passed"] and i not in review.excluded_positions:
            misses.append(i)
    shared = set()
    for arm in ARMS:
        body = RunRequest.model_validate(_payload(arm, selected, review))
        if body.optimizer.reflection != "standard":
            raise ValueError("G02 uses standard reflection only")
        if error := _validate_plan(body):
            raise ValueError(error)
        shared.add(
            digest(
                body.model_dump(
                    mode="json",
                    exclude={
                        "task_name": True,
                        # The original G02 fingerprint predates the G03 option.
                        "optimizer": {"engine", "selection", "reflection"},
                        "llm": {"api_key"},
                        "test_llm": {"api_key"},
                    },
                )
            )
        )
    if len(shared) != 1:
        raise ValueError("G02 search arms disagree outside engine and selection")
    return {
        "external_requests": 0,
        "arms": ARMS,
        "gepa_batch_protocol": BATCH_PROTOCOL,
        "shared_settings_sha256": shared.pop(),
        "training_review": review.model_dump(),
        "original_dev": len(train),
        "eligible_dev": len(train) - len(review.excluded_positions),
        "original_misses_in_eligible_dev": misses,
        "validation": len(selected["validation"]),
        "locked_not_sent": len(selected["locked_test"]),
        "maximum_search_requests": len(ARMS) * sum(SEARCH.values()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--freeze", type=Path, help="write a new hash-only manifest, never overwrite")
    mode.add_argument("--live-dev", action="store_true")
    mode.add_argument("--preflight-search", action="store_true", help="offline B/C/D checks only")
    parser.add_argument("--confirm-cost", action="store_true")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.preflight_search:
        print(canonical(preflight_search()))
        return 0
    estimate = pilot.estimate(24, 7200, pilot.OUTPUT)
    if args.live_dev:
        if not args.confirm_cost or args.max_requests != 24 or not args.out or args.out.exists():
            parser.error(
                "Development only: --confirm-cost --max-requests 24 and a new --out required"
            )
        jobs = development_jobs()
        if len(jobs) != 24 or estimate > 0.40:
            raise ValueError("Development plan exceeds its scope")
        with httpx.Client(
            headers={"Authorization": "Bearer " + pilot.credentials()},
            follow_redirects=False,
            timeout=httpx.Timeout(60, connect=12),
        ) as client:
            summary = pilot._run_jobs(
                client,
                jobs,
                args.out,
                selection_sha=MANIFEST_SHA,
                grader=Grader(**GRADER),
                decision=probe_decision,
            )
        print(canonical(summary))
        return 1 if summary["decision"] == "pause_incomplete" else 0
    if args.freeze:
        manifest, selected = prepare()
        with args.freeze.open("x", encoding="utf-8") as out:
            json.dump(manifest, out, ensure_ascii=False, indent=2)
            out.write("\n")
    else:
        selected = verified_selection()
    print(
        canonical(
            {
                "external_requests": 0,
                "dev_peak_cny_if_7200_input_each": estimate,
                "cases": {p: len(rows) for p, rows in selected.items()},
                "companies": {
                    p: len({r["id"].split("/")[0] for r in rows}) for p, rows in selected.items()
                },
                "development_request_bytes": sum(
                    len(canonical(pilot.body(r)).encode()) for r in selected["train"]
                ),
                "maximum_calls": {
                    "development": 24,
                    "search": 3 * sum(SEARCH.values()),
                    "acceptance": ACCEPTANCE["max_target_calls"],
                },
            }
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
