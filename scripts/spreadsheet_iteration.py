"""Offline SpreadsheetBench exercise with synthetic or cached public training inputs."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.benchmark.native_reproduction.__main__ import extract


def run(output: Path, *, target_limit=None, edit_limit=48, public_train=False):
    # A copy-only fixture can use all 30 native turns on each development item.
    # These limits count local simulated requests, including regression.
    if target_limit is None:
        target_limit = 1100 if public_train else 128
    if min(target_limit, edit_limit) < 0:
        raise ValueError("negative request budget")
    _launch(output, str(target_limit), str(edit_limit), "public" if public_train else "synthetic")
    return json.loads((output / "report.json").read_text())


def _launch(output: Path, *args: str):
    output = output.resolve()
    # Upstream resumes a directory on any nonempty results file. Always start fresh.
    output.mkdir(parents=True, exist_ok=False)
    worker = Path(__file__).resolve().parents[1] / "packages/benchmark/spreadsheet_iteration.py"
    with TemporaryDirectory(prefix="loopforge-sheets-") as tmp:
        cwd = extract("skillopt", Path(tmp))
        with (output / "worker.log").open("w") as log:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(worker), str(output), *args],
                check=False,
                cwd=cwd,
                env={"HOME": tmp, "TMPDIR": tmp},
                timeout=600,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        if proc.returncode:
            raise RuntimeError(f"offline worker failed, inspect {output / 'worker.log'}")


def workbook_variants() -> dict[str, str]:
    """Capture the two fixed bodies, including the pinned upstream initial Skill."""
    from packages.benchmark.spreadsheet_examples import workbook_bodies
    from packages.optimizers.skillopt_runtime import DEFAULTS

    config = json.loads(DEFAULTS.read_text())["config"]["tasks"]["spreadsheetbench"]["config"]
    with TemporaryDirectory(prefix="loopforge-sheets-") as tmp:
        return workbook_bodies((extract("skillopt", Path(tmp)) / config["skill_init"]).read_text())


def workbook_catalog() -> list[dict]:
    """Enumerate the trusted training tasks without running a solver or unzipping test files."""
    from packages.benchmark.materials import digest, load
    from packages.benchmark.spreadsheet_delivery import RULES, position
    from packages.benchmark.spreadsheet_examples import EXAMPLES
    from packages.benchmark.spreadsheet_sandbox import UNCHANGED_SCRIPT
    from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE, prepare
    from packages.optimizers.skillopt_runtime import REVISION

    rules = load(RULES)
    if rules.keys() != EXAMPLES.keys():
        raise ValueError("incomplete workbook rules")
    with TemporaryDirectory(prefix="loopforge-sheets-") as tmp:
        data = Path(tmp) / "train"
        items = prepare(DEFAULT_ARCHIVE, extract("skillopt", Path(tmp)), data)
        source = {r["id"]: r for r in items}
        catalog = []
        for uid, (family, protected, _, script) in EXAMPLES.items():
            item = source[uid]
            folder = data / item["spreadsheet_path"]
            (initial,) = folder.glob("*init*.xlsx")
            (gold,) = folder.glob("*golden.xlsx")
            rule = rules[uid]
            catalog.append(
                {
                    "id": uid,
                    "family": family,
                    "instruction": item["instruction"],
                    "basis": rule["basis"],
                    "formula_required": rule["formula_required"],
                    "format_required": bool(rule["format"]),
                    "target": position(item),
                    "protected": protected,
                    "revision": REVISION,
                    "rules_sha": digest(rule),
                    "script_sha": {
                        "V1": digest(UNCHANGED_SCRIPT.encode()),
                        "V2": digest(script.encode()),
                    },
                    "input_sha": digest(initial.read_bytes()),
                    "answer_sha": digest(gold.read_bytes()),
                }
            )
        return catalog


def run_workbooks(output: Path, ids: list[str], *, on_check=None) -> list[dict]:
    """Execute two built-in controls per task and independently check the new artifacts."""
    from packages.benchmark.spreadsheet_delivery import review_workbooks
    from packages.benchmark.spreadsheet_examples import EXAMPLES

    if (
        not ids
        or not isinstance(ids, list)
        or any(not isinstance(k, str) or k not in EXAMPLES for k in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("expected distinct workbook training IDs")
    _launch(output, "workbooks", *ids)
    if on_check:
        on_check()
    return review_workbooks(output, ids)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--public-train",
        action="store_true",
        help="Use pinned, cached Verified 400 train inputs only",
    )
    parser.add_argument("--target-limit", type=int, help="Default: 128 synthetic / 1100 public")
    parser.add_argument("--edit-limit", type=int, default=48)
    args = parser.parse_args()
    study = run(
        args.output,
        target_limit=args.target_limit,
        edit_limit=args.edit_limit,
        public_train=args.public_train,
    )
    print(study["status"], args.output / "report.json")
    if study["status"] != "complete":
        raise SystemExit(1)
