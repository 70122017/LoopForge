"""Audit a frozen public SpreadsheetBench run without training or changing its scores."""

import argparse
import json
from pathlib import Path

from packages.benchmark.spreadsheet_delivery import RULES, review


def run(study: Path, output: Path, *, requirements: Path = RULES):
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    if output.resolve().is_relative_to(study.resolve()):
        raise ValueError("write the independent report outside the study")
    result = review(study, requirements)
    data = json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        stream.write(data + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--requirements", default=RULES, type=Path)
    args = parser.parse_args()
    result = run(args.study, args.output, requirements=args.requirements)
    print(json.dumps(result["summary"], ensure_ascii=False))
