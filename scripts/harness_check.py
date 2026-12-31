"""Independent verification of the second delivery round, using archived responses only."""

import hashlib
import json
import math
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/harness-matrix-02"
QUESTIONS = ROOT / "examples/benchmark/skill-execution/matrix-02.json"
ARMS = "ABCD"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def distinct(pairs):
    check(len(dict(pairs)) == len(pairs), "duplicate key")
    return dict(pairs)


def strict_fields(raw, answer):
    try:
        obj = json.loads(raw, object_pairs_hook=distinct) if len(raw.encode()) <= 4096 else None
    except (ValueError, RecursionError):
        obj = None
    if type(obj) is not dict:
        return False, set()
    hits = {k for k, v in answer.items() if type(obj.get(k)) is type(v) and obj[k] == v}
    return hits == answer.keys() == obj.keys(), hits


def audit(path=ARCHIVE):
    def load(file):
        return json.loads((path / file).read_text(), object_pairs_hook=distinct)

    def lines(file):
        return [json.loads(line) for line in (path / file).read_text().splitlines()]

    questions = json.loads(QUESTIONS.read_text())
    expected = {
        (row[0], rep, arm): (business, row[1], row[-1])
        for business, rows in questions.items()
        for row in rows
        for rep in (1, 2)
        for arm in ARMS
    }
    check(len(expected) == 128, "coverage")
    trials = load("trials.json")
    summary = load("summary.json")
    check(summary["complete_live_comparison"] and not summary["issues"], "incomplete")
    check(summary["plan_sha"] == load("started.json")["plan_sha"], "run changed")
    check(
        load("plan.json")["context"]["manifest"][str(QUESTIONS.relative_to(ROOT))]
        == hashlib.sha256(QUESTIONS.read_bytes()).hexdigest(),
        "inputs changed",
    )

    def key(k):
        return k["case"], k["repeat"], k["candidate"]

    rows = {key(r["key"]): r for r in trials}
    check(rows.keys() == expected.keys() and len(trials) == 128, "trial identities")
    raw = {}
    agents = load("agent.json")
    replies = load("replies.json")
    answers = load("answers.json")
    for r in answers:
        raw[key(r["key"])] = r["answer"]
    check(len(raw) == len(answers) == 64, "text coverage")
    routed = Counter()
    for r in agents["records"]:
        job = r["case"], r["repeat"], {"A": "C", "B": "D"}[r["arm"]]
        check(job not in raw and not r["blocked"] and not r["error"], "agent failure")
        read = False
        wrote = False
        loaded = False
        for e in r["events"]:
            check(e["success"] and e["allowed"], "tool failure")
            if e["tool"] == "read" and e["file"] == f"input/{job[0]}/request.json":
                read = True
            if e["tool"] == "write":
                check(read and e["file"] == "result.json", "write order")
                raw[job] = e["content"]
                wrote = True
            if e["tool"] == "skill":
                check(job[2] == "D" and e["body_verified"] and e["target"], "wrong skill")
                loaded = True
        check(wrote and r["reward"]["input_preserved"] == 1, "missing delivery")
        ref = replies[f"{r['business']}/{r['arm']}/{job[0]}/{job[1]}"]
        check(ref["file_sha256"] == hashlib.sha256(raw[job].encode()).hexdigest(), "file drift")
        if job[2] == "D":
            routed[
                ("positive" if expected[job][1] else "negative")
                + ("_loaded" if loaded else "_skipped")
            ] += 1
    check(raw.keys() == expected.keys(), "missing answers")
    wins = {}
    fieldsets = {}
    for job, (business, positive, answer) in expected.items():
        wins[job], fieldsets[job] = strict_fields(raw[job], answer)
        t = rows[job]
        check(t["key"]["business"] == business and t["passed"] is wins[job], "whole task")
        check(
            fieldsets[job] == {k for k, g in t["fields"].items() if g == "correct"}, "field score"
        )
        u = t["usage"]
        check(u["micro_cny"] == 2 * u["input"] + 8 * u["output"], "unit price")

    provider = lines("provider.jsonl")
    check(len(provider) == len({row["id_sha"] for row in provider}), "provider IDs")
    check(
        {row["model"] for row in provider} == {load("plan.json")["context"]["model"]},
        "model changed",
    )
    check(
        all(row["id_sha"] != hashlib.sha256(b"null").hexdigest() for row in provider),
        "missing provider ID",
    )
    check(all(0 <= row["cached"] <= row["input"] for row in provider), "cache usage")
    check(not any(r["finish"] == "length" for r in provider), "truncated output")
    direct = [r for r in lines("direct.jsonl") if "cost" in r]
    check(
        Counter(r["payload_sha"] for r in provider if r["channel"] == "direct")
        == Counter(a["payload_sha"] for a in answers),
        "direct payloads",
    )
    for name, ledger in [("direct", direct), ("agent", agents["usage"])]:
        check(
            Counter((r["input"], r["output"]) for r in ledger)
            == Counter((r["input"], r["output"]) for r in provider if r["channel"] == name),
            "provider usage",
        )
    cost = sum(2 * r["input"] + 8 * r["output"] for r in provider)
    check(
        cost == summary["usage"]["micro_cny"] <= 5000000
        and len(provider) == summary["usage"]["calls"] <= 480,
        "budget",
    )

    arms = {}
    for arm in ARMS:
        jobs = [j for j in wins if j[2] == arm]
        passed = sum(wins[j] for j in jobs)
        by_case = Counter(j[0] for j in jobs if wins[j])
        metrics = summary["candidates"][arm]
        check(
            passed == metrics["passed"]
            and sum(len(fieldsets[j]) for j in jobs) == metrics["correct_fields"],
            "totals",
        )
        use = {
            name: sum(rows[j]["usage"][name] for j in jobs)
            for name in ("micro_cny", "calls", "input", "output")
        }
        check(all(use[k] == metrics["usage"][k] for k in use), "per-arm usage")
        arms[arm] = {
            "passed": passed,
            "stable_pass": sum(v == 2 for v in by_case.values()),
            "split": sum(v == 1 for v in by_case.values()),
            "stable_fail": 16 - len(by_case),
            "positive": sum(wins[j] for j in jobs if expected[j][1]),
            "negative": sum(wins[j] for j in jobs if not expected[j][1]),
            "rental": sum(wins[j] for j in jobs if expected[j][0] == "rental"),
            "airing": sum(wins[j] for j in jobs if expected[j][0] == "airing"),
            "fields": metrics["correct_fields"],
            "mean_seconds": math.fsum(rows[j]["usage"]["seconds"] for j in jobs) / 32,
            "cny_per_success": use["micro_cny"] / 1e6 / passed if passed else None,
            **use,
        }
    diffs = {}
    for pair in summary["comparisons"]:
        a, b = pair["before"], pair["after"]
        before = [j for j in expected if j[2] == a]
        links = [(j, (*j[:2], b)) for j in before]
        changes = {
            "fixed": sum(not wins[x] and wins[y] for x, y in links),
            "harmed": sum(wins[x] and not wins[y] for x, y in links),
            "fixed_fields": sum(len(fieldsets[y] - fieldsets[x]) for x, y in links),
            "harmed_fields": sum(len(fieldsets[x] - fieldsets[y]) for x, y in links),
        }
        check(all(pair[k] == v for k, v in changes.items()), "pair drift")
        case_deltas = Counter()
        for x, y in links:
            case_deltas[x[0]] += int(wins[y]) - int(wins[x])
        diffs[a + "->" + b] = {
            "cases_better": sum(v > 0 for v in case_deltas.values()),
            "cases_worse": sum(v < 0 for v in case_deltas.values()),
            "cases_tied": sum(v == 0 for v in case_deltas.values()),
            **changes,
            "delta_pp": 100 * (changes["fixed"] - changes["harmed"]) / 32,
            "relative_cost": arms[b]["micro_cny"] / arms[a]["micro_cny"],
            "extra_cny": (arms[b]["micro_cny"] - arms[a]["micro_cny"]) / 1e6,
        }
    detail = {
        uid: {
            "business": business,
            "positive": positive,
            "by_arm": {arm: [wins[uid, rep, arm] for rep in (1, 2)] for arm in ARMS},
        }
        for (uid, _, _), (business, positive, _) in expected.items()
    }
    for arm in ARMS:
        check(
            arms[arm]["stable_pass"] == summary["candidates"][arm]["both_or_all_correct"],
            "repeat consistency",
        )
    check(
        routed["positive_loaded"] == summary["candidates"]["D"]["routing"].get("loaded", 0)
        and routed["negative_loaded"]
        == summary["candidates"]["D"]["routing"].get("false_trigger", 0),
        "routing",
    )
    return {
        "cached_input_tokens": sum(row["cached"] for row in provider),
        "cases": detail,
        "arms": arms,
        "routing": dict(routed),
        "pairs": diffs,
        "requests": len(provider),
        "model": provider[0]["model"],
        "micro_cny": cost,
        "provider_sha": hashlib.sha256((path / "provider.jsonl").read_bytes()).hexdigest(),
    }


def export(target, path=ARCHIVE):
    import csv

    verified = audit(path)
    target.mkdir(exist_ok=True, parents=True)
    with (target / "audit.json").open("x") as f:
        json.dump(verified, f, sort_keys=True, indent=2, ensure_ascii=False)
        f.write("\n")
    with (target / "pairing.tsv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter="\t")
        writer.writerow(
            [
                "业务",
                "题目",
                "应加载",
                "遍数",
                "组别",
                "整题通过",
                "错误字段",
                "多余字段",
                "加载状态",
                "回复核查",
                "调用数",
                "输入token",
                "输出token",
                "费用估算（元）",
                "耗时（秒）",
            ]
        )
        for row in json.loads((path / "trials.json").read_text()):
            k = row["key"]
            u = row["usage"]
            writer.writerow(
                [
                    k["business"],
                    k["case"],
                    int(verified["cases"][k["case"]]["positive"]),
                    k["repeat"],
                    k["candidate"],
                    int(row["passed"]),
                    "、".join(name for name, grade in row["fields"].items() if grade != "correct"),
                    "、".join(row["extra"]),
                    (row["routing"] or {}).get("outcome", "—"),
                    row["reply"] or "—",
                    u["calls"],
                    u["input"],
                    u["output"],
                    f"{u['micro_cny'] / 1e6:.6f}",
                    u["seconds"],
                ]
            )


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    if args.out:
        export(args.out)
    else:
        print(json.dumps(audit(), sort_keys=True, indent=2, ensure_ascii=False))
