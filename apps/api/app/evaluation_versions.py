"""Two Skill versions on the site's existing sealed evaluation queue."""

from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal

from apps.api.app import evaluation_online as online
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import Candidate, TrialKey, fingerprint
from packages.evaluation.dimensions import Evidence, evaluate
from packages.evaluation.skill_bundle import Strict, encode, parse
from scripts.skill_eval import template as answer_template
from scripts.skill_sandbox import Fixture

SKILLS = {"V1": "SKILL.md", "V2": "SKILL.v2.md"}
SECOND = SKILLS["V2"]


class Answer(Strict):
    candidate: Literal["V1", "V2"]
    case: str
    repeat: int
    contract: str
    answer: str


class Script(Fixture):
    candidate: Literal["V1", "V2"]
    contract: str


def version(spec, arm):
    files = dict(spec.files)
    files["SKILL.md"] = files[SKILLS[arm]]
    del files[SECOND]
    return spec.model_copy(update={"files": files})


def version_trial(detail, run_id, arm, ledger):
    """Bind the sandbox's D trace to the public V1/V2 row and its own charge ledger."""
    key = replace(detail.key, candidate=arm)
    return detail.model_copy(
        update={
            "key": key,
            "variant": arm,
            "ledger": ledger,
            "trial_id": fingerprint([str(run_id), arm, asdict(key)]),
        }
    )


def prepare(spec, root):
    if spec.mode == "agent_execution":
        # The sealed pack defines one Skill and its no-Skill control, never a V1/V2 pair.
        return jobs.prepare(spec, root)
    if spec.mode == "deepseek":
        if "checks.yaml" in spec.files:
            raise ValueError("unsupported live files")
        bundle, plan = prepare(spec.model_copy(update={"mode": "simulation"}), root)
        return bundle, replace(
            plan,
            context={
                **plan.context,
                "mode": "deepseek",
                "permissions": "gateway",
                **spec.budget.model_dump(),
            },
        )
    if SECOND not in spec.files:
        return jobs.prepare(spec, root)
    bundle, base = jobs.prepare(version(spec, "V1"), root)
    if spec.files[SECOND] == bundle.skill:
        raise ValueError("identical_versions")
    # The preview root itself may be the temporary directory. Never write to its parent.
    other = root / "second-pack"
    other.mkdir()
    jobs.prepare(version(spec, "V2"), other)
    name = bundle.config.business
    hashes = {arm: ar.digest(spec.files[file].encode()) for arm, file in SKILLS.items()}
    simulated = spec.mode == "simulation"
    settings = {
        arm: {"body": sha, "tools": base.context["tools"]["D"] if simulated else []}
        for arm, sha in hashes.items()
    }
    context = {
        **base.context,
        "execution_modes": settings,
        "tools": {a: s["tools"] for a, s in settings.items()},
        "manifest": {k: ar.digest(v.encode()) for k, v in spec.files.items()},
    }
    return bundle, replace(
        base,
        candidates=tuple(Candidate(a, {name: h}) for a, h in hashes.items()),
        context=context,
        comparisons=(("V1", "V2"),),
    )


def describe(spec, bundle, plan):
    if spec.mode == "deepseek":
        ctx = describe(spec.model_copy(update={"mode": "simulation"}), bundle, plan)
        ctx.pop("control_files", None)
        return online.describe(spec, ctx, plan)
    ctx = jobs.describe(spec, bundle, plan)
    if SECOND in spec.files:
        ctx["permissions"]["skill"] = list(SKILLS) if spec.mode == "simulation" else None
        ctx["runtime_sha"] = fingerprint(
            [ctx["runtime_sha"], ar.digest(Path(__file__).read_bytes())]
        )
        if spec.mode == "simulation":
            # Each underlying four-arm simulation also verifies the no-Skill control.
            ctx["control_files"] = ctx["planned"]
            if ctx["planned"] * 4 > 4096:
                raise ValueError("offline plan exceeds 4096 trials")
    return ctx


def template(spec, bundle, plan):
    if spec.mode == "deepseek":
        return []
    if SECOND not in spec.files:
        return jobs.template(spec, bundle, plan)
    if spec.mode == "simulation":
        return template_mode(plan, bundle)
    return list(answer_template(plan))


def template_mode(plan, bundle):
    return [
        {
            "candidate": arm,
            "case": uid,
            "contract": fingerprint([plan.context, arm, uid]),
            "answer": None,
            "load_skill": None,
        }
        for uid in bundle.items
        for arm in plan.ids
    ]


def validate_evidence(mode, bundle, plan, text):
    if mode == "deepseek":
        ar.require(text == "", "unexpected_evidence")
        return
    if plan.ids != tuple(SKILLS):
        return jobs.validate_evidence(mode, bundle, plan, text)
    simulated = mode == "simulation"
    expected = {
        (r["candidate"], r["case"], r.get("repeat")): r["contract"]
        for r in (template_mode(plan, bundle) if simulated else answer_template(plan))
    }
    for number, line in enumerate(text.splitlines(), 1):
        try:
            row = (Script if simulated else Answer).model_validate(parse(line))
            if (
                expected.pop((row.candidate, row.case, getattr(row, "repeat", None)))
                != row.contract
            ):
                raise ValueError()
            if simulated and (not row.answer.strip() or len(row.answer.encode()) > 4096):
                raise ValueError()
        except (KeyError, ValueError) as exc:
            raise ValueError(f"answers:{number}") from exc
    if expected:
        raise ValueError("incomplete evidence")


def imported(bundle, plan, text, run_id):
    grades = []
    responses = {}
    for line in text.splitlines():
        row = Answer.model_validate(parse(line))
        key = TrialKey(bundle.config.business, "execution", row.case, row.repeat, row.candidate)
        grades.append(bundle.score(key, row.contract, row.answer, source="imported"))
        responses[key] = Evidence(answer=row.answer)
    summary, records = evaluate(plan, grades, responses)
    ar.require(summary["complete"], "incomplete_versions")
    cases = {case.case: asdict(case) for case in plan.cases}
    entry = ar.Entry(
        run_id=str(run_id),
        source="imported",
        stages=("P1",),
        businesses=(bundle.config.business,),
        variants=plan.ids,
        repeats=plan.repeats,
        planned=len(records),
        seal=summary["plan_sha"],
    )
    trials = {}
    for row in records:
        key = TrialKey(**row["grade"]["key"])
        item = bundle.items[key.case]
        case = {**cases[key.case], "prompt": item.prompt, "input": item.input}
        detail = ar.detail(entry, case, key, row, key.candidate, {})
        detail.ledger = "imported"
        trials[key] = detail
    return trials


def execute(job, root, bundle, plan, notify):
    ctx = job.snapshot["context"]
    text = job.evidence
    if SECOND not in ctx["manifest"]:
        return jobs.execute(job.run_id, root, bundle, ctx, text, notify)
    spec = jobs.Submission.model_validate(job.snapshot["spec"])
    name = ctx["business"]
    checks = {}
    if spec.mode == "imported":
        trials = imported(bundle, plan, text, job.run_id)
    else:
        trials = {}
        for arm in plan.ids:
            notify("sandbox_" + arm)
            work = root / arm
            (work / "pack").mkdir(parents=True)
            branch = version(spec, arm)
            sub, base = jobs.prepare(branch, work / "pack")
            local = jobs.describe(branch, sub, base)
            fixtures = "\n".join(
                encode({k: r[k] for k in ("case", "answer", "load_skill")})
                for r in map(parse, text.splitlines())
                if r["candidate"] == arm
            )
            result, details = jobs.execute(
                job.run_id, work, sub, local, fixtures, lambda stage: None
            )
            ar.require(result.complete, "incomplete_sandbox")
            for old, d in details.items():
                if old.candidate != "D":
                    continue
                item = version_trial(d, job.run_id, arm, "agent/" + arm)
                trials[item.key] = item
            hints = [
                d.offline_file_check
                for k, d in trials.items()
                if k.candidate == arm and d.offline_file_check
            ]
            if hints:
                checks[arm] = {
                    "total": {
                        "files": len(hints),
                        **{
                            status: sum(h["outcome"] == status for h in hints)
                            for status in ("flagged_wrong", "missed_wrong", "false_alert")
                        },
                    }
                }
    notify("scoring")
    ar.require(set(trials) == set(dict(plan.expected())), "missing_version_trials")
    groups = {
        a: ar.dimensions([d for k, d in trials.items() if k.candidate == a], plan.repeats)
        for a in plan.ids
    }
    report = ar.Report(
        run_id=str(job.run_id),
        source=spec.mode,
        stages=("P1",),
        businesses=(name,),
        variants=plan.ids,
        repeats=plan.repeats,
        planned=len(trials),
        seal=fingerprint([ctx, job.evidence_sha]),
        complete=True,
        valid=len(trials),
        cases=len(bundle.items),
        model=None,
        limits=ctx["limits"],
        plan_sha={"preview": ctx["plan_sha"]},
        skill_sha={a: ctx["manifest"][file] for a, file in SKILLS.items()},
        totals=None,
        offline={"external_calls": 0, "micro_cny": 0, "control_files": ctx.get("control_files", 0)},
        overall=groups,
        by_business={name: groups},
        by_skill={},
        by_scope={},
        assessments={k: {"status": "not_assessed"} for k in ("human", "model")},
        arm_labels={"V1": "original", "V2": "candidate"},
        offline_file_checks=checks,
        framework=ctx["framework"],
        permissions=ctx["permissions"],
        price_micro=None,
    )
    return report, trials
