"""Six public, synthetic examples. Only A/B can use the paid endpoint."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from time import perf_counter

import httpx

from .grading import grade, valid_answer
from .materials import canonical, digest, load, unique_object
from .reporting import paired
from .runner import serialize

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples/benchmark"
STUDY = EXAMPLES / "minutes_study"
MODEL = "deepseek-flash"
ENDPOINT = "https://api.deepseek.com/chat/completions"
# Protect the scope of the 12-request run. Never send a different file or dataset.
PUBLIC_SHA = "3bf479f89f66333549d2367cd8d6a7e13aa9512474c63ef21b5ab88f69359ac5"
OUTPUT_LIMIT = 256
PRICES = {
    "checked": "2026-12-17",
    "source": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
    "currency": "CNY",
    "basis": "peak, per million",
    "uncached": 2,
    "cached": 0.04,
    "output": 8,
}


def prepare():
    task = load(STUDY / "dev.json")
    prompts = [(EXAMPLES / f"p{i}.md").read_text(encoding="utf-8") for i in (0, 1)]
    if digest([task, *prompts]) != PUBLIC_SHA:
        raise ValueError("Public pilot materials changed")
    keys = load(STUDY / "dev_keys.json")
    if keys.keys() != task["cases"].keys() or not all(
        valid_answer("minutes", a) for a in keys.values()
    ):
        raise ValueError("Invalid development key")
    jobs = []
    for i, (cid, text) in enumerate(sorted(task["cases"].items())):
        user = task["rules"] + "\n" + text
        for arm in "AB" if i % 2 == 0 else "BA":
            prompt = prompts[arm == "B"]
            body = {
                "model": MODEL,
                "thinking": {"type": "disabled"},
                "temperature": 0,
                "max_tokens": OUTPUT_LIMIT,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user},
                ],
            }
            jobs.append((cid, arm, body))
    return jobs, keys


def estimate(n, input_tokens, output_tokens):
    return round(
        n * (input_tokens * PRICES["uncached"] + output_tokens * PRICES["output"]) / 1e6, 6
    )


def credentials():
    # Only resolve explicitly configured DeepSeek keys after the live opt-in.
    from dotenv import dotenv_values

    file = dotenv_values(ROOT / ".env", interpolate=False)
    for name in (
        "LOOPFORGE_TEST_MODEL_API_KEY",
        "LOOPFORGE_GEPA_MODEL_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        value = (file.get(name) or os.environ.get(name) or "").strip()
        if value and not value.lower().startswith(("sk-your-", "your-", "${")):
            return value
    raise ValueError("No project model key available")


def parse(result):
    choice = result["choices"][0]
    usage = result.get("usage") or {}
    counts = {
        k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens")
    }
    if not all(x is None or type(x) is int and x >= 0 for x in counts.values()):
        raise ValueError("Invalid usage")
    inp, out, hit = counts.values()
    cost = None
    if inp is not None and out is not None:
        if (hit or 0) > inp:
            raise ValueError("Invalid usage")
        cost = round(estimate(1, inp - (hit or 0), out) + (hit or 0) * PRICES["cached"] / 1e6, 8)
    answer = None
    if choice.get("finish_reason") == "stop":
        try:
            raw = json.loads(choice["message"]["content"], object_pairs_hook=unique_object)
            if valid_answer("minutes", raw):
                answer = raw
        except (TypeError, ValueError):
            pass
    # Only persist whitelisted output fields. No raw bodies, headers or reasoning.
    model = result.get("model")
    return {
        "answer": answer,
        "usage": counts,
        "estimate_cny": cost,
        "returned_model": model
        if isinstance(model, str) and model.startswith("deepseek-")
        else None,
    }


def evaluate(client, out, *, source, limit, resume=False):
    jobs, keys = prepare()
    if limit != len(jobs) or limit != 12:
        raise ValueError("This pilot requires a cap of 12 single attempts")
    manifest = {
        "source": source,
        "model": MODEL,
        "prices": PRICES,
        "request_cap": limit,
        "public_hash": PUBLIC_SHA,
        "keys_hash": digest(keys),
        "thinking": "disabled",
        "temperature": 0,
        "max_tokens": OUTPUT_LIMIT,
        "order": [[cid, arm, digest(body)] for cid, arm, body in jobs],
    }
    rows = []
    if resume:
        if manifest != load(out / "manifest.json"):
            raise ValueError("Changed pilot materials, refusing resume")
        rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
        if not rows or len(rows) >= limit or rows[-1].get("error") != "ReadTimeout":
            raise ValueError("Can only continue unattempted jobs after a recorded timeout")
        if [(r["case_id"], r["arm"]) for r in rows] != [(c, a) for c, a, _ in jobs[: len(rows)]]:
            raise ValueError("Unexpected trial order")
    else:
        out.mkdir(parents=True, exist_ok=False)
        (out / "manifest.json").write_text(serialize(manifest), encoding="utf-8")
    with (out / "results.jsonl").open("a" if resume else "x", encoding="utf-8") as stream:
        for cid, arm, body in jobs[len(rows) :]:
            # An interrupted or concurrent invocation must never resend the same slot.
            (out / f"attempt-{len(rows) + 1:02d}").touch(exist_ok=False)
            row = {"source": source, "case_id": cid, "arm": arm, "passed": None}
            started = perf_counter()
            try:
                res = client.post(ENDPOINT, json=body)
                res.raise_for_status()
                row.update(parse(res.json()))
                score = grade(
                    {"public": {"task_type": "minutes"}},
                    {"expected": keys[cid]},
                    "direct",
                    {"status": "ok", "answer": row["answer"], "tool_calls": []},
                )
                row.update(score)
            except httpx.HTTPStatusError as err:
                row["error"] = f"HTTP {err.response.status_code}"
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                AttributeError,
            ) as err:
                row["error"] = type(err).__name__
            row["elapsed_ms"] = round((perf_counter() - started) * 1000)
            rows.append(row)
            stream.write(canonical(row) + "\n")
            stream.flush()
            if (
                "error" in row
                or row["estimate_cny"] is None
                or row["usage"]["prompt_tokens"] > 2048
            ):
                break
    return summarize(out, source, rows, keys)


def summarize(out, source, rows, keys):
    scores = {a: {(r["case_id"], 1): r["passed"] for r in rows if r["arm"] == a} for a in "AB"}
    completed = {a: {k: bool(v) for k, v in s.items()} for a, s in scores.items()}
    summary = {
        "source": source,
        "requests_attempted": len(rows),
        "external_requests": len(rows) if source == "live" else 0,
        "pairs": paired(scores["A"], scores["B"], {(cid, 1) for cid in keys}),
        "end_to_end": paired(completed["A"], completed["B"], {(cid, 1) for cid in keys}),
        "errors": [[r["case_id"], r["arm"], r["error"]] for r in rows if "error" in r],
        "known_estimate_cny": round(sum(r.get("estimate_cny") or 0 for r in rows), 8),
        "passed": {a: sum(v is True for v in scores[a].values()) for a in "AB"},
        "estimate_cny": round(sum(r["estimate_cny"] for r in rows), 8)
        if all(r.get("estimate_cny") is not None for r in rows)
        else None,
    }
    (out / "summary.json").write_text(serialize(summary), encoding="utf-8")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--confirm-cost", action="store_true")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--continue-unattempted", action="store_true")
    args = parser.parse_args(argv)
    jobs, _ = prepare()
    if not args.live:
        print(
            serialize(
                {
                    "mode": "preview",
                    "cases": 6,
                    "planned": len(jobs),
                    "external_requests": 0,
                    "assumed_input_tokens_per_request": 2048,
                    "max_output_tokens": OUTPUT_LIMIT,
                    "peak_estimate_cny": estimate(len(jobs), 2048, OUTPUT_LIMIT),
                }
            )
        )
        return 0
    if (
        not args.confirm_cost
        or args.max_requests != 12
        or not args.out
        or args.out.exists() != args.continue_unattempted
    ):
        parser.error("live requires --confirm-cost --max-requests 12 and an appropriate --out")
    try:
        key = credentials()
    except ValueError:
        parser.error("No project model key available")
    with httpx.Client(
        headers={"Authorization": "Bearer " + key},
        follow_redirects=False,
        timeout=httpx.Timeout(30, connect=8),
    ) as client:
        summary = evaluate(
            client,
            args.out,
            source="live",
            limit=args.max_requests,
            resume=args.continue_unattempted,
        )
    print(serialize(summary))
    return 0 if summary["requests_attempted"] == len(jobs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
