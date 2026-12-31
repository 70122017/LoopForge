"""Synthetic SpreadsheetBench fixtures and workbook evidence, for offline testing only.

The solver is a finite set of trusted responses. Skill text can select a response
but cannot supply source code. Only SkillOpt's evaluator decides correctness.
"""

import json
import re
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from packages.benchmark.materials import digest

SUM_RULE = "Deduct returned units before pricing."
COUNT_RULE = "Count distinct active references."
DAMAGE_RULE = "Replace the audit label."


def _save(wb, path):
    # openpyxl writes wall-clock modification times into both core.xml and ZIP metadata.
    stream = BytesIO()
    wb.save(stream)
    with ZipFile(stream) as src, ZipFile(path, "x") as out:
        for name in src.namelist():
            data = src.read(name)
            if name == "docProps/core.xml":
                data = re.sub(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", b"2000-01-01T00:00:00Z", data)
            out.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)


def _make_case(folder, item, layout, variant, index):
    """Create the input and populate the reference from known synthetic facts."""
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Entries"
    sheet["A1"] = f"Audit {item['id']}-{index}"
    if layout == "total":
        headers = ["Units", "Returns", "Price"]
        headers = headers[variant:] + headers[:variant]
        sheet.append(headers + (["Amount"] if not variant else []))
        units = 8 + variant + index
        price = 7.25 + variant
        refund = 0 if index == 1 else 3
        # In the maximum task the second line wins only after returns are deducted.
        other_rate = 45 if variant == 2 else 6
        for count, returned, rate in ((units, refund, price), (2, 0, other_rate)):
            row = {"Units": count, "Returns": returned, "Price": rate}
            sheet.append([row[h] for h in headers])
        net = (units - refund) * price
        if variant:
            summary = wb.create_sheet("Summary")
            summary["A2"] = "Subtotal" if variant == 1 else "Largest amount"
            result = net + 12 if variant == 1 else max(net, 90)
    else:
        headers = ["Reference", "Status"] if variant != 1 else ["Status", "Reference"]
        sheet.append(headers)
        for ref, status in (
            ("A", "active"),
            ("B", "active"),
            ("X", "void"),
            ("C" if index == 1 else "A", "active"),
        ):
            row = {"Reference": f"{variant}-{ref}", "Status": status}
            sheet.append([row[h] for h in headers])
        distinct = 3 if index == 1 else 2
        summary = wb.create_sheet("Summary")
        if variant:
            summary["A1"] = "Capacity" if variant == 1 else "Unit fee"
            summary["B1"] = 15 + index
        summary["A2"] = ["Registrations", "Free seats", "Fees due"][variant]
        result = [distinct, 15 + index - distinct, (15 + index) * distinct][variant]

    _save(wb, folder / f"{index}_{item['id']}_input.xlsx")
    if layout == "total" and not variant:
        sheet["D3"], sheet["D4"] = net, 12
    else:
        summary["B2"] = result
    _save(wb, folder / f"{index}_{item['id']}_answer.xlsx")


def build_cases(root: Path) -> dict[str, list[dict]]:
    """Two operations per split, each with an ordinary input and an edge case.

    Regression is separate from the official train/val/test split tree.
    """
    pack = {"train": [], "val": [], "test": [], "regression": []}
    goals = {
        "total": [
            ("line_prices", "Write each line amount in Entries!D3:D4."),
            ("invoice_subtotal", "Write the sum of line amounts in Summary!B2."),
            ("largest_line", "Write the largest line amount in Summary!B2."),
        ],
        "count": [
            ("active_registrations", "Write the registration count in Summary!B2."),
            (
                "unused_capacity",
                "Write remaining capacity in Summary!B2 using capacity in Summary!B1.",
            ),
            (
                "registration_fees",
                "Write total registration fees in Summary!B2 using unit fee in Summary!B1.",
            ),
        ],
    }
    for variant, (part, prefix) in enumerate(
        (("train", "dev"), ("val", "val"), ("regression", "reg"))
    ):
        for layout, tasks in goals.items():
            family, goal = tasks[variant]
            item_id = f"{prefix}_{layout}"
            lines = layout == "total" and not variant
            rule = (
                "Price only the units kept after returns."
                if layout == "total"
                else "Each active reference represents one registration, ignoring duplicates and void entries."
            )
            folder = root / "spreadsheet" / item_id
            folder.mkdir(parents=True)
            item = {
                "id": item_id,
                "family": family,
                "instruction": f"[{item_id}] {rule} {goal} Preserve all other cells.",
                "instruction_type": "Cell-Level Manipulation"
                if lines
                else "Sheet-Level Manipulation",
                "answer_position": "Entries!D3:D4" if lines else "Summary!B2",
                "protected_position": (
                    "Entries!A1:C4,Entries!D1:D2"
                    if lines
                    else "Entries!A1:C4,Summary!A1:B1,Summary!A2"
                    if layout == "total"
                    else "Entries!A1:B6,Summary!A1:B1,Summary!A2"
                ),
                "spreadsheet_path": folder.relative_to(root).as_posix(),
            }
            for index in (1, 2):
                _make_case(folder, item, layout, variant, index)
            pack[part].append(item)
    return write_splits(root, pack)


def write_splits(root: Path, pack: dict[str, list[dict]]):
    """Expose only the train/val/empty-test directories to the upstream loader."""
    for part, items in pack.items():
        folder = root / part if part == "regression" else root / "split" / part
        folder.mkdir(parents=True)
        (folder / "items.json").write_text(json.dumps(items), encoding="utf-8")
    return pack


def solver(skill: str) -> str:
    """Choose one of eight local fixtures using booleans only, never interpolate Skill text."""
    return f"""from openpyxl import load_workbook
wb = load_workbook(INPUT_PATH)
sheet = wb.active
rows = list(sheet.values)
records = [dict(zip(rows[1], row)) for row in rows[2:]]
if 'Price' in rows[1]:
    amounts = [(r['Units'] - (r['Returns'] if {SUM_RULE in skill!r} else 0)) * r['Price'] for r in records]
    if 'Amount' in rows[1]:
        for number, value in enumerate(amounts, 3):
            sheet.cell(number, 4, value)
    else:
        summary = wb['Summary']
        summary['B2'] = sum(amounts) if summary['A2'].value == 'Subtotal' else max(amounts)
else:
    refs = [r['Reference'] for r in records if r['Status'] == 'active']
    count = len(set(refs)) if {COUNT_RULE in skill!r} else len(refs)
    summary = wb['Summary']
    if summary['A2'].value == 'Free seats':
        count = summary['B1'].value - count
    elif summary['A2'].value == 'Fees due':
        count *= summary['B1'].value
    summary['B2'] = count
if {DAMAGE_RULE in skill!r}:
    sheet['A1'] = 'Updated'
wb.save(OUTPUT_PATH)"""


def _formula_cache(output):
    wb = load_workbook(output)
    formulas = [
        (sheet.title, c.coordinate)
        for sheet in wb
        for row in sheet
        for c in row
        if c.data_type == "f"
    ]
    if not formulas:
        return "not_applicable"
    cached = load_workbook(output, data_only=True)
    if any(cached[title][cell].value is None for title, cell in formulas):
        return "missing"
    return "unverified"


def review_file(item, source: Path, gold: Path, output: Path, *, evaluator=None) -> dict:
    """Report protected value changes and formula provenance separately from official grade."""
    if evaluator is None:
        from skillopt.envs.spreadsheetbench import evaluator
    result = {
        "input_sha": digest(source.read_bytes()),
        "answer_sha": digest(gold.read_bytes()),
        "output_sha": None,
        "protected_ok": None,
        "formula_cache": "unknown",
        "status": "missing",
    }
    if not output.is_file() or output.is_symlink():
        return result
    result["output_sha"] = digest(output.read_bytes())
    try:
        formula_cache = _formula_cache(output)
    except (BadZipFile, InvalidFileException, KeyError, ValueError, SyntaxError, OSError):
        # Malformed ZIP, broken XML, inconsistent workbook metadata, etc.
        result["status"] = "corrupt"
        return result
    protected_ok, _ = evaluator.compare_workbooks(source, output, item["protected_position"])
    result.update(status="ok", protected_ok=protected_ok, formula_cache=formula_cache)
    return result
