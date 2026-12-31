"""Local Codex research entry. Preview only unless the exact plan is confirmed."""

import argparse
import asyncio
import secrets
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import iteration_inputs, models
from apps.api.app.iteration_offline import initial_body, request_body
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import Bundle, encode, parse
from packages.evaluation.splits import validate_partition_inputs
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers.skillopt_business import PROFILE
from scripts import codex_probe as cli
from scripts import iteration_offline as cohort
from scripts.codex_transport import Sessions
from scripts.iteration_budget import forecast, seed_requests


def load(root):
    bundle = Bundle(root)
    path = root / "iteration.json"
    if path.is_symlink():
        raise ValueError("expected local iteration.json")
    spec = parse(path.read_text())
    required = {
        "families",
        "session_limit",
        "target_limit",
        "edit_limit",
        "acceptance_limit",
        "acceptance_repeats",
        "seed",
        "rounds",
        "critical",
        "goal",
    }
    if (
        not isinstance(spec, dict)
        or not required <= spec.keys()
        or spec.keys()
        - required
        - {"max_tokens", "token_param", "skillopt_seed", "skillopt_profile", "arms", "risk_rules"}
        or spec.get("skillopt_profile", PROFILE) != PROFILE
        or bundle.config.model != "codex-subscription"
        or bundle.config.repeats != 1
        or type(spec["session_limit"]) is not int
        or type(spec["seed"]) is not int
        or type(spec.get("skillopt_seed", 0)) is not int
        or not isinstance(spec["critical"], list)
        or not all(isinstance(c, str) for c in spec["critical"])
        or not isinstance(spec["families"], dict)
        or set(spec["families"].values()) != {"train", "validation", "locked_test"}
    ):
        raise ValueError("invalid subscription plan")
    cli.validate_text(spec["goal"])
    cohort.validate_plan(bundle, spec)
    if spec["session_limit"] <= spec["acceptance_limit"]:
        raise ResourceBudgetExhausted("no training capacity after acceptance reservation")
    return bundle, spec


def preview(bundle, spec, runs, *, fixture):
    plan = cohort.preview(bundle, spec, runs)
    for key in ("seal", "external_calls", "micro_cny", "simulation_sha"):
        del plan[key]
    plan.update(
        schema="iteration.codex.v1",
        mode="codex_fixture" if fixture else "codex_subscription",
        session_limit=spec["session_limit"],
        settings_sha=fingerprint(spec),
        cli=cli.CLI,
        cli_model="CLI default",
        serialization="task prefix + LF-joined content",
        logical_only=[
            "temperature",
            "max_tokens",
            "max_completion_tokens",
            "role",
            "response_format",
        ],
        reuse="first matching seed answers across lanes; no resample or independent trial sharing",
        transport_sha=fingerprint(
            [
                (cli.ROOT / file).read_text()
                for file in (
                    "scripts/codex_iteration.py",
                    "scripts/iteration_budget.py",
                    "packages/evaluation/iteration_budget.py",
                    "scripts/codex_probe.py",
                    "scripts/codex_transport.py",
                    "apps/api/app/iteration_inputs.py",
                    "packages/loop_core/budget.py",
                    "packages/evaluation/splits.py",
                    "packages/loop_core/llm_client.py",
                    "packages/loop_core/sensitive_config.py",
                )
            ]
        ),
    )
    arms = cohort.study_arms(spec)
    plan["distinct_seed_requests"] = seed_requests(bundle, spec, arms)
    plan["budget_preview"] = forecast(plan, arms)
    if "arms" in spec:
        plan["reuse"] = (
            "identical original answers and paired SkillOpt prefix until the first changed reflection"
        )
    return {**plan, "seal": fingerprint(plan)}


def registry_path(bundle, fixture):
    if not fixture:
        return (
            cli.ROOT
            / "benchmark_runs"
            / "codex-partitions"
            / (fingerprint(bundle.config.business) + ".sqlite")
        )


@contextmanager
def partitions(bundle, bindings, plan, *, fixture, sessions):
    """Use the workbench reservation protocol, separate from the site's database."""
    path = registry_path(bundle, fixture)
    confirmed = sessions is not None
    if path and confirmed:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    persistent = path and (confirmed or path.exists())
    business = {"project_id": 1, "seal": plan["seal"]}
    engine = create_engine(f"sqlite:///{path}" if persistent else "sqlite://")
    try:
        models.Base.metadata.create_all(engine)
        with Session(engine) as db:
            if confirmed:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if not db.get(models.Project, 1):
                db.add(models.Project(id=1, name="Codex", adapter_type="offline"))
                db.flush()
            cases = []
            rendered = []
            for binding in bindings:
                uid = binding.case.case
                questions = [
                    request_body(bundle, target, "", uid)["messages"][-1]["content"]
                    for target in plan["routes"]
                ]
                rendered.extend((q, binding.partition) for q in questions)
                cases.append(
                    SimpleNamespace(
                        question=questions[0],
                        partition=binding.partition,
                        family_id=binding.family_id,
                    )
                )
            validate_partition_inputs(rendered)
            items = {b.case.case: bundle.items[b.case.case] for b in bindings}
            if confirmed:
                # Only reached after validating this study's training-only ledger.
                # A process kill can leave its own preallocation committed.
                holds = sessions.path.parent / "reservations.log"
                if holds.is_symlink():
                    raise ValueError("invalid reservation log")
                if holds.exists():
                    for line in holds.read_text().splitlines():
                        saved = parse(line)
                        old = saved["business"]
                        if saved["sha"] != fingerprint([sessions.scope, old]):
                            raise ValueError("changed reservation")
                        iteration_inputs.release_unused(db, old, set())
            keys = iteration_inputs.check(db, business, items, cases)
            if confirmed:
                iteration_inputs.reserve(db, business, *keys)
                with holds.open("a") as stream:
                    print(
                        encode(
                            {"business": business, "sha": fingerprint([sessions.scope, business])}
                        ),
                        file=stream,
                    )
                db.commit()
            try:
                yield
            finally:
                if confirmed:
                    iteration_inputs.release_unused(db, business, sessions.dispatched)
                    db.commit()
    finally:
        engine.dispose()


@contextmanager
def study_lock(output, plan, resume):
    # A concurrent resume must never race the dispatch ledger in another process.
    import fcntl

    proof = {"preview": plan, "confirmed": plan["seal"]}
    path = output / "confirmation.json"
    if resume:
        if output.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError("cannot resume missing confirmation")
    else:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        cohort.write(path, {**proof, "run_id": secrets.token_hex(16)})
    with path.open() as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = parse(f.read())
        run_id = saved.pop("run_id", None)
        if (
            not run_id
            or fingerprint(saved) != fingerprint(proof)
            or any(
                (output / name).exists() for name in ("training.json", "opened.json", "report.json")
            )
        ):
            raise ValueError("cannot resume completed, opened or changed study")
        yield fingerprint([plan["seal"], run_id])


async def run(root, output=None, confirm=None, *, invoke=None, resume=False):
    """An injected double has a distinct plan digest and can never confirm live dispatch."""
    bundle, config = load(root)
    inspect = partial(preview, fixture=invoke is not None)
    engine = create_engine("sqlite://")
    try:
        models.Base.metadata.create_all(engine)
        with Session(engine) as db, ExitStack() as stack:
            project, runs = cohort.bind(db, bundle, config)
            plan = inspect(bundle, config, runs)
            if confirm is not None and (not output or confirm != plan["seal"]):
                raise ValueError("confirmation does not match subscription preview")
            sessions = None
            if confirm is not None:
                study = stack.enter_context(study_lock(output, plan, resume))
                sessions = Sessions(
                    output,
                    limit=config["session_limit"],
                    reserve=config["acceptance_limit"],
                    invoke=invoke,
                    per_lane=plan["per_lane"],
                    resume=resume,
                    study=study,
                    arms=plan.get("arms"),
                    seed_sha=fingerprint(initial_body(bundle)),
                )
            stack.enter_context(
                partitions(
                    bundle,
                    cohort.bindings_for(runs),
                    plan,
                    fixture=invoke is not None,
                    sessions=sessions,
                )
            )
            if confirm is None:
                return plan
            try:
                report = await cohort.execute(
                    output,
                    db,
                    project,
                    runs,
                    bundle,
                    config,
                    confirm,
                    sessions=sessions,
                    make_preview=inspect,
                )
            except (Exception, KeyboardInterrupt, asyncio.CancelledError) as error:
                # Exclude raw exception text, provider messages and any partial answer.
                status = {
                    "confirmed": confirm,
                    "sessions": sessions.summary(),
                    "budget_exhausted": isinstance(error, ResourceBudgetExhausted),
                    "acceptance_opened": sessions.opened,
                    "published": False,
                }
                (output / "interrupted.json").write_text(encode(status))
                raise
            cohort.write(output / "shared.json", sessions.reuses)
            index = cohort.summary(output, report)
            cohort.write(output / "report.json", report)
            cohort.write(output / "summary.json", index)
            return report
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--confirm")
    parser.add_argument(
        "--resume", action="store_true", help="Explicitly retry interrupted training"
    )
    args = parser.parse_args()
    result = asyncio.run(run(args.root, args.output, args.confirm, resume=args.resume))
    print(encode(result["sessions"] if args.confirm else result))
