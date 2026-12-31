"""Persistence and publication checks for evaluation plans, worker results and reports."""

from dataclasses import asdict
from datetime import datetime
from math import isclose
from uuid import uuid4

from apps.api.app import evaluation_text as text
from apps.api.app import evaluation_versions as versions
from apps.api.app import evaluation_workbooks as workbooks
from apps.api.app import models as m
from apps.api.app import personal_models as personal
from apps.api.app.business_review import freeze_rules
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.evidence import database_values, freeze_cases
from packages.evaluation.skill_bundle import encode, parse


def log(db, job, stage, done=0):
    db.add(
        m.RunLog(
            run_id=job.run_id,
            phase=stage,
            message=encode(
                {"stage": stage, "done": done, "planned": job.snapshot["context"]["planned"]}
            ),
        )
    )


def describe(spec, bundle, plan):
    if spec.mode == "workbook":
        return workbooks.describe(spec, bundle, plan)
    return versions.describe(spec, bundle, plan)


def build_plan(
    db, spec, bundle, plan, rules=(), *, uid=None, choice=None,
    split_index=None, reserved=None, supplements=None,
):
    context = describe(spec, bundle, plan)
    if choice:
        text.freeze(context, spec, bundle, plan, choice)
    freeze_rules(context, bundle.items, rules)
    snapshot = {"spec": spec.model_dump(), "context": context}
    if split_index is not None:
        context["split_index"] = split_index
    if supplements is not None:
        # Private material never enters the worker bundle, reports or export.
        snapshot["reserved_cases"] = supplements.model_dump()
        context["reserved"] = reserved
        context["reserved_sha"] = fingerprint(snapshot["reserved_cases"])
    job = m.EvaluationPlan(
        id=uid or str(uuid4()),
        project_id=spec.project_id,
        snapshot=snapshot,
        seal=fingerprint(context),
    )
    db.add(job)
    db.flush()
    for arm, settings in context["variants"].items():
        db.add(m.EvaluationVariant(plan_id=job.id, variant=arm, settings=settings))
    db.flush()
    return job


def freeze(db, spec, bundle, plan, rules=()):
    job = build_plan(db, spec, bundle, plan, rules)
    context = job.snapshot["context"]
    db.commit()
    return {
        "plan_id": job.id,
        "seal": job.seal,
        "preview": context,
        "template": [] if spec.mode == "workbook" else versions.template(spec, bundle, plan),
    }


def check_reserved(job):
    ctx = job.snapshot["context"]
    present = "reserved_cases" in job.snapshot
    ar.require(
        present == ("reserved" in ctx) == ("reserved_sha" in ctx)
        and (not present or ctx["reserved_sha"] == fingerprint(job.snapshot["reserved_cases"])),
        "plan_changed",
    )


def unpack(job, root):
    check_reserved(job)
    frozen = job.snapshot["context"]
    if frozen["mode"] == "workbook":
        spec = workbooks.Submission.model_validate(job.snapshot["spec"])
        ar.require(
            spec == workbooks.submission(job.project_id, frozen["name"], frozen["ids"]),
            "workbook_source_changed",
        )
        bundle, plan = workbooks.prepare(spec, root)
    else:
        schema = versions.online.Online if job.snapshot["spec"]["mode"] == "deepseek" else jobs.Submission
        spec = schema.model_validate(job.snapshot["spec"])
        bundle, plan = (
            text.prepare(spec, root, "V0" in frozen["variants"])
            if frozen["mode"] == "automatic"
            else versions.prepare(spec, root)
        )
    context = describe(spec, bundle, plan)
    if frozen["mode"] == "automatic":
        text.freeze(
            context,
            spec,
            bundle,
            plan,
            {
                "api": text.from_context(frozen),
                "group": frozen["group"],
                "owner": frozen.get("owner"),
                "max_micro_cny": frozen.get("max_micro_cny"),
                "target": frozen.get("target", "skill"),
            },
        )
    if "split_index" in frozen:
        context["split_index"] = frozen["split_index"]
    if "reserved" in frozen:
        context.update(reserved=frozen["reserved"], reserved_sha=frozen["reserved_sha"])
    freeze_rules(context, bundle.items, job.snapshot["context"].get("risk_rules", ()))
    ar.require(
        job.project_id == spec.project_id
        and job.snapshot["context"] == context
        and job.seal == fingerprint(context),
        "plan_changed",
    )
    return bundle, plan


def confirm(db, job, bundle, plan, body):
    actor = db.info.get("actor")
    run_id = enqueue(db, job, bundle, plan, body, actor.id if actor else None)
    db.commit()
    return run_id


def validate_payload(job, bundle, plan, evidence):
    mode = job.snapshot["context"]["mode"]
    if mode in ("automatic", "workbook"):
        ar.require(evidence == "", "unexpected_evidence")
    else:
        versions.validate_evidence(mode, bundle, plan, evidence)


def enqueue(db, job, bundle, plan, body, user_id):
    """No commit here. A scheduler tick owns both the queue and its occurrence."""
    sha = ar.digest(body.evidence_jsonl.encode())
    ar.require(body.seal == job.seal, "wrong_plan")
    if job.run_id is not None:
        ar.require(sha == job.evidence_sha, "already_confirmed")
        return job.run_id
    validate_payload(job, bundle, plan, body.evidence_jsonl)
    # One successful confirmation owns all child records, even with concurrent submissions.
    count = (
        db.query(m.EvaluationPlan)
        .filter_by(id=job.id, state="preview", seal=body.seal)
        .update(
            {"state": "queued", "evidence": body.evidence_jsonl, "evidence_sha": sha},
            synchronize_session=False,
        )
    )
    ar.require(count == 1, "already_confirmed")
    ctx = job.snapshot["context"]
    config = {
        "run_mode": "evaluate",
        "evaluation_plan": job.id,
        "explicit_partitions": {"execution": list(bundle.items)},
        "source": ctx["mode"],
        "seal": job.seal,
        "limits": ctx["limits"],
    }
    kind = m.ArtifactType.PROMPT if ctx.get("target") == "prompt" else m.ArtifactType.SKILL
    task = m.OptimizationTask(
        project_id=job.project_id,
        name=ctx["name"],
        artifact_type=kind,
        status=m.TaskStatus.READY,
        config_snapshot=config,
    )
    artifact = m.Artifact(task=task, artifact_type=kind, content_hash=bundle.manifest["SKILL.md"])
    version = m.ArtifactVersion(artifact=artifact, version_label="original", content=bundle.skill)
    run = m.Run(
        task=task,
        run_label=ctx["name"],
        run_config=config,
        max_rounds=1,
        start_artifact_version=version,
    )
    db.add(run)
    db.flush()
    if versions.SECOND in ctx["manifest"]:
        db.add(
            m.ArtifactVersion(
                artifact=artifact,
                version_label="second",
                content=job.snapshot["spec"]["files"][versions.SECOND],
                parent_version_id=version.id,
            )
        )
    job.run_id = run.id
    if user_id is not None:
        db.add(m.EvaluationRequester(plan_id=job.id, user_id=user_id, project_id=job.project_id))
    dataset = m.Dataset(task_id=task.id, name=ctx["business"])
    db.add(dataset)
    db.flush()
    cases = {}
    for uid, item in bundle.items.items():
        question, expected = database_values(item)
        cases[uid] = m.TestCase(
            dataset_id=dataset.id,
            question=question,
            expected_answer=expected,
        )
    db.add_all(cases.values())
    db.flush()
    freeze_cases(bundle, cases)
    for k, contract in plan.expected():
        db.add(
            m.EvaluationTrial(
                plan_id=job.id,
                variant=k.candidate,
                business=k.business,
                partition=k.partition,
                case_id=k.case,
                repeat=k.repeat,
                test_case_id=cases[k.case].id,
                contract=contract,
            )
        )
    log(db, job, "queued")
    db.flush()
    return run.id


def slots(db, job):
    check_reserved(job)
    variants = {
        v.variant: v.settings for v in db.query(m.EvaluationVariant).filter_by(plan_id=job.id)
    }
    ar.require(variants == job.snapshot["context"]["variants"], "variant_mismatch")
    run = db.get(m.Run, job.run_id)
    spec = job.snapshot["spec"]
    ctx = job.snapshot["context"]
    ar.require(
        job.seal == fingerprint(ctx)
        and run.task.project_id == job.project_id
        and run.run_config.get("seal") == job.seal
        and run.run_config.get("evaluation_plan") == job.id
        and run.start_artifact_version
        and run.start_artifact_version.artifact.task_id == run.task_id
        and run.start_artifact_version.content == spec["files"]["SKILL.md"]
        and {k: ar.digest(v.encode()) for k, v in spec["files"].items()} == ctx["manifest"]
        and ar.digest(job.evidence.encode()) == job.evidence_sha,
        "binding_mismatch",
    )
    if versions.SECOND in ctx["manifest"]:
        ar.require(
            [
                v.content
                for v in run.start_artifact_version.artifact.versions
                if v.version_label == "second"
            ]
            == [spec["files"][versions.SECOND]],
            "version_mismatch",
        )
    cases = {
        r.id: r
        for r in db.query(m.TestCase).join(m.Dataset).filter(m.Dataset.task_id == run.task_id)
    }
    grid = {
        TrialKey(t.business, t.partition, t.case_id, t.repeat, t.variant): t
        for t in db.query(m.EvaluationTrial).filter_by(plan_id=job.id)
    }

    source = {q["id"]: q for q in map(parse, spec["files"]["dataset.jsonl"].splitlines())}
    ar.require(
        len(source) == len(cases) and set(cases) == {r.test_case_id for r in grid.values()},
        "case_mismatch",
    )
    for row in grid.values():
        case = cases[row.test_case_id]
        item = source[row.case_id]
        ar.require(
            case.question == encode({k: item[k] for k in ("id", "prompt", "input")})
            and case.expected_answer == encode(item["expected"]),
            "case_mismatch",
        )
    return grid


def results_sha(report, grid):
    return fingerprint(
        [
            report,
            sorted(
                (row.contract, row.test_case_id, fingerprint(row.detail)) for row in grid.values()
            ),
        ]
    )


def check_summary(context, report, trials):
    """Reconcile the five displayed dimensions with the rows before sealing a site run."""
    groups = {variant: [] for variant in context["variants"]}
    for key, row in trials.items():
        ar.require(row.key == key and row.variant == key.candidate, "invalid_trial")
        groups[key.candidate].append(row)
    ar.require(
        report.complete
        and report.valid == report.planned == context["planned"] == len(trials)
        and report.repeats == context["repeats"]
        and report.overall.keys() == groups.keys()
        and report.by_business == {context["business"]: report.overall},
        "summary_mismatch",
    )
    for variant, rows in groups.items():
        actual = ar.dimensions(rows, report.repeats)
        published = report.overall[variant].model_dump()
        # Imported rows may arrive in a different order from the sorted detail export.
        a = actual["business"].pop("field_macro")
        b = published["business"].pop("field_macro", None)
        same_mean = a == b or (a is not None and b is not None and isclose(a, b, rel_tol=1e-12))
        ar.require(same_mean and actual == published, "summary_mismatch")


def publish(db, job, run, report, trials, expected):
    grid = slots(db, job)
    ar.require(
        {k: t.contract for k, t in grid.items()} == expected and grid.keys() == trials.keys(),
        "slot_mismatch",
    )
    check_summary(job.snapshot["context"], report, trials)
    for key, row in grid.items():
        row.detail = trials[key].model_dump(mode="json")
    public = report.model_dump(mode="json")
    job.result_sha = results_sha(public, grid)
    db.add(
        m.Report(
            run_id=run.id,
            summary=f"评测完成 {len(grid)} 题次",
            metric_trends={"evaluation": public},
            resource_consumption=public["totals"] or public["offline"],
            candidate_comparison={k: g["business"] for k, g in public["overall"].items()},
        )
    )
    finish(db, job, run, "completed", len(grid))


def finish(db, job, run, state, done=0, reason=None):
    run.completed_at = datetime.now()
    run.elapsed_seconds = (run.completed_at - run.started_at).total_seconds()
    run.phase = m.RunPhase(state)
    run.current_round = int(state == "completed")
    run.task.status = m.TaskStatus(state)
    run.stop_reason = reason
    job.state = state
    job.lease_token = job.lease_until = None
    if job.snapshot["context"]["mode"] == "automatic":
        personal.release(db, job)
    log(db, job, state, done)
    db.commit()


def by_run(db, run_id):
    return db.query(m.EvaluationPlan).filter_by(run_id=run_id).one_or_none()


def read(db, job):
    ar.require(job.state == "completed", "report_unavailable")
    stored = db.query(m.Report).filter_by(run_id=job.run_id).one_or_none()
    ar.require(stored is not None and stored.metric_trends, "missing_report")
    public = stored.metric_trends["evaluation"]
    grid = slots(db, job)
    ar.require(job.result_sha == results_sha(public, grid), "result_mismatch")
    schema = {"automatic": text.TextReport, "workbook": workbooks.Report}.get(
        job.snapshot["context"]["mode"], ar.Report
    )
    report = schema.model_validate(public)
    if report.source == "automatic":
        text.verify_usage(db, job, public["totals"])
    elif report.source == "deepseek":
        versions.online.verify_usage(db, job, public["totals"])
    ar.require(
        report.run_id == str(job.run_id)
        and report.complete
        and report.planned == len(grid)
        and report.seal == fingerprint([job.snapshot["context"], job.evidence_sha]),
        "invalid_report",
    )
    trials = {}
    for key, row in grid.items():
        t = ar.Detail.model_validate(row.detail)
        ar.require(
            t.key == key and t.variant == key.candidate and t.trial_id not in trials
            and t.trial_id == fingerprint([report.run_id, t.variant, asdict(key)]),
            "invalid_trial",
        )
        trials[t.trial_id] = t
    if report.source == "workbook":
        products = db.query(m.WorkbookDelivery).filter_by(plan_id=job.id)
        ar.require(
            {p.trial_id: ar.digest(p.content) for p in products}
            == {tid: t.file_sha256 for tid, t in trials.items()},
            "workbook_changed",
        )
    return ar.Archive(report, dict(sorted(trials.items(), key=lambda x: x[1].key)))
