"""A frozen FinQA train-only, numeric-answer pilot. Preview by default. No tools or retries."""

import argparse
import ast
import json
import math
import operator
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter

import httpx

from .materials import canonical, digest, load, unique_object
from .minutes_pilot import ENDPOINT, EXAMPLES, MODEL, PRICES, ROOT, credentials, estimate

TRAIN = ROOT / "benchmark_runs/finqa-train-v1.json"
TRAIN_SHA = "49f237eb9779b569473b26b08048867d04635a7cc39ad6a7a5664c55bb428db6"
PICKS = EXAMPLES / "finqa_pilot.json"
PICKS_SHA = "977997e5335fb0c9da4f46ff56766803801d640732ccdeb24672168e73a47bfc"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-18/finqa-baseline.json"
CAP = 30
OUTPUT = 192
RULE = (
    "Answer the question using the supplied financial report. Return only a JSON object "
    'with "expression" (a short arithmetic expression using numbers and + - * / parentheses) '
    'and "answer" (a JSON number). Use the requested units or the source units if unspecified. '
    "Express percentages and rates as decimals (12.5% = 0.125). Keep at least five decimal "
    "places when rounding non-integer answers."
)
OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def arithmetic(text):
    """Calculate a small numeric expression locally, without executing generated code."""
    if not isinstance(text, str) or not re.fullmatch(r"[0-9. ()+*/-]{1,180}", text):
        raise ValueError("Not arithmetic")

    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            return OPS[type(node.op)](visit(node.left), visit(node.right))
        raise ValueError("Unsupported operation")

    return visit(ast.parse(text.strip(), mode="eval").body)


def verify(pick, record):
    qa = record["qa"]
    value = arithmetic(pick["formula"])
    label = qa["answer"].replace(",", "").strip()
    rounded = Decimal(label.rstrip("%"))
    displayed = value * 100 if label.endswith("%") else value
    if (
        abs(value - Decimal(str(qa["exe_ans"]))) > Decimal("0.0000051")
        or abs(displayed - rounded) > Decimal(10) ** rounded.as_tuple().exponent / 2
        or pick["steps"] != qa["program"].count("(")
        or pick["source"] != "+".join(sorted({k.split("_")[0] for k in qa["gold_inds"]}))
    ):
        raise ValueError("Inconsistent reference: " + pick["id"])
    return float(value)


def body(record):
    public = {k: record[k] for k in ("pre_text", "table", "post_text")}
    public["question"] = record["qa"]["question"]
    return {
        "model": MODEL,
        "temperature": 0,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "max_tokens": OUTPUT,
        "messages": [
            {"role": "system", "content": RULE},
            {
                "role": "user",
                "content": json.dumps(public, ensure_ascii=False, separators=(",", ":")),
            },
        ],
    }


def prepare():
    if digest(PICKS.read_bytes()) != PICKS_SHA or digest(TRAIN.read_bytes()) != TRAIN_SHA:
        raise ValueError("FinQA train file or case list changed")
    picks = load(PICKS)
    if len(picks) != CAP or len({p["id"].split("/page_")[0] for p in picks}) != CAP:
        raise ValueError("Expected 30 independent reports")
    ids = {p["id"] for p in picks}
    records = {x["id"]: x for x in json.loads(TRAIN.read_bytes()) if x["id"] in ids}
    jobs = []
    for p in picks:
        record = records[p["id"]]
        expected = verify(p, record)
        request = body(record)
        if len(canonical(request).encode()) > 7000:
            raise ValueError("Input too long")
        jobs.append(({**p, "expected": expected}, request))
    return jobs


def matches(value, expected):
    return math.isclose(value, expected, rel_tol=0, abs_tol=max(1e-5, abs(expected) * 0.001))


def score(choice, expected):
    row = {"passed": False, "strict": False, "expression_passed": None, "status": "format"}
    if choice.get("finish_reason") != "stop":
        return row
    try:
        obj = json.loads(choice["message"]["content"], object_pairs_hook=unique_object)
        answer = obj["answer"]
        if type(answer) not in (int, float) or not math.isfinite(answer):
            return row
    except (ValueError, KeyError, TypeError, OverflowError):
        return row
    row.update(
        answer=answer,
        passed=matches(answer, expected),
        strict=abs(answer - expected) <= 1e-5,
        status="answered",
    )
    try:
        value = float(arithmetic(obj.get("expression")))
        if math.isfinite(value):
            row.update(expression=obj["expression"], expression_passed=matches(value, expected))
    except (SyntaxError, ValueError, ArithmeticError):
        pass
    return row


def run(client, jobs, out):
    if len(jobs) != CAP:
        raise ValueError("Incomplete plan")
    return _run_jobs(client, jobs, out, selection_sha=PICKS_SHA)


def _run_jobs(client, jobs, out, *, selection_sha, grader=None, decision=None):
    """Send a prevalidated plan once. Never retry or accept an arbitrary endpoint."""
    out.mkdir(parents=True, exist_ok=False)
    manifest = {
        "model": MODEL,
        "system": RULE,
        "train_sha256": TRAIN_SHA,
        "selection_sha256": selection_sha,
        "request_cap": len(jobs),
        "prices": PRICES,
        "temperature": 0,
        "thinking": "disabled",
        "max_tokens": OUTPUT,
        "absolute_tolerance": 1e-5,
        "relative_tolerance": 0.001,
        "requests": [[p["id"], digest(req)] for p, req in jobs],
    }
    (out / "manifest.json").write_text(canonical(manifest))
    rows = []
    with (out / "results.jsonl").open("x") as fp:
        for i, (p, req) in enumerate(jobs, 1):
            row = {**p, "index": i, "status": "unavailable", "passed": None}
            start = perf_counter()
            stop = False
            (out / f"attempt-{i:02d}").touch(exist_ok=False)
            try:
                res = client.post(ENDPOINT, json=req)
                res.raise_for_status()
                data = res.json()
                choice = data["choices"][0]
                row.update(score(choice, p["expected"]))
                if grader is not None and choice.get("finish_reason") == "stop":
                    value, _ = grader.grade(choice["message"]["content"], str(p["expected"]))
                    row["passed"] = bool(value)
                model = data.get("model", "")
                if isinstance(model, str) and re.fullmatch(r"deepseek-[a-zA-Z0-9.-]{1,64}", model):
                    row["model"] = model
                u = data["usage"]
                inp, comp, hit = (
                    u["prompt_tokens"],
                    u["completion_tokens"],
                    u.get("prompt_cache_hit_tokens", 0),
                )
                if not all(type(v) is int and v >= 0 for v in (inp, comp, hit)) or hit > inp:
                    raise ValueError("Invalid usage")
                row.update(
                    prompt_tokens=inp,
                    completion_tokens=comp,
                    cache_hit_tokens=hit,
                    peak_cny=round(estimate(1, inp - hit, comp) + hit * PRICES["cached"] / 1e6, 8),
                )
                stop = inp > 7200 or comp > OUTPUT
            except httpx.ReadTimeout:
                row["error"] = "ReadTimeout"
                stop = decision is not None or (len(rows) > 0 and rows[-1].get("error") == "ReadTimeout")
            except httpx.HTTPStatusError as err:
                row["error"] = f"HTTP {err.response.status_code}"
                stop = True
            except (
                httpx.HTTPError,
                KeyError,
                ValueError,
                TypeError,
                IndexError,
                AttributeError,
            ) as err:
                row["error"] = type(err).__name__
                stop = True
            row["elapsed_ms"] = round((perf_counter() - start) * 1000)
            rows.append(row)
            fp.write(canonical(row) + "\n")
            fp.flush()
            print(i, row["status"], row["passed"], row.get("error", ""), flush=True)
            if stop:
                break
    summary = {
        "attempted": len(rows),
        "scored": sum(r["passed"] is not None for r in rows),
        "passed": sum(r["passed"] is True for r in rows),
        "strict": sum(r.get("strict") is True for r in rows),
        "errors": dict(Counter(r["error"] for r in rows if "error" in r)),
        "known_peak_cny": round(sum(r.get("peak_cny", 0) for r in rows), 8),
        "missing_usage": sum("peak_cny" not in r for r in rows),
    }
    if decision is not None:
        summary["decision"] = decision(rows)
    (out / "summary.json").write_text(canonical(summary))
    return summary


def replay(path):
    """Recompute both metrics from recorded numeric outputs, without a key or the train file."""
    archive = load(path)
    rows = archive["results"]
    picks = load(PICKS)
    manifest = archive["manifest"]
    ids = [p["id"] for p in picks]
    if (
        digest(PICKS.read_bytes()) != PICKS_SHA
        or manifest["selection_sha256"] != PICKS_SHA
        or manifest["train_sha256"] != TRAIN_SHA
        or manifest["absolute_tolerance"] != 1e-5
        or manifest["relative_tolerance"] != 0.001
        or len(rows) != CAP
        or [r["id"] for r in rows] != ids
        or [x[0] for x in manifest["requests"]] != ids
    ):
        raise ValueError("Unexpected pilot selection or scoring rule")
    scores = []
    for row, pick in zip(rows, picks, strict=True):
        answer = {k: row[k] for k in ("answer", "expression")}
        choice = {"finish_reason": "stop", "message": {"content": canonical(answer)}}
        scores.append(score(choice, float(arithmetic(pick["formula"]))))
    return {
        "external_requests": 0,
        "cases": len(rows),
        "passed": sum(r["passed"] for r in scores),
        "strict": sum(r["strict"] for r in scores),
        "expression_passed": sum(r["expression_passed"] is True for r in scores),
        "misses": [i for i, row in enumerate(scores, 1) if not row["passed"]],
        "strict_misses": [i for i, row in enumerate(scores, 1) if not row["strict"]],
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--replay", action="store_true")
    parser.add_argument("--confirm-cost", action="store_true")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.replay:
        print(canonical(replay(ARCHIVE)))
        return 0
    if args.live and (
        not args.confirm_cost or args.max_requests != CAP or not args.out or args.out.exists()
    ):
        parser.error("Live requires --confirm-cost --max-requests 30 and a new --out directory")
    jobs = prepare()
    if not args.live:
        print(
            canonical(
                {
                    "verified": len(jobs),
                    "external_requests": 0,
                    "planned": CAP,
                    "peak_estimate_cny_if_2048_input": estimate(CAP, 2048, OUTPUT),
                    "groups": dict(Counter(str(min(3, p["steps"])) for p, _ in jobs)),
                }
            )
        )
        return 0
    with httpx.Client(
        headers={"Authorization": "Bearer " + credentials()},
        follow_redirects=False,
        timeout=httpx.Timeout(60, connect=12),
    ) as client:
        summary = run(client, jobs, args.out)
    print(canonical(summary))
    return 0 if summary["scored"] == CAP else 1


if __name__ == "__main__":
    raise SystemExit(main())
