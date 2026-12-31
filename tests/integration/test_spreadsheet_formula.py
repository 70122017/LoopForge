"""Independent proofs of recomputation and false-positive guards."""

import shutil
from contextlib import closing

import pytest
from openpyxl import Workbook, load_workbook

from packages.benchmark.spreadsheet_formula import probe
from packages.benchmark.spreadsheet_recalc import recalculate
from tests.integration.test_spreadsheet_recalc import _fixture

engine = pytest.mark.skipif(not shutil.which("soffice"), reason="local LibreOffice required")
CHANGE = [{"sheet": "Sheet", "cell": "A1", "value": 7}]
TARGET = {("Sheet", "B1")}


@engine
def test_equal_value_and_formula_presence_are_insufficient(tmp_path):
    src = _fixture(tmp_path / "good.xlsx")
    reference = recalculate({"ref": src}, tmp_path / "ref")["ref"]["path"]
    products = {
        "different": _fixture(tmp_path / "alternate.xlsx", "=A1+A1"),
        "constant": _fixture(tmp_path / "constant.xlsx", "=6"),
        "pseudo": _fixture(tmp_path / "pseudo.xlsx", "=A1*0+6"),
        "hardcoded": _fixture(tmp_path / "hardcoded.xlsx", 6),
        "error": _fixture(tmp_path / "error.xlsx", "=A1/0"),
        "stale": _fixture(tmp_path / "stale.xlsx", stale=True),
    }
    originals = {name: f.read_bytes() for name, f in products.items()}
    review = probe(reference, products, target=TARGET, required=True, changes=CHANGE)
    assert originals == {name: f.read_bytes() for name, f in products.items()}
    assert review["reference"]["status"] == "verified"
    outputs = review["products"]
    assert outputs["different"]["status"] == "pass"
    assert outputs["stale"]["status"] == "pass"
    assert outputs["stale"]["probe"]["cache_differences"] == ["Sheet!B1"]
    assert outputs["hardcoded"]["reason"] == "formula_missing"
    for name in ("constant", "pseudo"):
        assert outputs[name]["reason"] == "probe_mismatch"
        assert outputs[name]["probe"]["baseline_mismatch"] == []
        assert outputs[name]["probe"]["probe_mismatch"] == ["Sheet!B1"]
    assert outputs["error"]["status"] == "unverified"
    assert outputs["error"]["reason"] == "target_error"


@engine
def test_inconclusive_reference_and_partial_formula_never_certified(tmp_path):
    src = _fixture(tmp_path / "source.xlsx")
    with closing(load_workbook(src)) as book:
        book.active["C1"] = "=3+3"
        book.active["A2"] = 2
        book.save(src)
        book.active["C1"] = 6
        product = tmp_path / "partial.xlsx"
        book.save(product)
    ref = recalculate({"ref": src}, tmp_path / "ref")["ref"]["path"]
    target = TARGET | {("Sheet", "C1")}
    p = probe(ref, {"out": product}, target=target, changes=CHANGE, required=True)
    assert p["products"]["out"]["reason"] == "partial_formula_coverage"
    assert p["products"]["out"]["status"] == "unverified"
    p = probe(
        ref, {"out": product}, target=target, changes=[dict(CHANGE[0], cell="A2")], required=True
    )
    assert p["reference"]["reason"] == "reference_unchanged"
    assert p["products"]["out"]["status"] == "unverified"
    p = probe(
        _fixture(tmp_path / "bad-ref.xlsx", stale=True),
        {"out": product},
        target=TARGET,
        changes=CHANGE,
        required=True,
    )
    assert p["reference"]["reason"] == "reference_cache_mismatch"
    assert p["products"]["out"]["status"] == "unverified"


def test_offline_with_no_engine_checks_presence_only(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    ref = _fixture(tmp_path / "original.xlsx")
    output = _fixture(tmp_path / "const.xlsx", 6)
    r = probe(ref, {"live": ref, "static": output}, target=TARGET, required=True, changes=CHANGE)
    assert r["reference"] == {"status": "unverified", "reason": "engine_missing"}
    assert r["products"]["live"]["status"] == "unverified"
    assert r["products"]["static"]["reason"] == "formula_missing"
    r = probe(ref, {"static": output}, target=TARGET, required=False, changes=CHANGE)
    assert r["products"]["static"]["status"] == "not_applicable"


def test_reject_bad_edits_and_unknown_baseline(tmp_path):
    ref = _fixture(tmp_path / "ref.xlsx")
    for changes in (CHANGE * 2, [dict(CHANGE[0], cell="B1")], [dict(CHANGE[0], value=3)]):
        with pytest.raises(ValueError):
            probe(ref, {}, target=TARGET, required=True, changes=changes)
    with closing(Workbook()) as empty:
        empty.active.title = "Other"
        out = tmp_path / "missing.xlsx"
        empty.save(out)
    result = probe(ref, {"bad": out}, target=TARGET, required=True, changes=[])
    assert result["products"]["bad"]["reason"] == "missing_sheet"
