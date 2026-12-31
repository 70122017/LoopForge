"""Preview and confirm the data-only offline Prompt / Skill iteration exercise."""

import argparse
import asyncio
import json
import shutil
from copy import copy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models as m
from apps.api.app.iteration_acceptance import accept, acceptance_budget
from apps.api.app.iteration_offline import Lane, ScriptedModel, answer_model
from packages.evaluation.business_risk import validated_rules
from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import database_values, freeze_cases
from packages.evaluation.iteration import numeric_tolerance
from packages.evaluation.iteration_report import assess_runs
from packages.evaluation.skill_bundle import Bundle, parse
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers import (
    GEPA_VERSION,
    SKILLOPT_VERSION,
    check_skillopt,
    load_gepa,
    skillopt_business,
)

# Pin the shared execution code in every offline/online study seal.
EXECUTION_SOURCES = (
    "packages/loop_core/budget.py",
    "packages/optimizers/__init__.py",
    "packages/optimizers/skillopt_worker.py",
    "packages/optimizers/skillopt_business.py",
    "packages/optimizers/skillopt_defaults.py",
    "packages/benchmark/native_reproduction/skillopt.json",
    "packages/optimizers/skillopt_runtime.py",
    "packages/evaluation/skill_bundle.py",
    "apps/api/app/iteration_offline.py",
    "apps/api/app/iteration_acceptance.py",
    "apps/api/app/evaluation_text.py",
    "packages/evaluation/evidence.py",
    "packages/evaluation/business_risk.py",
    "packages/evaluation/iteration.py",
    "packages/evaluation/iteration_report.py",
    "packages/evaluation/iteration_tracks.py",
    "packages/evaluation/comparison.py",
    "scripts/iteration_offline.py",
    "packages/optimizers/iteration_search.py",
    "packages/optimizers/execution.py",
)


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/iteration"
ROUTES = {"prompt": ("direct", "gepa"), "skill": ("direct", "skillopt")}
FEEDBACK_PROTOCOL = "development-progress-v3"


def study_arms(config):
    """A group has its own ledger; only engine selects an implementation."""
    if "arms" not in config:
        return [
            {"id": engine, "engine": engine, "target": target, "progress_feedback": True}
            for target, engines in ROUTES.items()
            for engine in engines
        ]
    arms = config["arms"]
    if not isinstance(arms, list) or not arms:
        raise ValueError("expected at least one study arm")
    seen = set()
    for arm in arms:
        if (
            not isinstance(arm, dict)
            or set(arm) != {"id", "target", "engine", "progress_feedback"}
            or not isinstance(arm["id"], str)
            or not arm["id"].strip()
            or arm["id"] != arm["id"].strip()
            or arm["id"] == "acceptance"
            or not isinstance(arm["target"], str)
            or arm["engine"] not in ROUTES.get(arm["target"], ())
            or type(arm["progress_feedback"]) is not bool
            or arm["id"] in seen
        ):
            raise ValueError("invalid or duplicate study arm")
        seen.add(arm["id"])
    return arms


def routes(config):
    groups = {}
    for arm in study_arms(config):
        groups.setdefault(arm["target"], {})[arm["id"]] = arm
    return groups


def bindings_for(runs):
    """Targets originate from the same packet and differ only in their DB IDs."""
    return next(iter(runs.values()))[1]


def write(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def load(root):
    bundle = Bundle(root)
    config = parse((root / "simulation.json").read_text())
    if (
        bundle.config.model != "offline-script"
        or bundle.config.repeats != 1
        or bundle.config.grader not in ("json", "strict_json", "numeric")
        or config["rounds"] != len(config["edits"])
    ):
        raise ValueError("invalid offline settings")
    validate_plan(bundle, config)
    return bundle, config


def validate_plan(bundle, config):
    if (
        any(
            type(config[k]) is not int or config[k] <= 0
            for k in (
                "rounds",
                "target_limit",
                "edit_limit",
                "acceptance_limit",
                "acceptance_repeats",
            )
        )
        or config["rounds"] < 2
    ):
        raise ValueError("invalid offline settings")
    if set(config["families"]) != {i.family for i in bundle.items.values()}:
        raise ValueError("incomplete family map")
    if "risk_rules" in config:
        train = {
            uid: item
            for uid, item in bundle.items.items()
            if config["families"][item.family] == "train"
        }
        if not isinstance(config["risk_rules"], list):
            raise ValueError("invalid_risk")
        validated_rules(bundle.config.grader, train, config["risk_rules"])
    if (config["critical"] or bundle.config.grader in ("json", "strict_json")) and any(
        not isinstance(i.expected, dict) or not set(config["critical"]) <= i.expected.keys()
        for i in bundle.items.values()
    ):
        raise ValueError("unknown critical field")
    engines = {a["engine"] for a in study_arms(config)}
    if "gepa" in engines:
        load_gepa()
    if "skillopt" not in engines:
        return
    check_skillopt()
    profile = config.get("skillopt_profile", skillopt_business.PROFILE)
    if profile not in ("legacy", skillopt_business.PROFILE):
        raise ValueError("unknown SkillOpt profile")
    if profile == skillopt_business.PROFILE:
        n = sum(config["families"][i.family] == "train" for i in bundle.items.values())
        if config["rounds"] < skillopt_business.steps_for(n):
            raise ValueError("SkillOpt 普通步上限不足")


def bind(db, bundle, config):
    project = m.Project(name="Offline iteration", adapter_type="offline")
    db.add(project)
    db.flush()
    runs = {}
    for target in routes(config):
        task = m.OptimizationTask(
            project_id=project.id, name=target, artifact_type=m.ArtifactType(target)
        )
        db.add(task)
        db.flush()
        run = m.Run(task_id=task.id, run_label=f"offline-{target}", max_rounds=config["rounds"])
        data = m.Dataset(task_id=task.id, name=bundle.config.business)
        db.add_all([data, run])
        db.flush()
        records = {}
        for uid, item in bundle.items.items():
            q, answer = database_values(item)
            records[uid] = m.TestCase(dataset_id=data.id, question=q, expected_answer=answer)
        db.add_all(records.values())
        db.flush()
        split = {uid: config["families"][i.family] for uid, i in bundle.items.items()}
        bindings = freeze_cases(bundle, records, split)
        runs[target] = (run, bindings)
    return project.id, runs


def preview(bundle, config, runs):
    selected = routes(config)
    engines = {arm["engine"] for group in selected.values() for arm in group.values()}
    counts = {
        name: sum(b.partition == name for b in bindings_for(runs))
        for name in ("train", "validation", "locked_test")
    }
    description = {
        "schema": "iteration.offline.v3",
        "feedback_protocol": FEEDBACK_PROTOCOL,
        "assessment_protocol": "paired-delivery-v3",
        "development_per_round": counts["train"],
        "external_calls": 0,
        "micro_cny": 0,
        "routes": {target: tuple(group) for target, group in selected.items()},
        "engines": {"gepa": GEPA_VERSION, "skillopt": SKILLOPT_VERSION},
        "selection": {"gepa": "current_best", "skillopt": "hard", "direct": "hard"},
        "runtime_sha": fingerprint(
            {
                name: fingerprint((EXAMPLE.parents[1] / name).read_text())
                for name in (
                    *EXECUTION_SOURCES,
                    "packages/optimizers/official_gepa.py",
                )
            }
        ),
        "manifest": bundle.manifest,
        "simulation_sha": fingerprint(config),
        "skillopt_profile": config.get("skillopt_profile", skillopt_business.PROFILE),
        "skillopt_training": None
        if "skillopt" not in engines or config.get("skillopt_profile") == "legacy"
        else skillopt_business.preview(counts["train"], config.get("skillopt_seed")),
        "grader_sha": bundle.grader_sha,
        "goal": config["goal"],
        "critical": config["critical"],
        "rounds": config["rounds"],
        "seed": config["seed"],
        "partitions": counts,
        "binding_sha": {k: fingerprint([asdict(b) for b in v]) for k, (_, v) in runs.items()},
        "per_lane": {"target": config["target_limit"], "optimizer": config["edit_limit"]},
        "acceptance": {
            "target": config["acceptance_limit"],
            "repeats": config["acceptance_repeats"],
            "snapshots": ["original", "first", "second", "final"],
        },
        "reuse": "within lane by request; acceptance within target by body and repeat",
        "tools": [],
        **answer_model(bundle, config).model_dump(),
        "editable": "body_only",
        "train_repeats": bundle.config.repeats,
    }
    if "arms" in config:
        description["arms"] = config["arms"]
        for field in ("engines", "selection"):
            description[field] = {k: v for k, v in description[field].items() if k in engines}
        if "skillopt" not in engines:
            description["skillopt_profile"] = None
    if config.get("risk_rules"):
        description["risk_rules"] = config["risk_rules"]
    if tolerance := numeric_tolerance(bundle.grader):
        description["numeric_tolerance"] = tolerance
    return {**description, "seal": fingerprint(description)}


async def simulate(root, output=None, confirm=None):
    bundle, config = load(root)
    with TemporaryDirectory() as tmp:
        database = Path(tmp) / "simulation.sqlite"
        engine = create_engine(f"sqlite:///{database}")
        try:
            m.Base.metadata.create_all(engine)
            with Session(engine) as db:
                project, runs = bind(db, bundle, config)
                plan = preview(bundle, config, runs)
                if confirm is None:
                    return plan
                if not output or confirm != plan["seal"]:
                    raise ValueError("confirmation does not match preview")
                output.mkdir(parents=True, exist_ok=False)
                write(output / "confirmation.json", {"preview": plan, "confirmed": confirm})
                try:
                    report = await execute(output, db, project, runs, bundle, config, confirm)
                except Exception as error:
                    # Never persist exceptions containing instructions, labels or upstream messages.
                    write(
                        output / "interrupted.json",
                        {
                            "confirmed": confirm,
                            "budget_exhausted": isinstance(error, ResourceBudgetExhausted),
                            "frozen": (output / "frozen.json").exists(),
                            "acceptance_opened": (output / "opened.json").exists(),
                            "published": False,
                        },
                    )
                    raise
        finally:
            engine.dispose()
        # No public result or partially committed site DB on failure.
        index = summary(output, report)
        shutil.copyfile(database, output / "simulation.sqlite")
        write(output / "report.json", report)
        write(output / "summary.json", index)
        return report


async def execute(
    output, db, project, runs, bundle, config, confirm, *, sessions=None, make_preview=preview
):
    def model(target, engine, arm=None):
        return (
            sessions.model(target, engine, arm=arm)
            if sessions is not None
            else ScriptedModel(config)
        )

    frozen = {}
    for target, arms in routes(config).items():
        run, bindings = runs[target]
        run.started_at = datetime.now()
        frozen[target] = {}
        # The training adapter has no handle to the locked items or to the site session.
        visible = tuple(b for b in bindings if b.partition != "locked_test")
        training = copy(bundle)
        training.items = {b.case.case: bundle.items[b.case.case] for b in visible}
        training.tasks = {uid: bundle.tasks[uid] for uid in training.items}
        for name, arm in arms.items():
            engine = arm["engine"]
            explicit = arm if "arms" in config else None
            transport = model(target, engine, explicit)
            lane = Lane(
                training,
                visible,
                target,
                engine,
                config,
                transport,
                progress_feedback=arm["progress_feedback"],
            )
            result = await lane.search()
            if explicit:
                result["arm"] = explicit
            if sessions is not None:
                result["meter"] = sessions.meter(target, name)
            frozen[target][name] = result
        run.current_round = config["rounds"]
        run.run_config = {"preview": confirm, "training_sha": fingerprint(frozen[target])}
        run.phase = m.RunPhase.REPORTING
    write(output / "training.json", frozen)
    if make_preview(bundle, config, runs)["seal"] != confirm:
        raise ValueError("plan changed before acceptance")
    freeze = {
        "seal": confirm,
        "training_sha": fingerprint(frozen),
        "sources": {k: r.id for k, (r, _) in runs.items()},
        "versions": {
            k: {
                e: {
                    name: fingerprint(lane["versions"][str(i)]) if i is not None else None
                    for name, i in lane["milestones"].items()
                }
                for e, lane in lanes.items()
            }
            for k, lanes in frozen.items()
        },
    }
    write(output / "frozen.json", freeze)
    locked = [b.case.case for b in bindings_for(runs) if b.partition == "locked_test"]
    budget, total = acceptance_budget(frozen, config, len(locked))
    if sessions is not None:
        sessions.open_acceptance(total)
    write(output / "opened.json", {"frozen_sha": fingerprint(freeze), "reserved": total})
    result = {}
    for target, lanes in frozen.items():
        run, _ = runs[target]
        result[target] = accept(
            db,
            project,
            run.id,
            target,
            bundle,
            locked,
            lanes,
            config,
            model(target, "acceptance"),
            budget,
        )
        run.phase = m.RunPhase.COMPLETED
        run.task.status = m.TaskStatus.COMPLETED
        run.completed_at = datetime.now()
    db.commit()
    if budget.state.calls != {"target": total} or fingerprint(frozen) != freeze["training_sha"]:
        raise ValueError("frozen selection or acceptance count changed")
    return {
        **(
            {"mode": "simulation", "external_calls": 0, "micro_cny": 0}
            if sessions is None
            else sessions.report(frozen, total)
        ),
        "acceptance_calls": total,
        "frozen_sha": fingerprint(freeze),
        "targets_sha": fingerprint(result),
        "targets": result,
        "assessments": {
            target: assess_runs(lanes, result[target], config["critical"])
            for target, lanes in frozen.items()
        },
    }


def summary(output, report=None):
    """Shareable index omits the answer keys, raw prompt templates, and SQLite database."""

    def read(name):
        return parse((output / f"{name}.json").read_text())

    frozen, plan, training, opened = map(read, ("frozen", "confirmation", "training", "opened"))
    if report is None:
        report = read("report")
    preview_data = plan["preview"]
    if (
        fingerprint({k: v for k, v in preview_data.items() if k != "seal"}) != plan["confirmed"]
        or preview_data["seal"] != plan["confirmed"]
        or frozen["seal"] != plan["confirmed"]
        or (
            "assessment_protocol" in preview_data
            and set(report.get("assessments", {})) != set(training)
        )
        or fingerprint(training) != frozen["training_sha"]
        or fingerprint(frozen) != opened["frozen_sha"]
        or opened["frozen_sha"] != report["frozen_sha"]
        or report["acceptance_calls"] != opened["reserved"]
        or fingerprint(report["targets"]) != report["targets_sha"]
        or sum(len(r["trials"]) for r in report["targets"].values()) != opened["reserved"]
    ):
        raise ValueError("receipt mismatch")
    result = {k: v for k, v in report.items() if k != "targets"}
    result["preview"] = preview_data
    result["targets"] = {}
    for target, lanes in training.items():
        r = report["targets"][target]
        if "assessments" in report and report["assessments"][target] != assess_runs(
            lanes,
            r,
            preview_data["critical"],
            legacy=preview_data.get("assessment_protocol") == "paired-delivery-v1",
            include_attribution=preview_data.get("assessment_protocol") == "paired-delivery-v3",
        ):
            raise ValueError("assessment mismatch")
        item = {
            "site_reports": r["site_reports"],
            "questions": r["questions"],
            "vs_direct": r["vs_direct"],
            "repeats": r["repeats"],
            "unique_bodies": r["unique_bodies"],
        }
        if "arms" in preview_data:
            item["comparisons"] = r["comparisons"]
            item["arms"] = {}
        summaries = item.get("arms", item)
        for arm, run in lanes.items():
            scores = r["scores"][arm]
            if scores["snapshots"] != frozen["versions"][target][arm]:
                raise ValueError("candidate mismatch")
            summaries[arm] = {
                k: run[k] for k in ("calls", "reused", "milestones", "steps", "native")
            }
            if "arm" in run:
                summaries[arm]["arm"] = run["arm"]
                summaries[arm]["meter"] = run.get("meter")
            if "final_development" in run:
                summaries[arm]["final_development"] = run["final_development"]
            summaries[arm]["passed"] = {
                k: v["passed"] if v else None for k, v in scores["scores"].items()
            }
            summaries[arm]["decision"] = scores["decision"]
            summaries[arm]["after_second"] = scores["after_second"]
            summaries[arm]["first_repairs"] = scores["first_repairs"]
            summaries[arm]["vs_original"] = scores["vs_final"]["original"]
        result["targets"][target] = item
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=EXAMPLE)
    parser.add_argument("--confirm")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = asyncio.run(simulate(args.root, args.output, args.confirm))
    print(
        json.dumps(
            result
            if not args.confirm
            else {"saved": str(args.output), "acceptance_calls": result["acceptance_calls"]},
            ensure_ascii=False,
            indent=2,
        )
    )
