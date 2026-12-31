"""Format evidence remains separate from the upstream workbook value grade."""

from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table

from tests.integration.test_spreadsheet_cases import evaluator  # noqa: F401

RULE = {
    "sheet": "Sheet",
    "range": "B2",
    "font_name": "Courier New",
    "font_size": 9,
    "all_borders": True,
}


def _inspect(paths, *rules):
    from packages.benchmark.spreadsheet_format import inspect_format

    return inspect_format(
        *paths,
        target={("Sheet", "B2")},
        protected={("Sheet", "A1")},
        requirements=list(rules),
    )


def _format(sheet, weight):
    edge = Side(style=weight)
    sheet["B2"].border = Border(left=edge, right=edge, top=edge, bottom=edge)
    sheet["B2"].font = Font(name="Courier New", size=9)


def test_value_match_does_not_mask_missing_format(tmp_path, evaluator):  # noqa: F811
    src, ref, out = (tmp_path / f"{name}.xlsx" for name in ("in", "ref", "out"))
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Header"
    wb.save(src)
    ws["B2"] = 42
    wb.save(out)
    _format(ws, "medium")
    wb.save(ref)
    assert evaluator.compare_workbooks(ref, out, "B2") == (True, "")
    report = _inspect((src, ref, out), RULE)
    assert report["requirements"]["status"] == "fail"
    assert report["requirements"]["failed_cells"] == 1
    _format(ws, "thin")
    wb.save(out)
    report = _inspect((src, ref, out), RULE)
    assert report["requirements"]["status"] == "pass"
    assert report["target"]["changed_cells"] == 1
    assert report["protected"]["changed_cells"] == 0


def test_irrelevant_style_ids_and_no_declared_requirements(tmp_path):
    first, second = tmp_path / "a.xlsx", tmp_path / "b.xlsx"
    for reverse, output in enumerate((first, second)):
        wb = Workbook()
        ws = wb.active
        if reverse:
            ws["F1"].font = Font(name="Other")
        ws["A1"].font = Font(name="Header")
        ws["B2"].font = Font(name="Title")
        wb.save(output)
    r = _inspect((first, first, second))
    assert not r["protected"]["changed_cells"] and not r["target"]["changed_cells"]
    assert r["requirements"]["status"] == "not_applicable"
    assert not r["structure"]["changes"]


def test_header_and_secondary_range(tmp_path):
    src, out = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Original"
    ws["H10"].fill = PatternFill("solid", fgColor="99CC00")
    ws["H12"] = "=1"
    wb.save(src)
    ws["A1"] = "Changed"
    ws["A1"].alignment = Alignment(horizontal="center")
    ws["A1"].number_format = "0.00"
    wb.save(out)
    r = _inspect(
        (src, src, out),
        {"sheet": "Sheet", "range": "A1", "preserve_style": True, "preserve_value": True},
        {"sheet": "Sheet", "range": "H1:H17", "blank": True},
        {"sheet": "Sheet", "range": "H1:H17", "no_fill": True},
    )
    assert r["requirements"]["checked_cells"] == 18
    assert r["requirements"]["failed_cells"] == 3
    assert r["protected"]["counts"] == {"alignment": 1, "number_format": 1}
    assert {i["cell"]: i["fields"] for i in r["requirements"]["examples"]} == {
        "A1": ["alignment", "number_format", "preserve_value"],
        "H10": ["no_fill"],
        "H12": ["blank"],
    }


def test_structure_drift_and_removed_sheet(tmp_path):
    src, out = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Header"
    ws["A2"] = "x"
    wb.save(out)
    ws.add_table(Table(displayName="Options", ref="A1:A2"))
    ws.freeze_panes = "A2"
    ws.row_dimensions[5].height = 19
    ws.column_dimensions["D"].width = 37
    ws.merge_cells("D3:E3")
    ws.conditional_formatting.add("B2", CellIsRule(operator="lessThan", formula=["3"]))
    val = DataValidation(type="list", formula1='"x,y"')
    val.add("A2")
    ws.add_data_validation(val)
    wb.save(src)
    r = _inspect((src, src, out))
    assert r["structure"]["counts"] == dict.fromkeys(
        [
            "freeze_panes",
            "tables",
            "row_dimensions",
            "column_dimensions",
            "merged_cells",
            "conditional_formatting",
            "validations",
        ],
        1,
    )
    assert r["requirements"]["status"] == "not_applicable"
    assert _inspect((src, src, src))["structure"]["changes"] == 0
    ws.title = "Lost"
    wb.save(out)
    r = _inspect((src, src, out), RULE)
    assert r["target"]["counts"] == {"missing_sheet": 1}
    assert r["structure"]["counts"]["missing_sheet"] == 1
    assert r["requirements"]["status"] == "fail"


def test_extended_validation_loss_is_visible_after_openpyxl_discards_it(tmp_path):
    src, out = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    Workbook().save(out)
    ext = b"""<extLst><ext uri="{CCE6A557-97BC-4B89-ADB6-D9C93CAAB3DF}">
    <x14:dataValidations xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"
    xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main" count="1">
    <x14:dataValidation type="list"><x14:formula1><xm:f>"x,y"</xm:f></x14:formula1>
    <xm:sqref>B2</xm:sqref></x14:dataValidation></x14:dataValidations></ext></extLst>"""
    with ZipFile(out) as original, ZipFile(src, "w") as dest:
        for name in original.namelist():
            content = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = content.replace(b"</worksheet>", ext + b"</worksheet>")
            dest.writestr(name, content)
    with pytest.warns(UserWarning, match="Data Validation extension"):
        r = _inspect((src, out, out))
    assert r["structure"]["counts"] == {"extended_validations": 1}


@pytest.mark.parametrize(
    "changed",
    [
        {"range": "A:A"},
        {"range": "B2:A1"},
        {"font_name": None},
        {"font_size": "9"},
        {"all_borders": False},
        {"bordr": True},
    ],
)
def test_bad_policy_is_never_silently_accepted(tmp_path, changed):
    src = tmp_path / "in.xlsx"
    Workbook().save(src)
    with pytest.raises(ValueError):
        _inspect((src, src, src), {**RULE, **changed})


def test_missing_edge_wrong_size_and_case_insensitive_font(tmp_path):
    path = tmp_path / "result.xlsx"
    wb = Workbook()
    ws = wb.active
    s = Side(style="thick")
    ws["B2"].font = Font(name="COURIER NEW", size=10)
    ws["B2"].border = Border(left=s, right=s, top=s, bottom=Side(color="FF0000"))
    wb.save(path)
    result = _inspect((path, path, path), RULE)
    assert result["requirements"]["examples"] == [
        {"sheet": "Sheet", "cell": "B2", "fields": ["border.bottom", "font_size"]}
    ]
    assert not result["target"]["changed_cells"]


def test_default_column_outline_change_is_not_a_width_change(tmp_path):
    original, product = tmp_path / "original.xlsx", tmp_path / "result.xlsx"
    wb = Workbook()
    wb.active.sheet_format.outlineLevelRow = 3
    wb.save(original)
    wb.active.sheet_format.outlineLevelRow = None
    wb.save(product)
    assert _inspect((original, original, product))["structure"]["counts"] == {"outline_metadata": 1}


def test_full_column_and_header_check_beyond_source_bounds(tmp_path):
    src, out = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    wb = Workbook()
    wb.active["A1"] = "Original"
    wb.save(src)
    wb.active["H18"] = "extra"
    wb.active["D1"] = "extra"
    wb.save(out)
    check = _inspect(
        (src, src, out),
        {"sheet": "Sheet", "range": "H:H", "blank": True, "no_fill": True},
        {"sheet": "Sheet", "range": "1:1", "preserve_style": True, "preserve_value": True},
    )
    assert {c["cell"] for c in check["requirements"]["examples"]} == {"H18", "D1"}


def test_array_preservation_compares_formula_text_not_instance(tmp_path):
    from openpyxl.worksheet.formula import ArrayFormula

    rule = {"sheet": "Sheet", "range": "A1", "preserve_value": True}
    src, out = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    wb = Workbook()
    wb.active["A1"] = ArrayFormula("A1", "=B1*2")
    wb.save(src)
    assert _inspect((src, src, src), rule)["requirements"]["status"] == "pass"
    wb.active["A1"] = ArrayFormula("A1", "=B1*3")
    wb.save(out)
    assert _inspect((src, src, out), rule)["requirements"]["status"] == "fail"
