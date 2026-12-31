"""Trusted target replies for twelve published training tasks.

Each reply operates on just its input workbook and implements the requested
values. This exercises the benchmark's value grader, not formula authorship.
No user text, workbook values, or model responses are interpolated into code.
"""

RULE_A = "Handle multiple matches, repeats and fallbacks."
RULE_B = "Check interval endpoints and filtering conditions."


def workbook_bodies(seed: str) -> dict[str, str]:
    return {"V1": seed, "V2": f"{seed}\n{RULE_A} {RULE_B}"}


def _script(body: str) -> str:
    return f"""from openpyxl import load_workbook
wb = load_workbook(INPUT_PATH)
ws = wb.worksheets[0]
{body.strip()}
wb.save(OUTPUT_PATH)"""


# Topic, protected source cells, rule used by the replay, fixed target reply.
EXAMPLES: dict[str, tuple[str, str, str, str]] = {
    "57113": (
        "hashtag_expansion",
        "Sheet1!A1:C1,Sheet1!A2:A3",
        RULE_A,
        _script(r"""
import re
for row in range(2, ws.max_row + 1):
    tags = re.findall(r'#(\w+)', ws.cell(row, 1).value or '')
    for col in range(2, max(ws.max_column, len(tags) + 1) + 1):
        ws.cell(row, col).value = tags[col - 2] if col - 2 < len(tags) else None
"""),
    ),
    "30930": (
        "positive_counts_between_markers",
        "Sheet1!A1:B66",
        RULE_A,
        _script("""
count = 0
for row in range(2, ws.max_row + 1):
    marker = ws.cell(row, 2).value == 1
    ws.cell(row, 3).value = count if marker else None
    if marker:
        count = 0
    elif (ws.cell(row, 1).value or 0) > 0:
        count += 1
"""),
    ),
    "43589": (
        "inclusive_date_text",
        "Sheet1!A1:B1,Sheet1!A2",
        RULE_B,
        _script("""
start, end = map(int, ws['A2'].value.lower().split('to'))
ws['B2'] = end - start + 1
"""),
    ),
    "379-36": (
        "tax_payee_reclassification",
        "Sheet1!A1:D17,Sheet1!F1:F17",
        RULE_B,
        _script("""
from openpyxl.styles import PatternFill
for row in range(2, ws.max_row + 1):
    label = ws.cell(row, 5)
    if 'Georgia Its Tax' in (label.value or ''):
        whole = float(ws.cell(row, 6).value).is_integer()
        label.value = 'Georgia WH Tax' if whole else 'Georgia Sales Tax'
    ws.cell(row, 8).value = None
    ws.cell(row, 8).fill = PatternFill()
"""),
    ),
    # The final examples specify sorted group names, unlike the earlier "BOTH" wording.
    "48745": (
        "delimited_group_lookup",
        "Sheet1!C5:C10,Sheet1!G4:H10",
        RULE_A,
        _script("""
lookup = dict(ws.iter_rows(min_row=5, min_col=7, max_col=8, values_only=True))
for row in range(5, ws.max_row + 1):
    codes = (ws.cell(row, 3).value or '').split(';')
    groups = sorted({lookup[c.strip()] for c in codes if c.strip() in lookup})
    ws.cell(row, 4).value = ', '.join(groups) or None
"""),
    ),
    "58499": (
        "unchecked_branches",
        "Sheet1!A1:I7",
        RULE_A,
        _script("""
branches = [b for b, *_, checked in ws.iter_rows(min_row=2, max_row=7, values_only=True)
            if b and not checked]
for row, name in enumerate(branches, 13):
    ws.cell(row, 1).value = name
"""),
    ),
    "31011": (
        "date_time_window_sum",
        "Sheet1!A1:M20,Sheet1!P6:Q6,Sheet1!R3:R4",
        RULE_B,
        _script("""
ws['R6'] = sum(ws.cell(i, j).value or 0
               for i in range(2, ws.max_row + 1)
               if ws.cell(i, 1).value is not None
               if ws['P6'].value <= ws.cell(i, 1).value <= ws['Q6'].value
               for j in range(2, 14)
               if ws['R3'].value <= ws.cell(1, j).value <= ws['R4'].value)
"""),
    ),
    "39903": (
        "non_pallet_bin_count",
        "SKUs as Bins!A1:B6",
        RULE_B,
        _script("""
from openpyxl.styles import Border, Font, Side
edge = Side(style='thin')
for row in range(2, 7):
    names = {s.partition(':')[0].strip() for s in ws.cell(row, 2).value.split(',')}
    out = ws.cell(row, 3)
    out.value = sum(1 for name in names if name and not name.startswith(('X', 'Z')))
    out.font = Font(name='Courier New', size=9)
    out.border = Border(left=edge, right=edge, top=edge, bottom=edge)
"""),
    ),
    "3413": (
        "department_sum_fallback",
        "Sheet1!A1:F7",
        RULE_A,
        _script("""
data = list(ws.iter_rows(min_row=3, max_col=3, values_only=True))
for row in range(3, 7):
    dept = ws.cell(row, 5).value
    unit = ws.cell(row, 6).value
    matches = [v for d, u, v in data if d == dept and u == unit]
    ws.cell(row, 7).value = sum(matches or [v for d, u, v in data if d == dept])
"""),
    ),
    "325-44": (
        "filter_cross_product",
        "Input!A1:D4",
        RULE_A,
        _script(r"""
import re
from itertools import product
out = wb['Output']
keys = [c.value for c in out[1][3:]]
row = 2
for identifier, name, status, expr in wb['Input'].iter_rows(min_row=2, values_only=True):
    options = {}
    for key, value, numbers in re.findall(r'"(\w+)"\s*(?:=\s*"([^"]+)"|IN LIST ([\d, ]+))', expr):
        options[key] = [value] if value else [int(n) for n in numbers.split(',')]
    for fields in product(*(options.get(k, [None]) for k in keys)):
        for col, value in enumerate((identifier, name, status, *fields), 1):
            out.cell(row, col).value = value
        row += 1
"""),
    ),
    "40892": (
        "approved_color_filter",
        "Sheet1!A1:A17,Sheet1!D1:D17",
        RULE_B,
        _script(r"""
import re
colors = {cell.value.casefold(): cell.value for cell in ws['D'][2:] if cell.value}
for row in range(2, ws.max_row + 1):
    words = re.findall(r'\w+', (ws.cell(row, 1).value or '').casefold())
    ws.cell(row, 2).value = next((colors[w] for w in words if w in colors), None)
"""),
    ),
    "42354": (
        "first_available_value",
        "Query!A1:C8",
        RULE_B,
        _script("""
for row, values in enumerate(ws.iter_rows(min_row=2, max_col=3, values_only=True), 2):
    ws.cell(row, 4).value = next((v for v in values if v != '#N/A'), None)
"""),
    ),
}
