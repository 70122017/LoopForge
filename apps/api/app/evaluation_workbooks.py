"""Bind trusted offline SpreadsheetBench jobs to the existing workbench queue."""

from dataclasses import asdict, replace
from pathlib import Path
from tarfile import TarError
from typing import Literal
from zipfile import BadZipFile

from pydantic import Field

from apps.api.app import evaluation_text as text
from apps.api.app import evaluation_versions as versions
from packages.benchmark.materials import local
from packages.benchmark.spreadsheet_examples import EXAMPLES
from packages.benchmark.spreadsheet_recalc import engine_version
from packages.benchmark.spreadsheet_source import ARCHIVE_SHA256
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import Strict, encode
from packages.evaluation.spreadsheet_report import workbook_fields
from packages.optimizers import skillopt_runtime
from scripts import spreadsheet_iteration as sheets


class Preview(Strict):
    project_id: int | None = Field(None, gt=0)
    new_project: str | None = Field(None, max_length=200)
    name: str = Field(min_length=1, max_length=100)
    ids: list[str] = Field(min_length=1, max_length=len(EXAMPLES))


class Submission(jobs.Submission):
    mode: Literal["workbook"] = "workbook"
    agent: Literal["spreadsheetbench"] = "spreadsheetbench"
    ids: list[str]


class Report(ar.Report):
    source: Literal["workbook"] = "workbook"
    task_name: str
    grader: Literal["spreadsheetbench"] = "spreadsheetbench"


MISSING_SOURCE = (
    "本机未安装或无法核验锁定版 SkillOpt 和 SpreadsheetBench 开发数据，请按 README 准备离线资源。"
)


class Unavailable(RuntimeError):
    pass


def _sources(*, bodies=False):
    try:
        return sheets.workbook_catalog(), sheets.workbook_variants() if bodies else None
    except (OSError, ValueError, KeyError, TypeError, TarError, BadZipFile):
        raise Unavailable(MISSING_SOURCE) from None


def catalog():
    items, _ = _sources()
    return {
        "items": [
            {
                k: r[k]
                for k in (
                    "id",
                    "family",
                    "instruction",
                    "basis",
                    "formula_required",
                    "format_required",
                )
            }
            for r in items
        ],
        "calculator": engine_version(),
    }


def submission(pid, name, ids):
    """Only IDs cross the trust boundary. Never accept executable files or client paths."""
    if not name.strip() or len(set(ids)) != len(ids) or not ids or not set(ids) <= EXAMPLES.keys():
        raise ValueError("invalid_workbooks")
    rows, variants = _sources(bodies=True)
    items = {r["id"]: r for r in rows}
    dataset = []
    for uid in ids:
        row = items[uid]
        dataset.append(
            encode(
                {
                    "id": uid,
                    "family": row["family"],
                    "prompt": row["instruction"],
                    "input": {
                        k: row[k]
                        for k in (
                            "input_sha",
                            "target",
                            "protected",
                            "basis",
                            "script_sha",
                            "formula_required",
                            "format_required",
                            "rules_sha",
                        )
                    },
                    "expected": {"answer_sha": row["answer_sha"]},
                    "should_trigger": True,
                }
            )
        )
    # The envelope carries checksums, never the golden workbook. The actual
    # grading boundary below is the official workbook evaluator, not a text match.
    files = {
        "config.yaml": encode(
            {
                "version": 1,
                "business": "spreadsheetbench",
                "repeats": 1,
                "grader": "strict_json",
                "model": "offline-fixture",
            }
        ),
        "dataset.jsonl": "\n".join(dataset),
        **{f: text.HEADERS["skill"] + variants[v] for v, f in versions.SKILLS.items()},
    }
    return Submission(project_id=pid, name=name.strip(), ids=ids, files=files)


def prepare(spec, root):
    bundle, base = versions.prepare(spec, root)
    grader = fingerprint([skillopt_runtime.SHA256, "spreadsheetbench"])
    cases = tuple(
        replace(
            c,
            input_sha=bundle.items[c.case].input["input_sha"],
            answer_sha=bundle.items[c.case].expected["answer_sha"],
            grader=grader,
        )
        for c in base.cases
    )
    return bundle, replace(base, cases=cases)


def describe(spec, bundle, plan):
    ctx = jobs.describe(spec, bundle, plan)
    sources = sorted((ar.ROOT / "packages/benchmark").glob("spreadsheet_*.py"))
    sources.extend(
        [
            Path(sheets.__file__),
            Path(__file__),
            ar.ROOT / "packages/evaluation/spreadsheet_report.py",
        ]
    )
    ctx.update(
        ids=spec.ids,
        grader="spreadsheetbench",
        framework={"skillopt": skillopt_runtime.REVISION, "dataset_sha": ARCHIVE_SHA256},
        permissions={"network": "none", "read": ["initial.xlsx"], "write": ["1_pred.xlsx"]},
        runtime_sha=fingerprint(
            [ctx["runtime_sha"], *[ar.digest(p.read_bytes()) for p in sources]]
        ),
    )
    return ctx


def execute(job, root, bundle, plan, notify):
    ctx = job.snapshot["context"]
    notify("workbooks")
    output = root / "workbooks"
    rows = sheets.run_workbooks(output, ctx["ids"], on_check=lambda: notify("scoring"))
    slots = {(k.candidate, k.case): k for k, _ in plan.expected()}
    cases = {c.case: c for c in plan.cases}
    deliveries, trials, products = [], {}, {}
    run = str(job.run_id)
    for result in rows:
        uid, variant = result["id"], result["variant"]
        key = slots.pop((variant, uid), None)
        ar.require(key is not None, "unexpected_workbook")
        item, case = bundle.items[uid], cases[uid]
        body = job.snapshot["spec"]["files"][versions.SKILLS[variant]].removeprefix(
            text.HEADERS["skill"]
        )
        ar.require(
            result["file"] == f"{variant}/predictions/{uid}/1_pred.xlsx"
            and result["revision"] == ctx["framework"]["skillopt"]
            and result["body_sha"] == ar.digest(body.encode())
            and result["script_sha"] == item.input["script_sha"][variant]
            and result["input_sha"] == case.input_sha
            and result["answer_sha"] == case.answer_sha
            and result["basis"] == item.input["basis"]
            and result["rules_sha"] == item.input["rules_sha"]
            and type(result["official_ok"]) is bool
            and type(result["protected_ok"]) is bool
            and result["formula"]["required"] is item.input["formula_required"]
            and (result["format"]["requirements"]["status"] != "not_applicable")
            is item.input["format_required"],
            "workbook_contract_mismatch",
        )
        content = local(output, result["file"], ".xlsx").read_bytes()
        ar.require(ar.digest(content) == result["output_sha"], "workbook_changed")
        tid = fingerprint([run, variant, asdict(key)])
        products[tid] = content
        passed = result["official_ok"]
        fields = workbook_fields(
            [{"stage": "eval", "no": 1, "ok": passed}],
            [{"no": 1, "protected_ok": result["protected_ok"]}],
        )
        delivery = {
            **{
                k: result[k]
                for k in (
                    "id",
                    "variant",
                    "output_sha",
                    "official_ok",
                    "protected_ok",
                    "formula",
                    "format",
                    "calibration",
                    "changes",
                    "rules_sha",
                    "body_sha",
                    "script_sha",
                )
            },
            "trial_id": tid,
            "instruction": item.prompt,
            **{k: item.input[k] for k in ("target", "protected", "basis", "input_sha")},
        }
        deliveries.append(delivery)
        trials[key] = ar.Detail(
            trial_id=tid,
            key=key,
            family=item.family,
            variant=variant,
            passed=passed,
            positive=True,
            fields=fields,
            extra=[],
            prompt=item.prompt,
            input=item.input,
            answer=result["output_sha"],
            input_sha=case.input_sha,
            file_sha256=result["output_sha"],
            grader_sha=case.grader,
            trace=fingerprint(delivery),
            ledger="workbook/" + variant,
            usage=None,
            call_numbers=[],
            route=None,
            execution=None,
            delivery=None,
            events=[],
            final_reply=None,
            correction=None,
            assessments=[],
        )
    ar.require(not slots and len({r["calculator"] for r in rows}) == 1, "incomplete_workbooks")
    groups = {v: ar.dimensions([t for t in trials.values() if t.variant == v], 1) for v in plan.ids}
    report = Report(
        run_id=run,
        task_name=ctx["name"],
        stages=("execution", "delivery"),
        businesses=(ctx["business"],),
        variants=plan.ids,
        repeats=1,
        planned=ctx["planned"],
        seal=fingerprint([ctx, job.evidence_sha]),
        complete=True,
        valid=len(trials),
        cases=len(bundle.items),
        model=None,
        limits=ctx["limits"],
        plan_sha={"preview": ctx["plan_sha"]},
        skill_sha={a: ctx["manifest"][f] for a, f in versions.SKILLS.items()},
        totals=None,
        offline={"external_calls": 0, "micro_cny": 0},
        overall=groups,
        by_business={ctx["business"]: groups},
        by_skill={},
        by_scope={},
        assessments={"workbook": {"calculator": rows[0]["calculator"], "deliveries": deliveries}},
        arm_labels={"V1": "原样另存", "V2": "固定解题脚本"},
        framework=ctx["framework"],
        permissions=ctx["permissions"],
        price_micro=None,
    )
    return report, trials, products
