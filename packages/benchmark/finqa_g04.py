"""CLI-only FinQA G04 search and separate, single-use paired acceptance. Offline by default."""

import argparse
import asyncio
import logging
import os
import sys
from contextlib import redirect_stdout

import httpx

# The API database module may announce its configured fallback at import time.
with redirect_stdout(sys.stderr):
    from packages.benchmark import finqa_g04_data as data
    from packages.benchmark.finqa_g02_audit import read_receipts, require, usage
    from packages.benchmark.finqa_g02_search import StopSearch
    from packages.benchmark.finqa_g04_transport import Client, schedule_for, target
    from packages.benchmark.g04_compare import compare_search, counts
    from packages.benchmark.materials import canonical, digest, load
    from packages.optimizers.search_value import ARMS, OfflineGate, fingerprint


def write_once(path, value):
    with path.open("x", encoding="utf-8") as stream:
        stream.write(canonical(value) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def receipts(directory, phase):
    limits = data.STAGES[phase]
    return read_receipts(
        directory,
        arms=("GK", "S") if phase == "search" else ARMS,
        max_calls=limits["calls"],
        money=limits["micro_cny"],
    )


def _count_rows(rows):
    return counts(
        [
            ("classifier" if row["role"] == "target" else "edit", row["input"] + row["output"])
            for row in rows
        ]
    )


def _validate_usage(result, rows, size):
    trace = result["trace"]
    gk = [r for r in rows if r["arm"] == "GK"]
    direct = [r for r in rows if r["arm"] == "S"]
    prefix = trace["first_proposal"]["usage"]
    end = prefix["target_calls"] + prefix["optimizer_calls"]
    groups = {"P0": [], "G1": gk[:end], "GK": gk, "S": gk[:size] + direct}
    require(
        rows == gk + direct
        and _count_rows(gk[:size]) == trace["baseline_usage"]
        and _count_rows(direct) == result["direct"]["exclusive"]
        and all(_count_rows(part) == result["costs"][name] for name, part in groups.items()),
        "search ledger differs from recorded usage",
    )
    return {
        "total": usage(rows),
        "standalone": {name: usage(part) for name, part in groups.items()},
        "extra_after_first": usage(gk[end:]),
        "direct_exclusive": usage(direct),
        "shared_baseline": usage(gk[:size]),
    }


def summarize(result, rows, validation):
    vals = result["validation"]
    first = result["trace"]["first_proposal"]
    baseline = vals[None]
    versions = result["versions"]
    scores = {
        "P0": baseline,
        "S": result["direct_scores"] if result["direct"]["reason"] == "accepted" else baseline,
        "G1": vals[first["delivered_id"]],
        "GK": vals[result["winner"]],
    }
    disputed = validation[0].ident

    def summary(row):
        delta = sum(row.values()) - sum(baseline.values())
        without = delta - (row[disputed] - baseline[disputed])
        return {
            "correct": int(sum(row.values())),
            "fixed": [i for i, c in enumerate(validation, 1) if row[c.ident] > baseline[c.ident]],
            "regressed": [
                i for i, c in enumerate(validation, 1) if row[c.ident] < baseline[c.ident]
            ],
            "net_without_disputed": int(without),
            "gain_depends_on_disputed": delta > 0 and without <= 0,
        }

    distinct = len(set(versions.values()))
    return {
        "status": "no_change" if distinct == 1 else "pending_acceptance",
        "manifest_sha256": data.MANIFEST_SHA,
        "receipts_sha256": digest(rows),
        "settings": data.settings(),
        "versions": versions,
        "sha256": {name: fingerprint(text) for name, text in versions.items()},
        "validation": {name: summary(row) for name, row in scores.items()},
        "validation_size": len(validation),
        "direct": {**result["direct"], "validation": summary(result["direct_scores"])},
        "first": first,
        "rounds": [
            {
                **step,
                "proposal_sha256": fingerprint(result["prompts"][step["candidate_id"]])
                if "candidate_id" in step
                else None,
                "validation": summary(vals[step["candidate_id"]])
                if step.get("candidate_id") is not None and step["candidate_id"] in vals
                else None,
            }
            for step in result["trace"]["attempts"]
        ],
        "winner": result["winner"],
        "stop": result["stop"],
        "usage": _validate_usage(result, rows, len(validation)),
        "acceptance_requests": 0 if distinct == 1 else 26 * distinct,
        "locked_executions": 0,
    }


def review(root):
    saved = load(root / "frozen.json")
    seal = digest(saved)
    require(load(root / "seal.json") == {"sha256": seal}, "freeze changed or incomplete")
    require(
        saved["manifest_sha256"] == data.MANIFEST_SHA
        and saved["settings"] == data.settings()
        and saved["locked_executions"] == 0
        and set(saved["versions"]) == set(ARMS)
        and saved["versions"]["P0"] == data.pilot.RULE
        and {a: fingerprint(v) for a, v in saved["versions"].items()} == saved["sha256"]
        and saved["sha256"]["G1"] == saved["first"]["delivered_sha256"],
        "version or configuration changed",
    )
    rows = receipts(root, "search")
    require(
        saved["receipts_sha256"] == digest(rows) and usage(rows) == saved["usage"]["total"],
        "search receipts changed",
    )
    return saved, seal


def public_summary(saved, seal):
    return {
        "freeze_sha256": seal,
        **{
            k: saved[k]
            for k in (
                "status",
                "validation",
                "validation_size",
                "usage",
                "sha256",
                "acceptance_requests",
                "locked_executions",
                "stop",
            )
        },
        "first_round": saved["first"]["round"],
        "first_reason": saved["first"]["reason"],
        "direct_reason": saved["direct"]["reason"],
        "rounds": len(saved["rounds"]),
        "extra_search_changed_delivery": saved["versions"]["GK"] != saved["versions"]["G1"],
    }


async def search(root, http, train, val):
    data.check_cases("train", train)
    data.check_cases("validation", val)
    body = data.job(train, val)
    root.mkdir(mode=0o700, exist_ok=False)
    write_once(root / "started.json", {"manifest_sha256": data.MANIFEST_SHA, "phase": "search"})
    client = Client(http, root, train=train, validation=val)
    result = await compare_search(body, client, train, val)
    rows = receipts(root, "search")
    require(counts(client.ledger) == _count_rows(rows), "inconsistent search accounting")
    saved = summarize(result, rows, val)
    write_once(root / "frozen.json", saved)
    write_once(root / "seal.json", {"sha256": digest(saved)})
    return public_summary(*review(root))


def acceptance_plan(root, expected, locked):
    saved, seal = review(root)
    require(expected == seal, "wrong search fingerprint")
    require(not (root / "acceptance").exists(), "acceptance already attempted")
    require(saved["status"] == "pending_acceptance", "all versions identical")
    data.check_cases("locked_test", locked)
    versions = saved["versions"]
    schedule = schedule_for(versions, locked)
    require(
        len(locked) == len({c.family for c in locked}) == 26
        and len({item[1] for item in schedule}) == len(schedule) == saved["acceptance_requests"]
        and 0 < len(schedule) <= data.STAGES["acceptance"]["calls"],
        "inconsistent acceptance plan",
    )
    # Check the whole fixed schedule before consuming the one-use claim. The
    # per-request meter still verifies every actual HTTP body and receipt.
    payloads = [
        target(versions[arm], c.question)
        for arm in dict.fromkeys(a for a, _ in schedule)
        for c in locked
    ]
    inputs = sum(
        len(httpx.Request("POST", data.pilot.ENDPOINT, json=p).content) + 1280 for p in payloads
    )
    outputs = len(schedule) * data.TARGET["max_tokens"]
    require(
        2 * inputs + 8 * outputs <= data.STAGES["acceptance"]["micro_cny"]
        and inputs + outputs <= data.g02.RUN_LIMITS["max_tokens"],
        "insufficient budget for complete acceptance",
    )
    gate = OfflineGate(versions, locked, saved["settings"])
    return saved, schedule, gate


def expression_diagnostic(output, reference):
    """Recompute a returned formula locally. Never replace the submitted answer."""
    try:
        choice = {"finish_reason": "stop", "message": {"content": output}}
        return data.pilot.score(choice, float(reference))["expression_passed"]
    except (ArithmeticError, RecursionError, ValueError, TypeError):
        return None


async def accept(root, http, expected, locked):
    saved, schedule, gate = acceptance_plan(root, expected, locked)
    folder = root / "acceptance"
    # mkdir is the cross-process claim. Even an interruption before the first
    # receipt leaves it consumed. This fixed path is not configurable by the CLI.
    folder.mkdir(mode=0o700, exist_ok=False)
    write_once(
        folder / "started.json",
        {
            "freeze_sha256": expected,
            "schedule_sha256": digest(schedule),
            "gate_sha256": gate.seal,
            "requests": len(schedule),
            "limits": data.STAGES["acceptance"],
        },
    )
    client = Client(http, folder, schedule=schedule)
    references = {case.question: case.reference for case in locked}
    diagnostics = {prompt: [] for prompt in saved["versions"].values()}

    async def answer(prompt, question):
        output, units = await client.answer(prompt, question)
        diagnostics[prompt].append(expression_diagnostic(output, references[question]))
        return output, units

    result = await gate.run(
        saved["versions"],
        locked,
        saved["settings"],
        answer,
        data.GRADER,
        max_calls=len(schedule),
    )
    rows = receipts(folder, "acceptance")
    require(
        [(r["arm"], r["request_sha256"]) for r in rows] == schedule
        and all(r["role"] == "target" for r in rows)
        and _count_rows(rows)
        == {"target_calls": result["calls"], "optimizer_calls": 0, "units": result["units"]},
        "incomplete acceptance receipts",
    )
    # Keep outcomes by position, never the held-out questions or references.
    result["cases"] = [row["outcomes"] for row in result["cases"]]
    for arm, item in result["by_arm"].items():
        item["expression_diagnostic"] = diagnostics[saved["versions"][arm]]
        costs = usage([row for row in rows if row["arm"] == (item["shared_with"] or arm)])
        item["peak_uncached_cny_per_answer"] = round(costs["peak_uncached_cny"] / len(locked), 8)
    result.update(freeze_sha256=expected, receipts_sha256=digest(rows), usage=usage(rows))
    write_once(folder / "result.json", result)
    write_once(folder / "seal.json", {"sha256": digest(result)})
    return read_acceptance(root, saved, expected)


def read_acceptance(root, saved, seal):
    """Audit without reloading the holdout or sending any further requests."""
    folder = root / "acceptance"
    started = load(folder / "started.json")
    result = load(folder / "result.json")
    rows = receipts(folder, "acceptance")
    schedule = [(row["arm"], row["request_sha256"]) for row in rows]
    require(
        started["freeze_sha256"] == result["freeze_sha256"] == seal
        and load(folder / "seal.json") == {"sha256": digest(result)}
        and result["sha256"] == started["gate_sha256"]
        and len(rows) == started["requests"] == saved["acceptance_requests"] == result["calls"]
        and started["schedule_sha256"] == digest(schedule)
        and result["receipts_sha256"] == digest(rows)
        and result["usage"] == usage(rows),
        "acceptance archive does not match freeze or receipts",
    )
    return {k: result[k] for k in ("by_arm", "pairs", "usage", "freeze_sha256")}


def report(root):
    saved, seal = review(root)
    summary = public_summary(saved, seal)
    folder = root / "acceptance"
    summary.update(external_requests=0, acceptance_started=folder.exists())
    if folder.exists():
        summary["locked_executions"] = len(list(folder.glob("attempt-*.json")))
        if not (folder / "seal.json").exists():
            summary["status"] = "acceptance_incomplete"
        else:
            summary["acceptance"] = read_acceptance(root, saved, seal)
            summary["status"] = "acceptance_complete"
    return summary


def preview(root, train, val):
    body = data.job(train, val)
    return {
        "external_requests": 0,
        "manifest_sha256": data.MANIFEST_SHA,
        "train": len(train),
        "validation": len(val),
        "locked": len(load(data.MANIFEST)["locked_test"]),
        "locked_in_search": 0,
        "model": body.test_llm.model_name,
        "limits": data.STAGES,
        "search_started": root.exists(),
        "frozen": (root / "seal.json").is_file(),
        "acceptance_started": (root / "acceptance").exists(),
    }


async def execute(args):
    root = data.ROOT
    if args.live_search and root.exists():
        raise StopSearch("搜索已启动过，禁止重复运行。可用 --review 检查已冻结的结果。")
    if (args.release_once or args.review) and not (root / "seal.json").is_file():
        raise StopSearch("没有完整的搜索冻结记录，无法验收或复核。")
    if args.release_once:
        require(not (root / "acceptance").exists(), "acceptance already attempted")
        saved, seal = review(root)
        require(
            args.release_once == seal and saved["status"] == "pending_acceptance", "release blocked"
        )
        if saved["acceptance_requests"] > args.acceptance_cap:
            raise StopSearch("冻结的请求数超过本次确认上限，验收未启动。")
    train, val, locked = data.verified(release=bool(args.release_once))
    if args.release_once:
        acceptance_plan(root, args.release_once, locked)
    elif args.live_search:
        data.job(train, val)
    elif args.review:
        return report(root)
    else:
        return preview(root, train, val)

    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + data.pilot.credentials()},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(180, connect=15),
    ) as http:
        if args.live_search:
            return await search(root, http, train, val)
        return await accept(root, http, args.release_once, locked)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--live-search", action="store_true")
    mode.add_argument("--release-once", metavar="FREEZE_SHA256")
    parser.add_argument("--confirm-221-requests-2-cny", action="store_true")
    confirmations = parser.add_mutually_exclusive_group()
    for cap in (52, 78, 104):
        confirmations.add_argument(
            f"--confirm-{cap}-requests-2-cny",
            dest="acceptance_cap",
            action="store_const",
            const=cap,
        )
    args = parser.parse_args(argv)
    if (
        args.live_search != args.confirm_221_requests_2_cny
        or (args.release_once is not None) != (args.acceptance_cap is not None)
        or args.release_once == ""
    ):
        parser.error("each live stage requires its own matching confirmation")
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(execute(args))
        print(canonical(result))
    except FileNotFoundError:
        raise SystemExit("G04 已停止，缺少本地题库、冻结记录或请求回执。") from None
    except FileExistsError:
        raise SystemExit("G04 已停止，本阶段已被其他进程启动。") from None
    except Exception as exc:  # noqa: BLE001 - avoid dumping credentials or prompts
        message = str(exc) if isinstance(exc, StopSearch) else type(exc).__name__
        raise SystemExit(f"G04 stopped: {message}") from None


if __name__ == "__main__":
    main()
