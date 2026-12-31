"""Reproducible wiring check. Both local simulators are deliberately scripted."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from packages.evaluation.graders import Grader
from packages.optimizers.gepa_skill import Example, run_offline

SKILL = """---
name: warehouse-locator
description: Normalize a warehouse location.
---
# Location
Split area:bin at the colon. Return only a JSON object with string fields area and bin."""
AREA = "Uppercase the area."
BIN = "Left-pad the bin to three digits with zeros."


def examples():
    # Explicit fixtures independent of the answer simulator.
    rows = (
        ("a:105", "A", "105"),
        ("b:320", "B", "320"),
        ("c:408", "C", "408"),
        ("D:5", "D", "005"),
        ("E:12", "E", "012"),
        ("F:8", "F", "008"),
        ("g:707", "G", "707"),
        ("H:32", "H", "032"),
    )
    return [
        Example(
            f"case-{i}",
            f"warehouse-{area}",
            "development" if i < 6 else "validation",
            question,
            json.dumps({"area": area, "bin": number}),
        )
        for i, (question, area, number) in enumerate(rows)
    ]


def answer(skill, question):
    area, number = question.split(":")
    if AREA in skill:
        area = area.upper()
    if BIN in skill:
        number = number.zfill(3)
    return json.dumps({"area": area, "bin": number})


def scripted_writer():
    calls = 0

    def rewrite(prompt):
        nonlocal calls
        calls += 1
        if AREA not in prompt and BIN not in prompt:
            return SKILL + "\n" + (AREA if calls == 1 else BIN)
        existing, missing = (AREA, BIN) if AREA in prompt else (BIN, AREA)
        separator = "\n" if calls % 2 else "\n## Normalize before writing JSON\n"
        return SKILL + "\n" + existing + separator + missing

    return rewrite


def simulate(width):
    return run_offline(
        business="warehouse",
        skill=SKILL,
        examples=examples(),
        grader=Grader(kind="json"),
        answer=answer,
        rewrite=scripted_writer(),
        width=width,
        rounds=2,
        max_targets=46,
        max_rewrites=4,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write full offline receipts to a new file")
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        results = {str(w): simulate(w).report() for w in (1, 2)}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False)
            f.write("\n")
    print(
        json.dumps(
            {
                w: {k: r[k] for k in ("mode", "stop", "calls", "pool", "best_id")}
                for w, r in results.items()
            }
        )
    )


if __name__ == "__main__":
    main()
