"""Publish scripted Agent receipts through the existing evaluation.v1 report and trial API."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.agent_execution import prepare
from scripts.agent_execution_report import verified
from scripts.skill_dimensions import load

from . import archives as ar
from . import jobs
from .comparison import TrialKey, fingerprint

PACK = Path("examples/agent-execution/store-roster")
CAPTURE = Path("docs/checkpoints/2026-12-31/agent-execution-01")
FILES = ("plan.json", "agent.json", "replies.json", "sha256.json", "report.json", "trials.json")


def snapshot(entry):
    paths = [*(PACK / name for name in jobs.AGENT_FILES), *(CAPTURE / name for name in FILES)]
    files = {p: ar.data(p) for p in paths}
    seal = fingerprint({str(p): ar.digest(raw) for p, raw in files.items()})
    ar.require(seal == entry.seal, "manifest_mismatch")
    return files


def historical(entry, files):
    # Replay exactly the pinned bytes. Never run a subprocess or read a user-supplied path.
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for folder, names in ((PACK, jobs.AGENT_FILES), (CAPTURE, FILES)):
            (root / folder).mkdir(parents=True)
            for name in names:
                (root / folder / name).write_bytes(files[folder / name])
        report, trials = project(entry, prepare(root / PACK), root / CAPTURE)
    return ar.Archive(report, {t.trial_id: t for t in trials.values()})


def execute(run_id, pack, out, bundle, context, notify):
    prepared = prepare(pack, bundle=bundle)
    ar.require(fingerprint(asdict(prepared[1])) == context["plan_sha"], "plan_changed")
    notify("sandbox")
    jobs.simulate(pack, out, None)
    notify("scoring")
    entry = ar.Entry(
        run_id=str(run_id),
        source="simulation",
        stages=("P3",),
        businesses=(context["business"],),
        variants=prepared[1].ids,
        repeats=context["repeats"],
        planned=context["planned"],
        seal=fingerprint([context, ar.digest(b"")]),
    )
    return project(entry, prepared, out, context=context)


def project(entry, prepared, source, *, context=None):
    bundle, plan, _, _ = prepared
    summary, rows, items, traces = verified(prepared, source)
    if context is None:
        ar.require(
            fingerprint(summary) == fingerprint(load(source / "report.json"))
            and fingerprint(rows) == fingerprint(load(source / "trials.json")),
            "agent_replay_mismatch",
        )
    name = bundle.config.business
    # verified() already matches the official attempt counts to the raw ledger.
    ar.require(
        len(items) == len(rows) == entry.planned == summary["valid"]
        and entry.businesses == (name,)
        and entry.repeats == plan.repeats
        and entry.variants == plan.ids,
        "agent_coverage_mismatch",
    )
    cases = {c.case: asdict(c) for c in plan.cases}
    trials = {}
    for item in items:
        key = TrialKey(**item["grade"]["key"])
        task = bundle.items[key.case]
        case = {**cases[key.case], "prompt": task.prompt, "input": task.input}
        trials[key] = ar.detail(entry, case, key, item, key.candidate, traces)
    ar.require(not traces and len(trials) == entry.planned, "unmatched_agent_trace")
    for row in rows:
        detail = trials[TrialKey(**row["key"])]
        ar.require(
            detail.trace == row["trace_sha"] and detail.passed == row["file_correct"],
            "agent_trial_mismatch",
        )
        row.update(trial_id=detail.trial_id, family=detail.family)
    groups = {
        arm: ar.dimensions([t for t in trials.values() if t.variant == arm], plan.repeats)
        for arm in entry.variants
    }
    audit = {
        key: summary[key]
        for key in (
            "protocol",
            "transport",
            "independent_tasks",
            "families",
            "outcomes",
            "arms",
            "official",
            "local_gateway_calls",
            "receipts_sha",
            "trials_sha",
        )
    }
    plan_sha = {"execution": summary["plan_sha"]}
    if context:
        ar.require(context["plan_sha"] == summary["plan_sha"], "plan_changed")
        plan_sha["preview"] = context["plan_sha"]
    report = ar.Report(
        **entry.model_dump(),
        complete=True,
        valid=len(trials),
        cases=len(cases),
        model=None,
        limits=jobs.ZERO,
        plan_sha=plan_sha,
        skill_sha={name: bundle.manifest["SKILL.md"]},
        totals=None,
        offline=summary["offline"],
        overall=groups,
        by_business={name: groups},
        by_skill={},
        by_scope={},
        assessments={**summary["assessments"], "agent_execution": {**audit, "rows": rows}},
        arm_labels={arm: ar.ARMS[arm] for arm in entry.variants},
        framework=summary["framework"],
        permissions=context["permissions"] if context else plan.context["permissions"],
        price_micro=None,
    )
    return report, trials
