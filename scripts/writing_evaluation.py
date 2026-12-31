"""Run OpenEvals offline with scripted replies on imported writing samples."""

import argparse
import json
from pathlib import Path

from packages.evaluation.skill_bundle import encode, lines, parse
from packages.evaluation.writing import evaluate


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("tasks", "criteria", "output"):
        cli.add_argument("--" + key, type=Path, required=True)
    cli.add_argument("--human", type=Path, help="Published 0–4 scores bound to task and answer")
    cli.add_argument(
        "--individual", type=Path, help="Separate anonymous votes, for dispersion only"
    )
    cli.add_argument("--assessments", type=Path, help="Additional human Assessment JSONL")
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--simulate", action="store_true", help="Constant 3/4 protocol fixture")
    mode.add_argument(
        "--replay", type=Path, help="Exact locally scripted responses from replies.jsonl"
    )
    args = cli.parse_args(argv)
    out = args.output
    if out.exists():
        raise FileExistsError(out)
    report, artifacts = evaluate(
        lines(args.tasks),
        parse(args.criteria.read_text()),
        human=lines(args.human) if args.human else (),
        individual=lines(args.individual) if args.individual else (),
        assessments=lines(args.assessments) if args.assessments else (),
        replies=lines(args.replay) if args.replay else None,
    )
    out.mkdir(parents=True, exist_ok=False)
    scale = {k: report["criteria"][k] for k in ("threshold", "rubrics")}
    (out / "review_scale.json").write_text(encode(scale) + "\n", encoding="utf-8")
    for name, rows in artifacts.items():
        with (out / f"{name}.jsonl").open("x", encoding="utf-8") as stream:
            for row in rows:
                stream.write(encode(row) + "\n")
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    )
    print(out / "report.json")


if __name__ == "__main__":
    main()
