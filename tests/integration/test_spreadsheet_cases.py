"""Filesystem-only checks on synthetic inputs using the pinned SkillOpt evaluator."""

import importlib.util
import json
import re
from datetime import datetime
from itertools import product
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from packages.benchmark import spreadsheet_cases as cases
from packages.optimizers import skillopt_runtime


@pytest.fixture(scope="module")
def evaluator(tmp_path_factory):
    if not skillopt_runtime.ARCHIVE.is_file():
        pytest.skip("requires the pinned SkillOpt source")
    root = tmp_path_factory.mktemp("pinned")
    package = Path(skillopt_runtime.worker_args(root, True)[2])
    path = package / "skillopt/envs/spreadsheetbench/evaluator.py"
    spec = importlib.util.spec_from_file_location("official_sheet_evaluator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_synthetic_pack_has_distinct_families_and_reproducible_workbooks(tmp_path, evaluator):
    copy, root = tmp_path / "repeat", tmp_path / "original"
    pack = cases.build_cases(root)
    assert pack == cases.build_cases(copy)
    assert pack["test"] == []
    seen = set()
    for part, items in pack.items():
        split = root / "regression" if part == "regression" else root / "split" / part
        assert json.loads((split / "items.json").read_text()) == items
        if part == "test":
            continue
        assert len(items) == 2
        for item in items:
            assert item["family"] not in seen
            assert f"[{item['id']}]" in item["instruction"]
            seen.add(item["family"])
            base = Path(item["spreadsheet_path"])
            assert len(list((root / base).glob("*.xlsx"))) == 4
            for index in (1, 2):
                source = base / f"{index}_{item['id']}_input.xlsx"
                gold = base / f"{index}_{item['id']}_answer.xlsx"
                assert (root / source).read_bytes() == (copy / source).read_bytes()
                assert (root / gold).read_bytes() == (copy / gold).read_bytes()
                assert not evaluator.compare_workbooks(
                    root / gold, root / source, item["answer_position"]
                )[0]
                assert evaluator.compare_workbooks(
                    root / gold, root / source, item["protected_position"]
                )[0]


def test_only_trusted_script_variants_are_returned():
    variants = set()
    for tokens in product(("", cases.SUM_RULE), ("", cases.COUNT_RULE), ("", cases.DAMAGE_RULE)):
        rule = "\n".join(tokens)
        program = cases.solver(rule)
        variants.add(program)
        assert cases.solver("untrusted arbitrary content\n" + rule) == program
        assert "INPUT_PATH" in program and "OUTPUT_PATH" in program
        assert "golden" not in program and "answer.xlsx" not in program
        assert all(token not in program for token in ("dev_", "val_", "reg_"))
    assert len(variants) == 8


@pytest.mark.parametrize("address", ["A1", "D1", "D2"])
def test_official_score_and_damage_are_separate(tmp_path, evaluator, address):
    item = cases.build_cases(tmp_path)["train"][0]
    folder = tmp_path / item["spreadsheet_path"]
    source = next(folder.glob("1_*_input.xlsx"))
    gold = next(folder.glob("1_*_answer.xlsx"))
    output = tmp_path / "result.xlsx"

    def review():
        return cases.review_file(item, source, gold, output, evaluator=evaluator)

    assert review()["status"] == "missing"
    output.write_bytes(b"broken")
    assert review()["status"] == "corrupt" and review()["protected_ok"] is None
    wb = load_workbook(gold)
    wb.active[address] = "Changed"
    wb.save(output)
    assert evaluator.compare_workbooks(gold, output, item["answer_position"])[0]
    check = review()
    assert check["status"] == "ok" and check["protected_ok"] is False
    assert check["formula_cache"] == "not_applicable"
    assert len({check["input_sha"], check["answer_sha"], check["output_sha"]}) == 3


def workbook(path, cell, title="Rates"):
    wb = Workbook()
    wb.active.title = title
    wb.active["A1"] = "Do not change"
    wb.active["B1"] = cell
    wb.save(path)
    return path


@pytest.mark.parametrize(
    "expected,actual,ok",
    [
        (None, "", True),
        (None, 0, False),
        (1, True, True),
        (3.124, "3.12", True),
        (3.126, "3.12", False),
        ("Rate", "rate", False),
        (datetime(2024, 1, 2, 5), datetime(2024, 1, 2, 10), True),
        (datetime(2024, 1, 2, 5), datetime(2024, 1, 2, 17), False),
    ],
)
def test_upstream_comparison_semantics(tmp_path, evaluator, expected, actual, ok):
    a = workbook(tmp_path / "expected.xlsx", expected)
    b = workbook(tmp_path / "actual.xlsx", actual)
    assert evaluator.compare_workbooks(a, b, "Rates!B1")[0] is ok
    workbook(b, actual, "Other")
    assert evaluator.compare_workbooks(a, b, "Rates!B1")[0] is False


def test_formula_cache_is_evidence_not_a_recalculation(tmp_path, evaluator):
    source = workbook(tmp_path / "source.xlsx", None)
    gold = workbook(tmp_path / "gold.xlsx", 42)
    raw = workbook(tmp_path / "formula.xlsx", "=1+1")
    item = {"answer_position": "Rates!B1", "protected_position": "Rates!A1"}

    def review(path):
        return cases.review_file(item, source, gold, path, evaluator=evaluator)

    assert review(raw)["formula_cache"] == "missing"
    assert not evaluator.compare_workbooks(gold, raw, "Rates!B1")[0]
    stale = tmp_path / "stale.xlsx"
    with ZipFile(raw) as src, ZipFile(stale, "w") as out:
        for name in src.namelist():
            data = src.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data, changed = re.subn(rb"</f><v(?:\s*/>|></v>)", b"</f><v>42</v>", data)
                assert changed == 1
            out.writestr(name, data)
    assert evaluator.compare_workbooks(gold, stale, "Rates!B1")[0]
    assert review(stale)["formula_cache"] == "unverified"
