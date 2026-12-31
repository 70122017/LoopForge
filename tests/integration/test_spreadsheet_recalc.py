"""Ensure recalculation actually evaluates formulas on disposable copies."""

import shutil
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook


def _fixture(path, formula="=A1*2", *, stale=False):
    with closing(Workbook()) as book:
        book.active["A1"] = 3
        book.active["B1"] = formula
        book.calculation.calcMode = "manual"
        book.save(path)
    if stale:
        with ZipFile(path) as z:
            parts = {name: z.read(name) for name in z.namelist()}
        with ZipFile(path, "w") as z:
            for name, data in parts.items():
                if name == "xl/worksheets/sheet1.xml":
                    root = ET.fromstring(data)
                    root.find(".//{*}c[@r='B1']/{*}v").text = "999"
                    data = ET.tostring(root)
                z.writestr(name, data)
    return path


def _value(path, *, cached=True):
    with closing(load_workbook(path, data_only=cached)) as book:
        return book.active["B1"].value


@pytest.mark.skipif(not shutil.which("soffice"), reason="local LibreOffice required")
def test_recalc_stale_empty_and_perturbed_copies(tmp_path):
    stale = _fixture(tmp_path / "stale.xlsx", stale=True)
    empty = _fixture(tmp_path / "empty.xlsx")
    originals = [p.read_bytes() for p in (stale, empty)]
    assert _value(stale) == 999 and _value(empty) is None
    from packages.benchmark.spreadsheet_recalc import recalculate

    results = recalculate(
        {"old": stale, "empty": empty, "changed": stale},
        tmp_path / "output",
        changes={"changed": [{"sheet": "Sheet", "cell": "A1", "value": 7}]},
    )
    for name, expected in (("old", 6), ("empty", 6), ("changed", 14)):
        assert results[name]["status"] == "ok", results[name]
        output = Path(results[name]["path"])
        assert _value(output) == expected
        assert _value(output, cached=False) == "=A1*2"
    assert originals == [p.read_bytes() for p in (stale, empty)]


def test_external_links_macro_and_invalid_probes_never_reach_calc(tmp_path, monkeypatch):
    from packages.benchmark import spreadsheet_recalc as calc

    monkeypatch.setattr(calc.shutil, "which", lambda name: "dummy")
    monkeypatch.setattr(calc, "_convert", lambda *args: pytest.fail("unexpected engine call"))
    macro = _fixture(tmp_path / "macro.xlsx")
    with ZipFile(macro, "a") as z:
        z.writestr("xl/vbaProject.bin", b"fake")
    linked = _fixture(tmp_path / "linked.xlsx")
    with ZipFile(linked, "a") as z:
        z.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            b'<Relationships><Relationship TargetMode="External"/></Relationships>',
        )
    web = _fixture(tmp_path / "web.xlsx", "=WEBSERVICE(A1)")
    normal = _fixture(tmp_path / "normal.xlsx")
    inputs = {
        "invalid": tmp_path / "nonexistent.xlsx",
        "macro": macro,
        "web": web,
        "linked": linked,
        "replace": normal,
        "insert": normal,
    }
    changes = {
        "replace": [{"sheet": "Sheet", "cell": "B1", "value": 9}],
        "insert": [{"sheet": "Sheet", "cell": "A1", "value": "=B1"}],
    }
    result = calc.recalculate(inputs, tmp_path / "work", changes=changes)
    assert set(inputs) == set(result)
    assert all(r["status"] == "unverified" for r in result.values())
    assert {k: r["reason"] for k, r in result.items()} == {
        "invalid": "unreadable_workbook_or_edit",
        "macro": "active_or_external_content",
        "web": "active_or_external_content",
        "linked": "active_or_external_content",
        "replace": "invalid_input_change",
        "insert": "invalid_input_change",
    }


@pytest.mark.parametrize(
    "failure",
    [
        "engine_missing",
        "engine_timeout",
        "engine_failed",
        "engine_probe_failed",
        "output_unavailable",
    ],
)
def test_engine_failures_cannot_reuse_previous_file(tmp_path, monkeypatch, failure):
    from packages.benchmark import spreadsheet_recalc as calc

    source = _fixture(tmp_path / "original.xlsx")
    previous = _fixture(tmp_path / "calc-0.xlsx", stale=True)
    monkeypatch.setattr(
        calc.shutil, "which", lambda name: None if failure == "engine_missing" else "soffice"
    )
    monkeypatch.setenv("LOOPFORGE_TEST_SECRET", "example")

    def simulate(command, *, env, timeout, **kwargs):
        assert "LOOPFORGE_TEST_SECRET" not in env
        assert "-env:UserInstallation=" in command[1]
        if failure == "engine_timeout":
            raise calc.subprocess.TimeoutExpired("soffice", timeout)
        if failure == "output_unavailable":
            dest = Path(command[command.index("--outdir") + 1])
            with closing(Workbook()) as wb:
                wb.active["B1"] = 8
                wb.save(dest / "probe.xlsx")
        return calc.subprocess.CompletedProcess(command, int(failure == "engine_failed"))

    monkeypatch.setattr(calc.subprocess, "run", simulate)
    assert calc.recalculate({"original": source}, tmp_path) == {
        "original": {"status": "unverified", "reason": failure}
    }
    assert _value(previous) == 999
