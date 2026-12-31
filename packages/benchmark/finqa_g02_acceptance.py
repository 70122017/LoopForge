"""One-shot G02 acceptance. Default: verify the frozen cohort, never call a model."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
from typing import ClassVar

from apps.api.app.core.database import SessionLocal, engine
from apps.api.app.models import Execution, Report, Run
from packages.benchmark import finqa_g02 as exp
from packages.benchmark.finqa_g02_audit import audit, read_receipts, require, usage
from packages.benchmark.finqa_g02_search import Meter, StopSearch, guarded_runner
from packages.benchmark.materials import canonical, digest, load
from packages.loop_core.runtime_secrets import (
    clear_run_secrets,
    make_run_secret_ref,
    register_secret,
)
from packages.optimizers.acceptance import accept_frozen_group

ARCHIVE = exp.pilot.ROOT / "docs/checkpoints/2026-12-21/finqa-g02-search.json"
ARCHIVE_SHA = "951cae92c9dffebd66243780b05f1a075ce6db548ac568e51dd626e6251d1b0d"
OUT = exp.pilot.ROOT / "benchmark_runs/finqa-g02-acceptance-01"
ARMS = "ABCD"
SIZE = 60
MAX_CALLS = SIZE * len(ARMS)
MICRO_CNY = 2_000_000


def request_plan(locked, prompts):
    """Only hash the public request. No grading material in requests or logs."""
    schedule = []
    for arm in ARMS:
        for row in locked:
            body = exp.pilot.body(row)
            body["temperature"] = 0.0
            body["messages"][0]["content"] = prompts[arm]
            schedule.append((arm, digest(body)))
    return schedule


class AcceptanceMeter(Meter):
    limit_calls = MAX_CALLS
    limit_micro_cny = MICRO_CNY
    per_arm: ClassVar[dict[str, int]] = {"target": SIZE}

    def __init__(self, directory, schedule):
        super().__init__(directory)
        self.schedule = tuple(schedule)

    def check_scope(self, arm, role, allowed, data):
        index = self.calls.total()
        if role != "target" or index >= len(self.schedule):
            raise StopSearch("no further acceptance requests allowed")
        arm, expected = self.schedule[index]
        if digest(data) != expected:
            raise StopSearch("request differs from the exact frozen acceptance schedule")
        return arm


def prepare():
    require(
        engine.url.get_backend_name() == "sqlite"
        and Path(engine.url.database).resolve() == exp.pilot.ROOT / "loopforge.db",
        "expected the original local database",
    )
    require(digest(ARCHIVE.read_bytes()) == ARCHIVE_SHA, "search archive changed")
    saved = load(ARCHIVE)
    require(audit() == saved, "frozen search no longer matches its checkpoint")
    prompts = {"A": exp.pilot.RULE}
    ids = []
    with SessionLocal() as db:
        for arm in "BCD":
            item = saved["arms"][arm]
            ident = item["run_id"]
            ids.append(ident)
            cfg = db.get(Run, ident).run_config
            report = db.query(Report).filter_by(run_id=ident).one()
            summary = json.loads(report.summary)
            require(summary["recommendation"] == "pending_acceptance", "cohort already released")
            require(
                cfg["optimizer"]["acceptance_budget"] == exp.ACCEPTANCE
                and cfg["test_model"].get("api_key_ref") == make_run_secret_ref(ident, "target")
                and cfg["frozen_search"]["comparison"] == saved["shared_comparison_sha256"],
                "frozen settings changed",
            )
            locked_ids = cfg["dataset_split"]["locked_test_ids"]
            require(
                not db.query(Execution)
                .filter(Execution.run_id == ident, Execution.test_case_id.in_(locked_ids))
                .first(),
                "held-out cases already used",
            )
            prompts[arm] = item["frozen_prompt"]
    locked = exp.verified_selection()["locked_test"]
    schedule = request_plan(locked, prompts)
    require(len(schedule) == len(set(schedule)) == MAX_CALLS, "unexpected acceptance size")
    return {
        "search_runs": ids,
        "search_sha256": ARCHIVE_SHA,
        "locked_cases": len(locked),
        "schedule_sha256": digest(schedule),
        "maximum_requests": MAX_CALLS,
        "maximum_cny": MICRO_CNY / 1e6,
        "optimizer_requests": 0,
        "automatic_retries": 0,
    }, schedule


def reconcile(directory, schedule, cohort):
    rows = read_receipts(directory, arms=ARMS, max_calls=MAX_CALLS, money=MICRO_CNY)
    require(
        [(r["arm"], r["request_sha256"]) for r in rows] == schedule
        and all(r["role"] == "target" for r in rows),
        "unexpected acceptance receipt",
    )
    budget = cohort["acceptance_budget"]
    total = usage(rows)
    require(
        budget["calls"] == {"target": MAX_CALLS}
        and not budget["retries_included"]
        and budget["tokens_used"] == total["input"] + total["output"],
        "receipt and runtime accounting disagree",
    )
    return {
        "total": total,
        "arms": {arm: usage([r for r in rows if r["arm"] == arm]) for arm in ARMS},
    }


async def run(preview, schedule):
    key = exp.pilot.credentials()
    OUT.mkdir(mode=0o700, exist_ok=False)
    with (OUT / "preflight.json").open("x") as fp:
        fp.write(canonical(preview))
    meter = AcceptanceMeter(OUT, schedule)
    runner = guarded_runner(SessionLocal, meter, None, None)
    ids = preview["search_runs"]
    try:
        for ident in ids:
            register_secret(make_run_secret_ref(ident, "target"), key)
        cohort = await accept_frozen_group(runner, ids)
    finally:
        for ident in ids:
            clear_run_secrets(ident)
    costs = reconcile(OUT, schedule, cohort)
    with (OUT / "result.json").open("x") as fp:
        fp.write(canonical({"cohort": cohort, "usage": costs}))
    print(canonical({"accuracy": cohort["accuracy"], "usage": costs["total"]}))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-once", action="store_true")
    parser.add_argument("--confirm-240-requests-2-cny", action="store_true")
    args = parser.parse_args(argv)
    if args.release_once != args.confirm_240_requests_2_cny:
        parser.error("both release confirmations are required")
    if OUT.exists():
        parser.error("acceptance already attempted; no retry or automatic restart")
    logging.disable(logging.CRITICAL)
    try:
        preview, schedule = prepare()
        if not args.release_once:
            print(canonical({**preview, "external_requests": 0}))
            return
        asyncio.run(run(preview, schedule))
    except Exception as exc:  # noqa: BLE001 - do not print database or request contents
        message = str(exc) if isinstance(exc, StopSearch) else type(exc).__name__
        raise SystemExit(f"Acceptance stopped: {message}") from None


if __name__ == "__main__":
    main()
