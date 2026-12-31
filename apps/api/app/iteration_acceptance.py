"""One held-out evaluation for the frozen recommendations. No optimizer callback here."""

from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from apps.api.app import evaluation_store as store
from apps.api.app import evaluation_text as text
from apps.api.app import evaluation_versions as versions
from apps.api.app import models as m
from apps.api.app.iteration_offline import answer_model, request_body, target_answer
from packages.evaluation import jobs
from packages.evaluation.comparison import (
    Candidate,
    fingerprint,
    metrics,
    review,
)
from packages.evaluation.iteration import first_repairs, measure
from packages.evaluation.iteration_report import comparison_fields, delivery_risk, validate_arms
from packages.evaluation.iteration_tracks import track_versions
from packages.evaluation.skill_bundle import encode
from packages.loop_core.budget import BudgetConfig, BudgetTracker


def snapshots(lanes, *, target=None):
    validate_arms(lanes, target)
    bodies, aliases = {}, {}
    for lane, run in lanes.items():
        if "round_versions" in run:
            track_versions(run)
        aliases[lane] = {}
        for name, index in run["milestones"].items():
            if index is None:
                aliases[lane][name] = None
                continue
            body = run["versions"][str(index)]
            sha = fingerprint(body)
            aliases[lane][name] = sha
            bodies[sha] = body
    if len({s["original"] for s in aliases.values()}) != 1:
        raise ValueError("all arms must share the frozen original")
    return bodies, aliases


def report(aliases, results, run, critical):
    final = results[aliases["final"]]
    deltas = {
        k: measure(results[sha], final, critical) if sha else None
        for k, sha in aliases.items()
        if k != "final"
    }
    base = deltas["original"]
    first = run.get("first_round", run["milestones"]["first"])
    repaired = None
    if first is not None and len(run["steps"]) > first and aliases["first"] != aliases["final"]:
        repaired = first_repairs(results[aliases["original"]], results[aliases["first"]], final)
    outcome = delivery_risk(base)["decision"]
    return {
        "all_repeats_correct": {
            name: sum(
                all(g.passed for (case, _), g in results[sha].items() if case == uid)
                for uid in {k[0] for k in final}
            )
            if sha
            else None
            for name, sha in aliases.items()
        },
        "snapshots": aliases,
        "scores": {k: metrics(results[v].values()) if v else None for k, v in aliases.items()},
        "vs_final": deltas,
        "first_repairs": repaired,
        "after_second": deltas["second"]["net"] if deltas.get("second") else None,
        "decision": outcome,
        "recommended": aliases["final"],
        "delivery": aliases["original"] if outcome == "keep_original" else None,
        "approval": "not_reviewed",
    }


def publish_pair(db, project_id, source, target, bundle, locked, repeats, bodies, results, pair):
    """Import existing answers into an independent site run. No second call to the target."""
    header = (
        text.HEADERS["prompt"]
        if target == "prompt"
        else bundle.skill.split("\n---\n", 1)[0] + "\n---\n"
    )
    by_arm = dict(zip(versions.SKILLS, pair, strict=True))
    spec = jobs.Submission(
        project_id=project_id,
        name=f"offline-{target}-{source}",
        mode="imported",
        files={
            "config.yaml": encode({**bundle.config.model_dump(), "repeats": repeats}),
            "dataset.jsonl": "\n".join(encode(bundle.items[uid].model_dump()) for uid in locked),
            **{versions.SKILLS[arm]: header + bodies[sha] for arm, sha in by_arm.items()},
        },
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        sub, plan = versions.prepare(spec, root)
        # Only this disposable database uses stable IDs for reproducible offline exports.
        identity = fingerprint([source, target, spec.model_dump(), asdict(plan)])
        job = store.build_plan(db, spec, sub, plan, uid=str(UUID(hex=identity[:32])))
        rows = []
        for key, contract in plan.expected():
            sha = by_arm[key.candidate]
            rows.append(
                encode(
                    {
                        "case": key.case,
                        "repeat": key.repeat,
                        "candidate": key.candidate,
                        "contract": contract,
                        "answer": results[sha, key.case, key.repeat],
                    }
                )
            )
        confirmation = jobs.Confirmation(
            plan_id=job.id, seal=job.seal, evidence_jsonl="\n".join(rows)
        )
        uid = store.enqueue(db, job, sub, plan, confirmation, None)
        db.refresh(job)
        run = db.get(m.Run, uid)
        run.started_at = datetime.now()
        run.run_config = {**run.run_config, "source_iteration": source, "body_sha": by_arm}
        run.task.artifact_type = m.ArtifactType(target)
        run.start_artifact_version.artifact.artifact_type = m.ArtifactType(target)
        summary, trials = versions.execute(job, root, sub, plan, lambda *_: None)
        store.publish(db, job, run, summary, trials, dict(plan.expected()))
        archive = store.read(db, job)
        return archive, {
            "plan_id": job.id,
            "run_id": uid,
            "source_iteration": source,
            "seal": job.seal,
            "result_sha": job.result_sha,
            "bodies": by_arm,
        }


def accept(db, project_id, source, target, bundle, locked, runs, spec, model, budget):
    bodies, aliases = snapshots(runs, target=target)
    repeats = spec["acceptance_repeats"]
    base = bundle.plan("imported")
    plan = replace(
        base,
        cases=tuple(replace(c, partition="locked_test") for c in base.cases if c.case in locked),
        candidates=tuple(Candidate(sha, {bundle.config.business: sha}) for sha in bodies),
        repeats=repeats,
        comparisons=(),
        context={
            **base.context,
            "mode": "offline_acceptance",
            "source": source,
            "execution_modes": {sha: target for sha in bodies},
            "tools": {},
        },
    )
    trials = []
    raw = {}
    request_log = []
    api = answer_model(bundle, spec)
    for key, contract in plan.expected():
        request = request_body(bundle, target, bodies[key.candidate], key.case, api=api)
        budget.record_call("target")
        answer = target_answer(model, request, key, "locked_test")
        if not text.valid_text(answer):
            raise TypeError("missing acceptance answer")
        raw[key.candidate, key.case, key.repeat] = answer
        grade = bundle.score(key, contract, answer)
        trials.append(grade)
        request_log.append(
            {"request_sha": fingerprint(request), "answer": answer, "grade": asdict(grade)}
        )
    checked = review(plan, trials)
    if checked.issues or len(locked) * repeats * len(bodies) != len(checked.valid):
        raise ValueError("incomplete acceptance")
    by_body = {sha: {} for sha in bodies}
    for k, grade in checked.valid.items():
        by_body[k.candidate][k.case, k.repeat] = grade
    paired = []
    original = next(iter(aliases.values()))["original"]
    for sha in bodies:
        if sha == original:
            continue
        archive, meta = publish_pair(
            db, project_id, source, target, bundle, locked, repeats, bodies, raw, (original, sha)
        )
        for trial in archive.trials.values():
            arm = meta["bodies"][trial.variant]
            grade = by_body[arm][trial.key.case, trial.key.repeat]
            if (trial.passed, trial.fields, trial.extra) != (
                grade.passed,
                grade.fields,
                list(grade.extra),
            ):
                raise ValueError("site scoring mismatch")
        paired.append(meta)
    scores = {
        name: report(keys, by_body, runs[name], spec["critical"]) for name, keys in aliases.items()
    }
    return {
        **comparison_fields(runs, scores, by_body, spec["critical"]),
        "unique_bodies": len(bodies),
        "questions": len(locked),
        "repeats": repeats,
        "site_reports": paired,
        "trials": request_log,
        "plan_sha": fingerprint(asdict(plan)),
        "scores": scores,
    }


def acceptance_budget(frozen, spec, count):
    budget = BudgetTracker(BudgetConfig(max_target_calls=spec["acceptance_limit"]))
    total = (
        sum(len(snapshots(lanes, target=target)[0]) for target, lanes in frozen.items())
        * count
        * spec["acceptance_repeats"]
    )
    budget.require_batch(targets=total)
    return budget, total
