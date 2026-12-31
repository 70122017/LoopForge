"""Offline, post-hoc checks for the README benchmark comparison. No model or selection."""

import csv
import json
import re
from collections import Counter

from packages.benchmark.materials import digest
from scripts.iteration_selection import pool, receipts, v3

# Published test scores, in the original column order. Only compare within a table.
# arXiv 2507.19457v2 Table 2 (GPT-4.1 mini) and 2605.23904v2 Table 1 (GPT-5.5 direct).
TABLES = {
    "GEPA": {
        "baseline": [38, 47.79, 46.33, 78.57, 49.33, 58.20],
        "MIPROv2": [58, 49.15, 48.33, 83.37, 51.33, 61.84],
        "GEPA": [69, 52.72, 51.67, 94.47, 59.33, 64.13],
    },
    "SkillOpt": {
        "no_skill": [77.7, 41.8, 33.1, 78.8, 37.6, 83.6],
        "human": [81.8, 72.9, 66.9, 90.1, 38.4, 91.8],
        "GEPA": [84.8, 73.6, 63.9, 89.1, 43.2, 85.8],
        "SkillOpt": [87.3, 80.7, 72.1, 91.2, 66.9, 95.5],
    },
}


def published():
    return {
        name: {
            k: {
                "mean": round(sum(v) / 6, 3),
                "gap_to_method_pp": round((sum(rows[name]) - sum(v)) / 6, 3),
            }
            for k, v in rows.items()
        }
        for name, rows in TABLES.items()
    }


def proposals(run):
    """Identify copies in the raw completion, independently of validation or best_id."""
    edits = [z for z in run["receipts"] if z["role"] == "optimizer"]
    rows = []
    same_inputs = []
    for step in run["rounds"]:
        batch = [e for e in edits if e["step"] == step["number"]]
        if len(batch) == 2 and batch[0]["editor_input"] == batch[1]["editor_input"]:
            same_inputs.append(step["number"])
        parent = run["drafts"][step["parent"]]["body"]
        scores = step["development"]["candidates"]
        for k, e in zip(step["proposals"], batch, strict=True):
            body = run["drafts"][k]["body"]
            if (
                e["request_sha256"] != digest(e["editor_input"])
                or e["content"] != "```\n" + body + "\n```"
            ):
                raise ValueError("raw editor evidence mismatch")
            rows.append(
                {
                    "id": k,
                    "request": e["n"],
                    "copy": body == parent,
                    "dev_net": scores[k]["passed"] - scores[step["parent"]]["passed"],
                    "admitted": k in run["validation"]["candidates"],
                }
            )
    return {
        "proposals": rows,
        "identical_input_pairs_at_steps": same_inputs,
        "distinct_requests": len({e["request_sha256"] for e in edits}),
        "copies": sum(r["copy"] for r in rows),
        "admitted_copies": sum(r["copy"] and r["admitted"] for r in rows),
    }


def held(question):
    (value,) = re.findall(r"(?:本次预约|本单占|本次占|本单预约)([01])", question)
    return int(value)


def refused(cases):
    return {k: c for k, c in cases.items() if json.loads(c["expected_answer"])["处理"] == "拒播"}


def quota_check(question, ref):
    # Independently check the archived answers for the refused, pre-reserved slice.
    # A and B phrase the same input variables in different orders.
    if "冻结内本单占" in question:
        text = question.split("额度")[1].split("；")[0]
        total, used, locked, overlap, reserved = map(int, re.findall(r"\d+", text))
    elif "总计" in question:
        text = question.split("总计")[1].split("；")[0]
        total, used, locked, overlap, reserved = map(int, re.findall(r"\d+", text))
    else:
        text = question.split("合同共")[1].split(" / ")[0]
        total, locked, reserved, used, overlap = map(int, re.findall(r"\d+", text))
    if not (
        ref["扣次"] == 0
        and reserved == 1
        and total - used - locked + overlap + reserved == ref["余次"]
    ):
        raise ValueError("quota reference mismatch")


def reservation_slice(record):
    task = record["plan"]["tasks"]["airing"]
    cases = refused(task["cases"])
    selected = {k: c for k, c in cases.items() if held(c["question"])}
    runs = record["results"]["airing"]
    exposure = {}
    wrong = {}
    for arm in record["plan"]["arms"]:
        # Join only the parent answer that preceded the first editor request on that batch.
        seen = set()
        errors_at_editor = []
        latest = {}
        for row in runs[arm]["receipts"]:
            if row["role"] == "target":
                latest[row["case"]] = row
                continue
            content = "\n".join(m["content"] for m in row["editor_input"]["messages"])
            for k, c in selected.items():
                if k in seen or c["question"] not in content:
                    continue
                if c["partition"] != "train" or latest[k]["step"] != row["step"]:
                    raise ValueError("unexpected development evidence")
                seen.add(k)
                if (
                    json.loads(latest[k]["content"])["余次"]
                    != json.loads(c["expected_answer"])["余次"]
                ):
                    errors_at_editor.append(k)
        exposure[arm] = len(seen)
        wrong[arm] = sorted(errors_at_editor)
    errors = []
    for test in runs["tests"]:
        for z in test["receipts"]:
            k = z["case"]
            if k not in selected or z["system_sha"] != digest(task["seed"]):
                continue
            c = cases[k]
            ref = json.loads(c["expected_answer"])
            quota_check(c["question"], ref)
            errors.append(json.loads(z["content"])["余次"] - ref["余次"])
    return {
        "refused": Counter(k[0] for k in cases),
        "reserved": {p: sum(k.startswith(p) for k in selected) for p in "DVT"},
        "development_seen": exposure,
        "development_quota_errors": wrong,
        "seed_test_quota_delta": Counter(errors),
    }


def diagnostic():
    path = pool.ARCHIVE / "answers.tsv"
    if (
        digest(path.read_bytes())
        != "a47cf9c5adcb6d9009b32e07f91cb573729a45b0131b203e1dcf22a509be6d70"
    ):
        raise ValueError("diagnostic table changed")
    totals = Counter()
    correct = Counter()
    questions = set()
    with path.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            if row["业务"] != "airing" or row["应处理"] != "拒播" or not held(row["题面"]):
                continue
            ref = json.loads(row["参考答案"])
            quota_check(row["题面"], ref)
            questions.add(row["题号"])
            key = row["去重正文"]
            for turn in ("第一答", "第二答"):
                totals[key] += 1
                correct[key] += json.loads(row[turn])["余次"] == ref["余次"]
    return {"questions": sorted(questions), "trials": totals, "quota_correct": correct}


def report():
    record = receipts(v3.v.ARCHIVE)
    if digest(record) != "4d54d25316020b9ebcdf09cb2a9857ab7673a584bb14c3e193eb52a4fadb9d1e":
        raise ValueError("V3 archive changed")
    runs = {}
    for n, group in record["results"].items():
        for arm in record["plan"]["arms"]:
            run = group[arm]
            count = Counter(
                z["case"][0] if z["role"] == "target" else "editor" for z in run["receipts"]
            )
            runs[n + "-" + arm] = {"logical_calls_including_shared": count}
            if arm in ("single", "double"):
                runs[n + "-" + arm].update(proposals(run))
    return {
        "published": published(),
        "v3": runs,
        "v3_refused": reservation_slice(record),
        "diagnostic_refused_reserved": diagnostic(),
    }


if __name__ == "__main__":
    print(json.dumps(report(), indent=2, ensure_ascii=False, sort_keys=True))
