"""Read-only controls on the public train split inside the pinned SkillOpt worker."""

from collections import Counter
from contextlib import closing
from pathlib import Path

from openpyxl import load_workbook

from packages.benchmark.materials import digest
from packages.benchmark.spreadsheet_sandbox import UNCHANGED_SCRIPT


def region(position, first_sheet, evaluator):
    """Resolve the same quoted, explicit or implicit cell ranges used in SkillOpt."""
    cells = set()
    for segment in position.split(","):
        if not segment.strip():
            continue
        sheet, sep, address = segment.partition("!")
        if not sep:
            address = segment
        sheet = sheet.strip().strip("'\"") if sep else first_sheet
        for cell in evaluator._generate_cell_names(address.strip().strip("'\"")):
            cells.add((sheet, cell))
    return cells


def _target_stats(gold, position):
    """Inspect exactly the declared cells. A blank cached formula can be intentional."""
    from skillopt.envs.spreadsheetbench import evaluator

    formulas = empty = blank_cache = errors = 0
    with (
        closing(load_workbook(gold)) as raw,
        closing(load_workbook(gold, data_only=True)) as values,
    ):
        cells = region(position, raw.sheetnames[0], evaluator)
        for sheet, cell in cells:
            formula = raw[sheet][cell].data_type == "f"
            actual = values[sheet][cell]
            blank = actual.value in ("", None)
            empty += blank
            formulas += formula
            blank_cache += formula and blank
            errors += actual.data_type == "e"
    return {
        "target_cells": len(cells),
        "populated_cells": len(cells) - empty,
        "formula_cells": formulas,
        "missing_or_blank_cache_cells": blank_cache,
        "error_cells": errors,
    }


def _control(item, root, output):
    from skillopt.envs.spreadsheetbench import evaluator, executor, rollout

    _, kind, position, _, folder = rollout._task_details(item, str(root))
    row = {
        "id": str(item["id"]),
        "instruction_type": kind,
        "answer_position": position,
        "reference_ok": None,
        "unchanged_ok": None,
    }
    if not any(segment.strip() for segment in position.split(",")):
        return {**row, "issue": "missing_target"}
    if not Path(folder).resolve().is_relative_to(root.resolve()):
        raise ValueError("unexpected spreadsheet root")
    pairs = rollout._find_test_cases(folder)
    if len(pairs) != 1:
        return {**row, "issue": "missing_or_ambiguous_pair"}
    _, source, gold = pairs[0]
    try:
        if output is not None:
            row.update(output=output.name, output_sha=None, exec_ok=False, byte_identical=None)
            ok, _ = executor.run_generated_code(UNCHANGED_SCRIPT, source, str(output))
            if ok and not output.is_symlink() and output.is_file():
                data = output.read_bytes()
                row.update(
                    exec_ok=True,
                    output_sha=digest(data),
                    byte_identical=data == Path(source).read_bytes(),
                )
        check = evaluator.evaluate(gold, gold, kind, position)
        row["reference_ok"] = check["ok"]
        if not check["ok"]:
            return {**row, "issue": "reference_failed"}
        row.update(_target_stats(gold, position))
        if output is not None:
            if not row["exec_ok"]:
                return {**row, "issue": "execution_failed"}
            if not row["byte_identical"]:
                return {**row, "issue": "input_mismatch"}
        control = evaluator.evaluate(
            str(output) if output is not None else source, gold, kind, position
        )
        if not control["ok"] and control["reason"].startswith(("load error:", "file not exist")):
            return {**row, "issue": "input_unreadable"}
        row["unchanged_ok"] = control["ok"]
    except (KeyError, ValueError, IndexError, TypeError, OSError) as exc:
        # Keep errors separate from official negative verdicts, without copying cell values.
        row["issue"] = type(exc).__name__
    return row


def audit(items: list[dict], root: Path, *, control_dir: Path | None = None) -> dict:
    """One input/gold pair per Verified 400 task. Never used for selection or feedback."""
    if control_dir is not None:
        control_dir.mkdir(parents=True, exist_ok=False)
    rows = [
        _control(item, root, control_dir / f"{index:03d}.xlsx" if control_dir else None)
        for index, item in enumerate(items, 1)
    ]
    return {
        "count": len(rows),
        "executed": sum("exec_ok" in r for r in rows),
        "execution_failed": sum(r.get("exec_ok") is False for r in rows),
        "byte_identical": sum(r.get("byte_identical") is True for r in rows),
        "instruction_types": dict(Counter(r["instruction_type"] for r in rows)),
        "reference_passed": sum(r["reference_ok"] is True for r in rows),
        "unchanged_passed": sum(r["unchanged_ok"] is True for r in rows),
        "unchanged_failed": sum(r["unchanged_ok"] is False for r in rows),
        "invalid": sum(r["unchanged_ok"] is None for r in rows),
        "formula_tasks": sum(bool(r.get("formula_cells")) for r in rows),
        "missing_or_blank_cache_tasks": sum(
            bool(r.get("missing_or_blank_cache_cells")) for r in rows
        ),
        "empty_target_tasks": sum(r.get("populated_cells") == 0 for r in rows),
        "error_tasks": sum(bool(r.get("error_cells")) for r in rows),
        "rows": rows,
    }
