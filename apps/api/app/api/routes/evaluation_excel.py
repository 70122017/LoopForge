"""Data-only Excel interchange. No workbook is persisted or evaluated."""

from io import BytesIO
from typing import Literal
from zipfile import ZipFile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from starlette.concurrency import run_in_threadpool

from apps.api.app.business_sheet import ARMS, BASE, RAW, comparison_sheet

router = APIRouter(prefix="/api/evaluations/excel", tags=["evaluation jobs"])
Kind = Literal["dataset", "answers", "review", "replies", "automatic"]
HEADERS = {
    "automatic": BASE[:4] + ["分区", "参考·数量", "参考·状态"],
    "review": BASE + [a + "·" + f for f in ("数量", "状态") for a in ARMS],
    "replies": BASE + RAW,
    "dataset": ["题号", "题族", "题目", "输入 JSON", "参考答案 JSON", "应加载"],
    "answers": ["题号", "组别", "遍次", "答卷"],
}


@router.get("/{kind}")
def template(kind: Kind):
    book = Workbook()
    sheet = book.active
    sheet.append(HEADERS[kind])
    if kind == "automatic":
        sheet.append(
            ["item-01", "到货", "核对到货，返回数量和状态", "应到五箱，实到四箱", "开发", 4, "短少"]
        )
    if kind == "dataset":
        sheet.append(["item-01", "count", "计算总数", '{"甲":2,"乙":3}', '{"总数":5}', "是"])
    if kind == "review":
        sheet.append(
            [
                "item-01",
                "到货",
                "核对到货",
                "应到五箱，实到四箱",
                1,
                4,
                5,
                4,
                "短少",
                "齐全",
                "短少",
            ]
        )
    if kind == "replies":
        sheet.append(
            [
                "item-01",
                "到货",
                "核对到货",
                "应到五箱，实到四箱",
                1,
                '{"数量":4}',
                '{"数量":5}',
                '{"数量":4}',
            ]
        )
    sheet.freeze_panes = "C2" if kind in ("review", "replies") else "A2"
    for cell in sheet[1]:
        sheet.column_dimensions[cell.column_letter].width = 22 if kind == "review" else 36
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="194B62")
    data = BytesIO()
    book.save(data)
    return Response(
        data.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{kind}.xlsx"'},
    )


def read_sheet(raw, kind):
    try:
        with ZipFile(BytesIO(raw)) as z:
            if len(z.infolist()) > 256 or sum(i.file_size for i in z.infolist()) > 16 * 1024**2:
                raise HTTPException(413, "工作簿展开后过大，请使用单表模板")
            for i in z.infolist():
                if i.filename.lower().endswith((".xml", ".rels")):
                    xml = z.read(i).replace(b"\x00", b"").upper()
                    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                        raise HTTPException(422, "仅支持纯数据工作簿")
        book = load_workbook(BytesIO(raw), read_only=True, keep_links=False, data_only=False)
        try:
            if len(book.sheetnames) != 1 or book.active.sheet_state != "visible":
                raise HTTPException(422, "请仅保留一个可见工作表")
            sheet = book.active
            sheet.reset_dimensions()
            if kind in ("review", "replies", "automatic"):
                return comparison_sheet(sheet, automatic=kind == "automatic")
            rows = []
            header = HEADERS[kind]
            for n, row in enumerate(sheet.iter_rows(max_row=4098), 1):
                if not any(c.value is not None for c in row):
                    continue
                if n > 4097:
                    raise HTTPException(422, "超过 4096 行，请拆分文件")
                if any(c.data_type in ("f", "e") for c in row):
                    raise HTTPException(422, f"第 {n} 行包含公式或错误，请粘贴为值")
                cells = ["" if c.value is None else str(c.value) for c in row]
                if n != len(rows) + 1 or len(cells) < len(header) or any(cells[len(header) :]):
                    raise HTTPException(422, f"第 {n} 行有空行或列数不匹配")
                cells = cells[: len(header)]
                if n == 1 and cells != header:
                    raise HTTPException(422, "请按模板填写表头，顺序为" + "、".join(header))
                if any(any(c in v for c in "\t\r\n") for v in cells):
                    raise HTTPException(422, f"第 {n} 行含换行或制表符，请使用单行文本")
                if kind == "dataset" and cells[-1] in ("True", "False"):
                    cells[-1] = cells[-1].lower()
                rows.append("\t".join(cells))
            if len(rows) < 2:
                raise HTTPException(422, "工作簿没有数据行")
            return {"text": "\n".join(rows)}
        finally:
            book.close()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - normalize parser errors from untrusted input
        raise HTTPException(422, "请上传未加密的 .xlsx 工作簿") from None


@router.post("/{kind}")
async def upload(kind: Kind, request: Request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2 * 1024**2:
            raise HTTPException(413, "Excel 文件不能超过 2 MiB")
        raw.extend(chunk)
    return await run_in_threadpool(read_sheet, bytes(raw), kind)
