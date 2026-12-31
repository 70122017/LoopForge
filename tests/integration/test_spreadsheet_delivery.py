"""Read-only acceptance of file-level diagnostics on completed public receipts."""

from pathlib import Path

import pytest

from packages.benchmark.materials import digest, load

STUDY = Path(__file__).resolve().parents[2] / "benchmark_runs/spreadsheet-public-p1-02"
historical = pytest.mark.skipif(not STUDY.is_dir(), reason="requires local public P1 receipts")


@historical
def test_formulas_are_distinct_from_the_existing_value_verdict(tmp_path):
    from importlib.util import module_from_spec, spec_from_file_location

    from packages.benchmark.native_reproduction.__main__ import extract
    from packages.benchmark.spreadsheet_cases import review_file

    env = extract("skillopt", tmp_path) / "skillopt/envs/spreadsheetbench"
    spec = spec_from_file_location("grader", env / "evaluator.py")
    evaluator = module_from_spec(spec)
    spec.loader.exec_module(evaluator)
    item = next(r for r in load(STUDY / "data/split/val/items.json") if r["id"] == "31011")
    folder = STUDY / "data" / item["spreadsheet_path"]
    product = STUDY / "direct/2/selection_eval/predictions/31011/1_pred.xlsx"
    source, gold = next(folder.glob("*init.xlsx")), next(folder.glob("*golden.xlsx"))
    assert evaluator.compare_workbooks(gold, product, item["answer_position"])[0]
    assert (
        review_file(item, source, gold, product, evaluator=evaluator)["formula_cache"]
        == "not_applicable"
    )

    from packages.benchmark.spreadsheet_formula import probe

    result = probe(gold, {"product": product}, target={("Sheet1", "R6")}, required=True, changes=[])
    assert result["products"]["product"]["status"] == "fail"
    assert result["products"]["product"]["reason"] == "formula_missing"


@historical
def test_replay_is_separate_and_complete(tmp_path):
    before = {f: digest(f.read_bytes()) for f in STUDY.rglob("*") if f.is_file()}
    from scripts.spreadsheet_delivery import run

    out = tmp_path / "review.json"
    run(STUDY, out)
    assert before == {f: digest(f.read_bytes()) for f in STUDY.rglob("*") if f.is_file()}
    data = load(out)
    rows = data["deliveries"]
    assert len(rows) == len({r["file"] for r in rows}) == 176
    passed = [r for r in rows if r["official_ok"]]
    assert len(passed) == 106
    assert sum(r["formula"]["reason"] == "formula_missing" for r in passed) == 52
    assert (
        sum(
            r["formula"]["reason"] == "not_required" and r["formula"]["reference_cells"] > 0
            for r in passed
        )
        == 30
    )
    assert data["official_passed"]["explicit_format"] == {"pass": 38, "not_applicable": 68}
    assert data["summary"]["explicit_format"] == {"pass": 47, "fail": 15, "not_applicable": 114}
    assert data["summary"]["changed_protected_style"] == 0
    for arm in data["recommended_regression"].values():
        assert arm["files"] == arm["official_passed"] == 4
        assert arm["formula_evidence"] == {"formula_missing": 3, "not_required": 1}
    assert data["references"]["57113"]["format"]["status"] == "fail"
    assert data["references"]["325-44"]["format"]["status"] == "pass"
    with pytest.raises(FileExistsError):
        run(STUDY, out)


@historical
@pytest.mark.parametrize(
    "defect",
    ["duplicate", "missing", "step", "body", "partition", "path", "hash", "frozen", "missing_pair"],
)
def test_corrupt_receipts_do_not_produce_review(tmp_path, defect):
    import json
    from shutil import copytree

    from scripts.spreadsheet_delivery import run

    source = copytree(STUDY, tmp_path / "copy")
    path = source / "direct/trials.jsonl"
    rows = list(map(json.loads, path.read_text().splitlines()))
    if defect == "duplicate":
        rows[-1] = rows[-2]
    elif defect == "missing":
        rows.pop()
    elif defect == "missing_pair":
        lost = rows.pop()
        (source / lost["trace"] / "1_pred.xlsx").unlink()
        report = load(source / "report.json")
        report["arms"]["direct"]["calls"]["target"] -= lost["n_turns"]
        (source / "report.json").write_text(json.dumps(report))
    elif defect == "step":
        rows[4]["step"] = 0
    elif defect == "body":
        rows[4]["body_sha"] = rows[8]["body_sha"]
    elif defect == "partition":
        rows[-1]["partition"] = "development"
    elif defect == "path":
        rows[0]["trace"] = "../direct"
    elif defect == "hash":
        prod = source / rows[0]["trace"] / "1_pred.xlsx"
        prod.write_bytes(prod.read_bytes() + b"!")
    elif defect == "frozen":
        frozen = source / "direct/frozen.json"
        info = load(frozen)
        info["tracks"][0]["decision"] = "reject"
        frozen.write_text(json.dumps(info))
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = tmp_path / "report.json"
    with pytest.raises(ValueError):
        run(source, out)
    assert not out.exists()


def test_no_output_in_receipt_directory(tmp_path):
    from scripts.spreadsheet_delivery import run

    with pytest.raises(ValueError, match="outside"):
        run(tmp_path, tmp_path / "new.json")
    assert not list(tmp_path.iterdir())
