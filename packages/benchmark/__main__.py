"""CLI for the offline fixed-version benchmark."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from pydantic import ValidationError

from .materials import freeze, load
from .runner import preview, replay, run


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m packages.benchmark")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run")
    start.add_argument("--config", required=True, type=Path)
    start.add_argument("--out", type=Path)
    start.add_argument("--dry-run", action="store_true")
    start.add_argument("--live", action="store_true")
    start.add_argument("--confirm-cost", action="store_true")
    check = commands.add_parser("replay")
    check.add_argument("--run", required=True, type=Path)
    review = commands.add_parser("review", help="Re-score recorded outputs without model calls")
    sources = review.add_mutually_exclusive_group()
    sources.add_argument("--input", type=Path, help="Paired JSON file")
    sources.add_argument("--run", type=Path, help="Verified offline run directory")
    review.add_argument("--pair", choices=["B-A", "C-A", "D-C", "E-D"])
    review.add_argument("--out", required=True, type=Path)
    review.add_argument("--check", action="store_true", help="Exit 3 if a candidate is held")
    review.add_argument("--expect-plan", help="Refuse a changed evaluation plan (SHA-256)")
    args = parser.parse_args(argv)
    try:
        if args.command == "review":
            from .review_io import export

            if args.pair and not args.run:
                parser.error("--pair requires --run")
            if (args.check or args.expect_plan) and not args.input:
                parser.error("--check and --expect-plan require --input")
            reviews = export(
                args.out,
                input_file=args.input,
                run_dir=args.run,
                pair=args.pair or "C-A",
                expected_plan=args.expect_plan,
            )
            print(
                json.dumps(
                    {
                        "report": str(args.out / "index.html"),
                        "external_requests": 0,
                        "decisions": [r["verdict"] for r in reviews],
                        "plan_sha256": [r["plan_sha256"] for r in reviews],
                    },
                    ensure_ascii=False,
                )
            )
            return 3 if args.check and reviews[0]["verdict"] != "review" else 0
        if args.command == "run":
            if args.live or args.confirm_cost or load(args.config).get("mode") == "live":
                print("unavailable: stage 01 has no live adapter", file=sys.stderr)
                return 2
            frozen = freeze(args.config)
            if args.dry_run:
                print(json.dumps(preview(frozen), indent=2))
                return 0
            if not args.out:
                parser.error("run requires --out or --dry-run")
            out = args.out
            result = run(frozen, out)
        else:
            out = args.run
            result = replay(out)
        print(
            json.dumps(
                {
                    **{
                        k: result[k]
                        for k in (
                            "source",
                            "planned",
                            "executed",
                            "simulated_calls",
                            "external_requests",
                        )
                    },
                    "report": str(out / "report.md"),
                    **({"replay_verified": True} if args.command == "replay" else {}),
                },
                indent=2,
            )
        )
        return 0
    except ValidationError as exc:
        fields = [".".join(map(str, e["loc"])) for e in exc.errors(include_input=False)]
        print("Invalid fields:", fields, file=sys.stderr)
    except FileExistsError:
        print("Output already exists. Use a new directory.", file=sys.stderr)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        OverflowError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"Benchmark error ({type(exc).__name__}): {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
