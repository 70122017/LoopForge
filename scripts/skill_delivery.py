"""Offline field scores and observable final-reply claims for SkillEvaluator trials."""

import argparse
import csv
import json
import re
import runpy
from collections import Counter, defaultdict
from pathlib import Path

if __package__:
    from . import skill_report as report
    from .skill_report import CASES, DATA, parse_object, sha, trial_id
else:
    import skill_report as report
    from skill_report import CASES, DATA, parse_object, sha, trial_id

claims = runpy.run_path(DATA / "reply.py")["claims"]


if __package__:
    from . import skill_runtime as runtime
else:
    import skill_runtime as runtime

action_evidence = runtime.action_evidence
final_text = runtime.final_text


def capture(root, receipts, *, include_actions=False):
    return runtime.capture(root, receipts, cases=CASES, include_actions=include_actions)


def same(x, y):
    return type(x) is type(y) and x == y


def extract(text, keys, *, include_extra=False):
    """Combine quoted JSON and explicit assertions without resolving contradictions."""
    values, ambiguous = {}, set()
    if not text:
        return values, ambiguous

    def add(k, v):
        if k not in keys and not include_extra:
            return
        if k in values and not same(values[k], v):
            ambiguous.add(k)
        values[k] = v

    def structured(m):
        try:
            for k, v in parse_object(m[0]).items():
                add(k, v)
        except (TypeError, ValueError, RecursionError):
            ambiguous.update(k for k in keys if k in m[0])
        return " "

    prose = re.sub(r"\{[^{}]*\}", structured, text)
    for k, v in claims(prose, keys):
        add(k, v)
    for k in ambiguous:
        values.pop(k, None)
    return values, ambiguous


def check_delivery(events, uid, trace_sha, info, *, skill_available):
    """Build a receipt from the last verified file, without labels or official rewards."""
    from packages.evaluation.agent_delivery import inspect_actions, inspect_file

    if not trace_sha or info.get("trace_sha") != trace_sha:
        raise ValueError("unmatched delivery evidence")
    actions, raw = inspect_actions(
        events,
        info.get("actions"),
        uid,
        skill_available=skill_available,
        observed_reads=info.get("read_digests"),
    )
    check = inspect_file(
        raw,
        info.get("file_sha256"),
        info.get("final_text"),
        lambda text, keys: extract(text, keys, include_extra=True),
    )
    if check["status"] in ("digest_mismatch", "unverified") and actions["readback"] == "verified":
        actions["readback"] = "unverified"
    return {**actions, "delivery": check}


def score(r, expected, evidence):
    """Keep verifier success, file field accuracy and claim consistency independent."""
    result, obj, count = report.artifact(r, expected, "", evidence)
    return delivery_detail(r, result, obj, count, expected, evidence)


def delivery_detail(r, result, obj, count, expected, evidence):
    text = evidence.get("final_text")
    row = {
        "trial": trial_id(r),
        "arm": r["arm"],
        "positive": r["positive"],
        "passed": result.passed,
        "writes": count,
        "source": result.source,
        "reply": "unverified",
        "fields": {},
        "extra": list(result.extra),
    }
    if not result.fields:
        return row
    values, ambiguous = extract(text, expected.keys())
    for k, gold in expected.items():
        f = row["fields"][k] = {"expected": gold, "claim": "not_stated"}
        if obj is not None and k in obj:
            f["file"] = obj[k]
        f["grade"] = result.fields[k]
        if k in ambiguous:
            f["claim"] = "ambiguous"
        elif k in values:
            f["said"] = values[k]
            if obj is None:
                f["claim"] = "unverified"
            elif k in obj and same(obj[k], values[k]):
                f["claim"] = "match"
            else:
                f["claim"] = "conflict"
    statuses = Counter(f["claim"] for f in row["fields"].values())
    if obj is None:
        row["reply"] = "invalid_file"
    elif not text:
        row["reply"] = "missing_reply"
    elif statuses["conflict"]:
        row["reply"] = "conflict"
    elif ambiguous:
        row["reply"] = "ambiguous"
    elif not values:
        row["reply"] = "no_claim"
    elif len(values) < len(expected):
        row["reply"] = "partial_match"
    else:
        row["reply"] = "full_match"
    result.reply = row["reply"]
    return row


def summarize(rows):
    fields = [f for row in rows for f in row["fields"].values()]
    by_field = defaultdict(Counter)
    for row in rows:
        for field, data in row["fields"].items():
            key = row["trial"].split("/")[0] + "/" + field
            by_field[key][data["grade"]] += 1
    return {
        "trials": len(rows),
        "passed": sum(r["passed"] for r in rows),
        "scored": sum(bool(r["fields"]) for r in rows),
        "fields": len(fields),
        "grades": dict(Counter(f["grade"] for f in fields)),
        "by_field": dict(by_field),
        "claims": dict(Counter(f["claim"] for f in fields)),
        "replies": dict(Counter(r["reply"] for r in rows)),
        "full_match_but_wrong": sum(r["reply"] == "full_match" and not r["passed"] for r in rows),
        "extra_fields": sum(len(r["extra"]) for r in rows),
        "source": dict(Counter(r["source"] for r in rows)),
    }


def _render(checked, details):
    if checked.issues:
        raise ValueError(f"unmatched trial or incomplete evaluation: {checked.issues[0]}")
    rows = {trial_id(details[k][0]): delivery_detail(*details[k]) for k in checked.valid}
    if len(rows) != len(checked.valid):
        raise ValueError("ambiguous legacy trial IDs")
    summary = {}
    for arm in (*checked.plan.ids, "all"):
        sub = [r for r in rows.values() if arm == "all" or r["arm"] == arm]
        summary[arm] = summarize(sub)
        summary[arm]["positive_only"] = summarize([r for r in sub if r["positive"]])
    pairs = []
    for before, after in checked.pairs():
        fixed, harmed = before.changes_to(after)
        comparable = bool(before.fields and after.fields)
        pairs.append(
            {
                "before": trial_id(details[before.key][0]),
                "after": trial_id(details[after.key][0]),
                "comparable": comparable,
                "passed_before": before.passed,
                "passed_after": after.passed,
                "fixed": ",".join(fixed),
                "harmed": ",".join(harmed),
            }
        )
    summary["paired_fields"] = {
        pair["before"] + "->" + pair["after"]: {
            "comparable": pair["field_pairs"],
            "fixed": pair["fixed_fields"],
            "fixed_both_failed": pair["fixed_both_failed"],
            "harmed": pair["harmed_fields"],
            "harmed_both_failed": pair["harmed_both_failed"],
        }
        for pair in checked.summary()["comparisons"]
    }
    return summary, rows, pairs


def analyze(receipts, replies, plan=None):
    return _render(*report.audit(receipts, plan or report.suite_plan(), replies))


def export(receipts_path, replies, folder, plan=None, *, select=False):
    receipts = json.loads(receipts_path.read_text())
    plan = plan or report.suite_plan()
    if select:
        # Project only explicitly excluded arms. Orphan logs must remain visible.
        omitted = set(report.suite_plan().ids) - set(plan.ids)
        excluded = {trial_id(r) for r in receipts["records"] if r.get("arm") in omitted}
        receipts["records"] = [r for r in receipts["records"] if r.get("arm") not in omitted]
        replies = {k: v for k, v in replies.items() if k not in excluded}
    checked, details = report.audit(receipts, plan, replies)
    folder.mkdir(parents=True, exist_ok=False)
    try:
        summary, rows, pairs = _render(checked, details)
    finally:
        report.save_review(folder, checked)
    evidence = {"receipts_sha256": sha(receipts_path.read_bytes()), "replies": replies}
    for name, obj in [("replies", evidence), ("summary", summary), ("trials", rows)]:
        (folder / (name + ".json")).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    details = [
        dict(
            trial=key,
            field=k,
            grade=f["grade"],
            claim=f["claim"],
            **{
                col: json.dumps(f[col], ensure_ascii=False) if col in f else ""
                for col in ("expected", "file", "said")
            },
        )
        for key, row in rows.items()
        for k, f in row["fields"].items()
    ]
    for name, items in [("pairs", pairs), ("fields", details)]:
        if items:
            with (folder / (name + ".tsv")).open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=list(items[0]), delimiter="\t", lineterminator="\n"
                )
                writer.writeheader()
                writer.writerows(items)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("output", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--logs", type=Path)
    source.add_argument("--replies", type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--plan", type=Path, help="Declared suite plan JSON, including directed comparisons"
    )
    selection.add_argument(
        "--arms",
        nargs="+",
        choices=("A", "B", "C"),
        help="Retained archive candidates, in comparison order",
    )
    args = parser.parse_args()
    if args.logs:
        replies = capture(args.logs, json.loads(args.receipts.read_text()))
    else:
        saved = json.loads(args.replies.read_text())
        if saved["receipts_sha256"] != sha(args.receipts.read_bytes()):
            raise ValueError("different receipt archive")
        replies = saved["replies"]
    plan = report.suite_plan(tuple(args.arms)) if args.arms else report.suite_plan()
    if args.plan:
        plan = report.Plan.from_dict(json.loads(args.plan.read_text()))
    print(export(args.receipts, replies, args.output, plan, select=bool(args.arms))["all"])
