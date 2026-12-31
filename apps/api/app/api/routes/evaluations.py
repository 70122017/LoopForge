"""Read-only history and stateless review of JSON supplied by the user."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import ValidationError

from apps.api.app.api.dependencies import DbSession
from apps.api.app.api.routes.run_review import compare_run
from packages.benchmark.review_io import SIZE, imported
from packages.benchmark.review_sources import TEMPLATE, catalog

router = APIRouter(tags=["evaluations"])


@router.get("/evaluations", include_in_schema=False)
def workspace():
    return RedirectResponse("/#report")


@router.get("/api/runs/{run_id}/candidates/{candidate_id}/review")
def review_candidate(run_id: int, candidate_id: int, db: DbSession, rescore_json: bool = False):
    return compare_run(db, run_id, candidate_id, rescore_json)


@router.get("/api/runs/{run_id}/baseline-review")
def review_baseline(run_id: int, db: DbSession):
    return compare_run(db, run_id)


@router.get("/api/evaluations/template")
def template():
    return FileResponse(TEMPLATE, filename=TEMPLATE.name)


@router.get("/api/evaluations")
def history():
    return catalog()


@router.post("/api/evaluations/review")
async def check(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "仅支持 JSON 文件")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > SIZE:
            raise HTTPException(413, "文件不能超过 2 MiB")
        data.extend(chunk)
    try:
        return imported(bytes(data))
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_context=False)[0]
        path = ".".join(map(str, error["loc"])) or "根节点"
        detail = error["msg"] if error["type"] == "value_error" else "请核对字段、类型和范围"
        raise HTTPException(422, f"{path} · {detail}") from None
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise HTTPException(422, "JSON 无效，请检查重复键、编码和数值范围") from None
