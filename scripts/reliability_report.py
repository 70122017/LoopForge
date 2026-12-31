"""Reconcile P2 receipts and contrast policies only within matching Skill availability."""

import argparse
import csv
from collections import Counter
from dataclasses import asdict, replace
from itertools import combinations
from pathlib import Path

from packages.evaluation import dimensions as dm
from packages.evaluation.agent_delivery import digest
from packages.evaluation.comparison import fingerprint, pair_metrics, review, usage_totals
from packages.evaluation.reliability import MODES
from packages.evaluation.skill_bundle import encode
from scripts import reliability_round as rr
from scripts import skill_dimensions as sd
from scripts import skill_eval as se
from scripts import skill_runtime as rt
from scripts.skill_delivery import extract
from scripts.skill_dimensions import check, hashed, load


def reconcile(folder, protocol, live):
    calls, failures = rt.ledger(folder / "ledger.jsonl", rr.OPTIONS[protocol["size"]])
    agent = load(folder / "agent.json")
    check(agent["mode"] == ("deepseek" if live else "simulated"), "source mismatch")
    check(
        calls == agent["usage"] and failures == agent["failures"] and not failures,
        "gateway incident",
    )
    ids = []
    for actual, receipt in zip(calls, load(folder / "provider.json"), strict=True):
        check(
            all(actual[k] == receipt[k] for k in ("n", "job", "input", "output")), "usage mismatch"
        )
        if live:
            check(
                receipt["model"] == protocol["model"]
                and receipt["id_sha"] != fingerprint(None)
                and receipt["input"] > 0,
                "unexpected provider",
            )
            ids.append(receipt["id_sha"])
        else:
            check(not actual["cost"], "nonzero mock cost")
    return agent, ids


def artifact_view(data):
    """Give the strict artifact importer only effective actions.

    Failed in-scope reads cannot change a file. They stay in the original execution
    evidence, with their costs and turn indices. Never drop a write or a scope violation.
    """
    records = []
    for record in data["records"]:
        events = [
            e
            for e in record["events"]
            if not (e["tool"] == "read" and e["allowed"] and not e["success"])
        ]
        records.append({**record, "events": events})
    return {**data, "records": records}


def group_rows(folder, bundle, mode, protocol, live):
    data, ids = reconcile(folder, protocol, live)
    replies = load(folder / "replies.json")
    plan = bundle.plan("replay")
    plan = replace(
        plan,
        candidates=tuple(c for c in plan.candidates if c.id in ("C", "D")),
        comparisons=(),
        context={**plan.context, "policy": mode, "round": fingerprint(protocol)},
    )

    def claims(text, keys):
        return extract(text, keys, include_extra=True)

    ev = sd.deliveries(bundle, data, replies, extract=claims)
    grades = list(se.agent_rows(bundle, plan, artifact_view(data), replies, {}))
    check(review(plan, grades).summary()["complete"], "missing or duplicate grades")
    policy = rr.policy_for(bundle, mode)
    by_call = {}
    group_flags = load(folder / "feedback.json")
    for f in group_flags:
        n = f["request"]
        check(
            mode == "checked"
            and n not in by_call
            and n > 0
            and data["usage"][n - 1]["job"] == f["job"],
            "feedback mismatch",
        )
        by_call[n] = {k: v for k, v in f.items() if k not in ("job", "request")}
    rows = []
    for grade, r in zip(grades, data["records"], strict=True):
        k = grade.key
        source = ev[k]
        reply = replies[rt.trial_id(r)]
        writes = [e["content"] for e in r["events"] if e["tool"] == "write" and e["success"]]
        first = bundle.score(k, grade.contract, writes[0])
        flags = []
        read_scores = []
        write_scores = [bundle.score(k, grade.contract, raw) for raw in writes]
        check(write_scores[-1].passed == grade.passed, "final grade mismatch")
        expected = []
        seen = None
        turns = reply["actions"]
        for index, e in enumerate(r["events"]):
            if e["tool"] == "write" and e["success"]:
                seen = turns[index][1], e["content"]
            if (
                mode == "checked"
                and e["tool"] == "read"
                and e.get("file") == "result.json"
                and seen
                and turns[index][1] > seen[0]
            ):
                verified = reply["read_digests"].get(str(index)) == digest(
                    seen[1].removesuffix("\n")
                )
                expected.append(policy.tools[k.case].inspect(seen[1] if verified else None))
                read_scores.append(
                    bundle.score(k, grade.contract, seen[1]).passed if verified else None
                )
        for n in source.call_numbers:
            if n in by_call:
                flags.append(by_call.pop(n))
        check(flags == expected, "readback versus tool response mismatch")
        source.usage = {k: r[k] for k in ("calls", "input", "output", "seconds", "micro_cny")}
        grade.usage = source.usage
        rows.append(
            (
                grade,
                source,
                {
                    "mode": mode,
                    "key": asdict(k),
                    "first_pass": first.passed,
                    "write_pass": [score.passed for score in write_scores],
                    "read_scores": read_scores,
                    "feedback_requests": [
                        n
                        for n in source.call_numbers
                        if any(f["request"] == n for f in group_flags)
                    ],
                    "passed": grade.passed,
                    "trace": grade.trace,
                    "failed_actions": source.execution["failed_actions"],
                    "errors": [
                        {"index": i, "tool": e["tool"], "file": e.get("file")}
                        for i, e in enumerate(r["events"])
                        if not e["success"]
                    ],
                    "fields": grade.fields,
                    "extra": grade.extra,
                    "initial_to_final": first.changes_to(grade),
                    "feedback": flags,
                    "reads": source.execution["readback"],
                    "changed": source.execution["changed_after_read"],
                    "route": source.route,
                    "delivery": source.delivery,
                    "usage": source.usage,
                    "call_numbers": source.call_numbers,
                },
            )
        )
    check(not by_call, "unmatched feedback")
    return rows, ids


def overview(rows):
    # P1 stability uses case id. Keep the two Skill settings as separate repeat pairs.
    grades = [
        replace(g, key=replace(g.key, case=encode([g.key.business, g.key.candidate, g.key.case])))
        for g, _, _ in rows
    ]
    checked = [r for r in rows if any(f["status"] == "flagged" for f in r[2]["feedback"])]
    return {
        "business": dm.quality(grades, 2),
        "cost": dm.cost(grades, True, "D"),
        "routing": dm.routing([(ev.route, g.passed) for g, ev, _ in rows if ev.route])
        if any(ev.route for _, ev, _ in rows)
        else None,
        "execution": dm.execution([ev.execution for _, ev, _ in rows]),
        "delivery": dm.consistency([(ev.delivery, g.passed) for g, ev, _ in rows]),
        "first_pass": sum(r["first_pass"] for _, _, r in rows),
        "within_fixed": sum(not r["first_pass"] and g.passed for g, _, r in rows),
        "within_harmed": sum(r["first_pass"] and not g.passed for g, _, r in rows),
        "feedback": dict(Counter(f["status"] for _, _, r in rows for f in r["feedback"])),
        "flagged_trials": len(checked),
        "flagged_correct_reads": sum(
            f["status"] == "flagged" and ok is True
            for _, _, r in rows
            for f, ok in zip(r["feedback"], r.get("read_scores", ()), strict=True)
        ),
        "clear_wrong_reads": sum(
            f["status"] == "clear" and ok is False
            for _, _, r in rows
            for f, ok in zip(r["feedback"], r.get("read_scores", ()), strict=True)
        ),
        "within_fixed_fields": sum(len(r.get("initial_to_final", ([], []))[0]) for _, _, r in rows),
        "within_harmed_fields": sum(
            len(r.get("initial_to_final", ([], []))[1]) for _, _, r in rows
        ),
        "flagged_final_correct": sum(g.passed for g, _, _ in checked),
        "flagged_changed": sum(r["changed"] for _, _, r in checked),
    }


def compare(rows):
    arms = {m: {g.key: (g, e, r) for g, e, r in rows if r["mode"] == m} for m in MODES}
    check(
        len(rows) == 3 * len(arms["baseline"])
        and all(a.keys() == arms["baseline"].keys() for a in arms.values()),
        "unpaired trials",
    )
    results = {m: overview(list(a.values())) for m, a in arms.items()}
    diffs = {}
    for a, b in combinations(MODES, 2):
        pairs = [(g, arms[b][k][0]) for k, (g, _, _) in arms[a].items()]
        changes = []
        for x, y in pairs:
            gained, lost = x.changes_to(y)
            if x.passed != y.passed or gained or lost:
                changes.append(
                    {
                        "key": asdict(x.key),
                        "before": x.passed,
                        "after": y.passed,
                        "gained": gained,
                        "lost": lost,
                    }
                )
        # A task can have four observations. Do not count these as independent questions.
        delta = Counter()
        for x, y in pairs:
            delta[x.key.business, x.key.case] += int(y.passed) - int(x.passed)
        diffs[f"{a}_to_{b}"] = {
            **pair_metrics(pairs),
            "changes": changes,
            "net_questions": {
                "better": sum(v > 0 for v in delta.values()),
                "worse": sum(v < 0 for v in delta.values()),
                "same": sum(v == 0 for v in delta.values()),
            },
        }
    return {"arms": results, "comparisons": diffs}


def check_contract(src, plan):
    """Only a byte-identical archived run can be regraded across runtime revisions."""
    current = rr.plan(plan["size"])
    if plan == current:
        return
    check(
        plan.keys() == current.keys()
        and plan["runtime"].keys() == current["runtime"].keys()
        and {**plan, "runtime": current["runtime"]} == current,
        "frozen execution contract changed",
    )
    # Read the repository's receipt manifest, never one supplied by the caller.
    manifest = {
        path: sha
        for sha, path in (
            line.split("  ", 1) for line in (rr.OUT / "sha256.txt").read_text().splitlines()
        )
    }
    prefix = rr.OUT.relative_to(rr.ROOT)
    files = ["plan.json", "started.json", "finished.json"]
    files.extend(
        f"{name}/{mode}/{part}"
        for name in rr.NAMES
        for mode in MODES
        for part in ("agent.json", "feedback.json", "ledger.jsonl", "provider.json", "replies.json")
    )
    for filename in files:
        path = src / filename
        check(
            path.is_file() and hashed(path) == manifest.get(str(prefix / filename)),
            "unverified historical receipt",
        )


def audit(src):
    plan = load(src / "plan.json")
    end = load(src / "finished.json")
    live = end["live"]
    check(fingerprint(plan) == end["plan_sha"], "plan mismatch")
    if live:
        check(
            load(src / "started.json") == {"plan_sha": fingerprint(plan), "limits": plan["limits"]},
            "wrong starting limits",
        )
    check_contract(src, plan)
    rows = []
    receipts = []
    for name in rr.NAMES:
        bundle = rr.bundle_for(name, plan["size"])
        for mode in MODES:
            batch, ids = group_rows(src / name / mode, bundle, mode, plan, live)
            rows.extend(batch)
            receipts.extend(ids)
    totals = usage_totals([r[0] for r in rows])
    check(
        len({g.trace for g, _, _ in rows}) == len(rows) == plan["expected_trials"],
        "incomplete file coverage",
    )
    check(all(totals[k] == end[k] for k in ("calls", "micro_cny")), "wrong total")
    check(
        len(set(receipts)) == len(receipts) == (totals["calls"] if live else 0), "provider coverage"
    )
    rr.OPTIONS[plan["size"]].check(totals["calls"], totals["micro_cny"])
    by_name = {name: compare([r for r in rows if r[0].key.business == name]) for name in rr.NAMES}
    by_skill = {arm: compare([r for r in rows if r[0].key.candidate == arm]) for arm in "CD"}
    scope = {
        (name, c["case"]): c["positive"] for name, t in plan["tasks"].items() for c in t["cases"]
    }
    strata = {
        label: compare([row for row in rows if scope[row[0].key.business, row[0].key.case] is pos])
        for label, pos in (("in_scope", True), ("out_of_scope", False))
    }
    overall = compare(rows)
    summary = {
        "complete": True,
        "live": live,
        "trials": len(rows),
        "totals": totals,
        "plan_sha": fingerprint(plan),
        "overall": overall["arms"],
        "comparisons": overall["comparisons"],
        "by_business": by_name,
        "by_skill": by_skill,
        "by_scope": strata,
    }
    return summary, [r[2] for r in rows]


def paired_table(rows, path):
    """One line per matched task, repeat and Skill setting, without answer text."""
    grouped = {}
    for row in rows:
        key = row["key"]
        index = key["business"], key["case"], key["candidate"], key["repeat"]
        grouped.setdefault(index, {})[row["mode"]] = row
    with path.open("w", newline="") as handle:
        table = csv.writer(handle, delimiter="\t", lineterminator="\n")
        table.writerow(
            [
                "业务",
                "题号",
                "Skill 条件",
                "遍次",
                *[
                    f"{mode} {label}"
                    for label in (
                        "初稿正确",
                        "交付正确",
                        "正确字段数",
                        "回读状态",
                        "回复状态",
                        "估算元",
                    )
                    for mode in MODES
                ],
                "校验告警次数",
                "校验提示",
            ]
        )
        for index, items in sorted(grouped.items()):
            group = [items[m] for m in MODES]
            flags = [f for f in items["checked"]["feedback"] if f["status"] == "flagged"]
            table.writerow(
                [
                    *index,
                    *[int(r["first_pass"]) for r in group],
                    *[int(r["passed"]) for r in group],
                    *[sum(v == "correct" for v in r["fields"].values()) for r in group],
                    *[r["reads"] for r in group],
                    *[r["delivery"]["status"] for r in group],
                    *[f"{r['usage']['micro_cny'] / 1e6:.6f}" for r in group],
                    len(flags),
                    " / ".join(issue for f in flags for issue in f["issues"]),
                ]
            )


def export(src, out):
    out.mkdir(parents=True)
    try:
        summary, rows = audit(src)
    except Exception as exc:
        se.save(out / "integrity.json", {"complete": False, "error": type(exc).__name__})
        raise
    paired_table(rows, out / "pairs.tsv")
    se.save(out / "summary.json", summary)
    (out / "trials.jsonl").write_text("".join(encode(r) + "\n" for r in rows))
    se.save(
        out / "integrity.json",
        {
            "complete": True,
            "files": len(rows),
            "plan_sha": summary["plan_sha"],
            "summary_sha": hashed(out / "summary.json"),
            "pairs_sha": hashed(out / "pairs.tsv"),
            "trials_sha": hashed(out / "trials.jsonl"),
        },
    )
    print(summary["totals"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("src", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    export(args.src, args.out)
