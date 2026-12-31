"""Run both controls through the checked-out evaluator without exposing private cases."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook

from packages.benchmark.materials import digest
from packages.benchmark.native_reproduction.__main__ import extract
from packages.optimizers.skillopt_runtime import ARCHIVE

pytestmark = pytest.mark.skipif(not ARCHIVE.is_file(), reason="requires pinned SkillOpt source")


def _create(root, uid, position, answer):
    folder = root / "spreadsheet" / uid
    folder.mkdir(parents=True)
    for suffix, value in (("init", 7), ("golden", answer)):
        wb = Workbook()
        wb.active["A1"] = "unchanged"
        target = wb.create_sheet("Summary")
        target["A1"] = value
        wb.save(folder / f"1_{uid}_{suffix}.xlsx")
    return {
        "id": uid,
        "instruction": "offline task",
        "instruction_type": "Cell-Level Manipulation",
        "answer_position": position,
        "answer_sheet": "Summary",
    }


def test_public_controls_do_not_count_broken_evidence_as_wrong_answers(tmp_path):
    items = [
        _create(tmp_path, "1", "A1", 8),
        _create(tmp_path, "2", "'Summary'!A1", 7),
        _create(tmp_path, "3", "A1", "=SUM(4,4)"),
        _create(tmp_path, "4", "", 42),
        _create(tmp_path, "5", "B1:C2", None),
        _create(tmp_path, "6", "Unknown!A1", 8),
        _create(tmp_path, "7", "A1", 8),
        _create(tmp_path, "8", "A1", 8),
        {**_create(tmp_path, "9", "A1,B1", 8), "answer_sheet": ""},
    ]
    (tmp_path / "spreadsheet/7/1_7_init.xlsx").write_bytes(b"broken")
    (tmp_path / "spreadsheet/8/1_8_golden.xlsx").unlink()
    checkout = extract("skillopt", tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            """
import json, sys
from pathlib import Path
sys.path[:0] = [str(Path.cwd()), sys.argv[1]]
from unittest.mock import patch
from packages.benchmark.spreadsheet_audit import audit
from packages.benchmark.spreadsheet_sandbox import install
from skillopt.envs.spreadsheetbench import executor
install()
items, root = json.load(sys.stdin), Path(sys.argv[2])
base = audit(items, root)
control = audit(items[:2],root,control_dir=root/"predictions")
with patch.object(executor,"run_generated_code",return_value=(False,"timeout")):
    failure = audit(items[:1],root,control_dir=root/"failed")
def mismatched(code, source, destination):
    Path(destination).write_bytes(b"mismatch")
    return True, ""
with patch.object(executor,"run_generated_code",side_effect=mismatched):
    changed = audit(items[:1],root,control_dir=root/"changed")
print(json.dumps([base,control,failure,changed]))
""",
            str(Path(__file__).resolve().parents[2]),
            str(tmp_path),
        ],
        cwd=checkout,
        input=json.dumps(items),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    result, control, failure, changed = json.loads(proc.stdout)
    assert control["executed"] == control["count"] == control["byte_identical"] == 2
    assert control["unchanged_passed"] == control["unchanged_failed"] == 1
    for row in control["rows"]:
        source = tmp_path / "spreadsheet" / row["id"] / f"1_{row['id']}_init.xlsx"
        assert row["output_sha"] == digest(source.read_bytes())
        assert (tmp_path / "predictions" / row["output"]).read_bytes() == source.read_bytes()
    assert failure["execution_failed"] == failure["invalid"] == 1
    assert failure["rows"][0]["unchanged_ok"] is None
    assert changed["rows"][0]["byte_identical"] is False
    assert changed["rows"][0]["unchanged_ok"] is None
    assert result["executed"] == 0
    assert result["count"] == 9
    assert result["reference_passed"] == 6
    assert result["unchanged_passed"] == 3
    assert result["unchanged_failed"] == 2
    assert result["invalid"] == 4
    assert result["formula_tasks"] == result["missing_or_blank_cache_tasks"] == 1
    assert result["empty_target_tasks"] == 2
    rows = result["rows"]
    assert rows[0]["answer_position"] == "Summary!A1" and rows[0]["unchanged_ok"] is False
    assert rows[1]["unchanged_ok"] is True
    assert rows[2]["missing_or_blank_cache_cells"] == 1
    assert rows[3]["reference_ok"] is None
    assert rows[4]["target_cells"] == 4
    assert rows[5]["reference_ok"] is False
    assert rows[6]["reference_ok"] is True
    assert rows[7]["reference_ok"] is None
    assert rows[8]["unchanged_ok"] is True and rows[8]["target_cells"] == 2
    assert all(rows[i]["unchanged_ok"] is None for i in (3, 5, 6, 7))
    assert str(tmp_path) not in proc.stdout and "gt=" not in proc.stdout
