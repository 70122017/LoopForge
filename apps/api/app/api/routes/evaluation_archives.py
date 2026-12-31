"""GET-only historical evaluations, independent of the live task and optimization paths."""

from itertools import combinations
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from apps.api.app.api.dependencies import DbSession
from apps.api.app.api.routes.evaluation_reviews import snapshot
from apps.api.app.evaluation_text import TextReport
from apps.api.app.evaluation_workbooks import Report as WorkbookReport
from packages.evaluation import archives as history

router = APIRouter(tags=["evaluation archives"])
BASE = "/api/runs/{run_id}/evaluation"


def archive(run_id: str, db: DbSession) -> history.Archive:
    entry = history.CATALOG.get(run_id)
    if run_id.isascii() and run_id.isdecimal() and len(run_id) <= 18:
        job = store.by_run(db, int(run_id))
        if job:
            try:
                return store.read(db, job)
            except (KeyError, TypeError, ValueError):
                raise HTTPException(
                    409, {"complete": False, "state": job.state, "issue": "report_unavailable"}
                ) from None
    if not entry:
        raise HTTPException(404, "未登记的评测归档")
    try:
        return history.load(entry)
    except history.InvalidArchive as exc:
        reason = str(exc)
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        reason = "invalid_evidence"
    raise HTTPException(409, {"complete": False, "planned": entry.planned, "issue": reason})


Loaded = Annotated[history.Archive, Depends(archive)]


class Page(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[history.Trial]


class Export(BaseModel):
    report: TextReport | WorkbookReport | history.Report
    comparisons: list[history.Comparison]
    trials: list[history.Detail]


def validate(report, business, skill_arm, variant=None):
    for name, value, allowed in (
        ("business", business, report.businesses),
        ("skill_arm", skill_arm, report.skill_arms),
        ("variant", variant, report.variants),
    ):
        if value is not None and value not in allowed:
            raise HTTPException(422, f"该归档不支持指定的 {name}")


@router.get("/api/evaluations/archives")
def archives() -> list[history.Entry]:
    """Registered plans only. Scores are available after receipt verification."""
    return list(history.CATALOG.values())


@router.get(BASE)
def report(data: Loaded, db: DbSession) -> TextReport | WorkbookReport | history.Report:
    info = snapshot(db, data)
    assessments = {**data.report.assessments, "review_snapshot": info}
    if "human" in info:
        assessments["human"] = info["human"]
    return data.report.model_copy(update={"assessments": assessments})


@router.get(BASE + "/workbooks/{trial_id}")
def download_workbook(data: Loaded, trial_id: str, db: DbSession):
    if data.report.source != "workbook" or trial_id not in data.trials:
        raise HTTPException(404, "未找到该题次的交付文件")
    trial = data.trials[trial_id]
    job = store.by_run(db, int(data.report.run_id))
    product = db.get(m.WorkbookDelivery, (job.id, trial_id)) if job else None
    if not product or history.digest(product.content) != trial.file_sha256:
        raise HTTPException(409, "交付文件与原评测回执不一致")
    return Response(
        content=product.content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{trial.key.case}-{trial.variant}.xlsx"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get(BASE + "/comparisons")
def comparisons(
    data: Loaded,
    before: str | None = None,
    after: str | None = None,
    business: str | None = None,
    skill_arm: str | None = None,
    policy: str | None = None,
) -> list[history.Comparison]:
    """Compare variants, or specify a P2 policy to compare C against D inside it."""
    validate(data.report, business, skill_arm, policy)
    if policy and (not data.report.skill_arms or skill_arm):
        raise HTTPException(422, "组内对比需要同时保留 C 和 D")
    choices = data.report.skill_arms if policy else data.report.variants
    if before is None and after is None:
        pairs = combinations(choices, 2)
    elif before in choices and after in choices and before != after:
        pairs = [(before, after)]
    else:
        raise HTTPException(422, "请指定两个不同的有效对照组")
    return [data.compare(a, b, business, skill_arm, policy) for a, b in pairs]


@router.get(BASE + "/trials")
def trials(
    data: Loaded,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    business: str | None = None,
    variant: str | None = None,
    skill_arm: str | None = None,
    case: str | None = None,
    repeat: int | None = Query(None, ge=1),
    passed: bool | None = None,
    positive: bool | None = None,
    route: str | None = None,
    delivery: str | None = None,
) -> Page:
    validate(data.report, business, skill_arm, variant)
    selected = [
        t
        for t in data.trials.values()
        if (business is None or business == t.key.business)
        and (case is None or case == t.key.case)
        and (repeat is None or repeat == t.key.repeat)
        and (variant is None or variant == t.variant)
        and (skill_arm is None or skill_arm == t.key.candidate)
        and (passed is None or passed == t.passed)
        and (positive is None or positive == t.positive)
        and (route is None or (t.route and route == t.route["outcome"]))
        and (delivery is None or (t.delivery and delivery == t.delivery["status"]))
    ]
    return Page(
        total=len(selected), offset=offset, limit=limit, items=selected[offset : offset + limit]
    )


@router.get(BASE + "/trials/{trial_id}")
def trial(data: Loaded, trial_id: str) -> history.Detail:
    if trial_id not in data.trials:
        raise HTTPException(404, "该归档中无此题次")
    return data.trials[trial_id]


@router.get(BASE + "/export")
def export(data: Loaded, response: Response, db: DbSession, reviews: bool = False) -> Export:
    # Existing imports verify the original frozen export byte for byte.
    response.headers["X-Review-Snapshot"] = "summary" if reviews else "not_included"
    response.headers["Content-Disposition"] = f'attachment; filename="{data.report.run_id}.json"'
    return Export(
        report=report(data, db) if reviews or not data.report.run_id.isdecimal() else data.report,
        comparisons=comparisons(data),
        trials=list(data.trials.values()),
    )


@router.get(BASE + "/selection")
def selection(
    data: Loaded,
    response: Response,
    before: str,
    after: str,
    business: str | None = None,
    skill_arm: str | None = None,
    policy: str | None = None,
    flag: str = Query("", pattern="^(fix|harm|field)?$"),
):
    """Export exactly the pair population, including unchanged cases. Flag is a display filter."""
    pair = comparisons(data, before, after, business, skill_arm, policy)[0]
    selected = [
        row
        for row in data.trials.values()
        if (business is None or row.key.business == business)
        and (skill_arm is None or row.key.candidate == skill_arm)
        and (
            (row.variant == policy and row.key.candidate in (before, after))
            if policy
            else row.variant in (before, after)
        )
    ]
    if len(selected) != 2 * pair.metrics["comparable"]:
        raise HTTPException(409, "配对范围与回执不符")
    report = data.report
    response.headers["Content-Disposition"] = f'attachment; filename="{report.run_id}-pair.json"'
    return {
        "schema_version": "evaluation.pair.v1",
        "run_id": report.run_id,
        "seal": report.seal,
        "source": report.source,
        "model": report.model,
        "repeats": report.repeats,
        "comparison": pair,
        "flag": flag,
        "trials": selected,
    }
