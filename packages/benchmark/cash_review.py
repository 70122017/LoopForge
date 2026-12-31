"""Read-only paired rescoring. No model credentials, requests or re-selection."""

import json
from collections import Counter, defaultdict

from packages.benchmark.cash_receipts import (
    ARCHIVE,
    MODEL,
    PREFIX_HASH,
    PREFIX_SIZE,
    CashMeter,
    plan,
    require,
)
from packages.benchmark.materials import digest, load
from packages.evaluation.graders import Grader
from packages.optimizers.skillopt_review import UnsafeEdit, check_protected

FROZEN = "50a911531b86316a6a267b2412d98a18297b3786f5d0a845199e7588e4f17b58"
SPLITS = {"train": "D", "validation": "V", "locked_test": "T"}


def delta(before, after):
    require(before.keys() == after.keys(), "unpaired cases")
    return {
        "fixed": [i for i in before if after[i]["ok"] > before[i]["ok"]],
        "lost": [i for i in before if after[i]["ok"] < before[i]["ok"]],
        "lost_checks": {
            i: sorted(diff)
            for i in before
            if (diff := set(before[i]["checks"]) - set(after[i]["checks"]))
        },
    }


def review(record):
    p = record["plan"]
    require(digest(p) == digest(plan()) == FROZEN, "protocol drift")
    body = p["body"]
    grader = Grader(**body["grader"])
    cases = {}
    groups = defaultdict(list)
    for case in body["test_cases"]:
        split = case["partition"]
        ident = f"{SPLITS[split]}{len(groups[split]) + 1:02d}"
        groups[split].append(ident)
        cases[case["question"]] = (ident, case)
    trace = record["report"]["candidate_comparison"]["search"]
    require(
        trace["selection"] == "skillopt.evaluate_gate:hard" and trace["evidence_version"] == 1,
        "unexpected adapter",
    )
    versions = record["versions"]
    original = body["prompt_content"]

    def text(cid):
        return versions[str(cid)] if cid is not None else original

    first = winner = None
    steps = []
    batches = {(b["candidate_id"], b["partition"]): b for b in trace["batches"]}
    for a in trace["attempts"]:
        require(a["parent_candidate_id"] == winner, "parent changed")
        cid = a.get("candidate_id")
        accepted = a["decision"] == "accepted"
        require(
            accepted == (a.get("upstream_action") in ("accept", "accept_new_best")), "gate changed"
        )
        if accepted:
            winner = cid
            if first is None:
                first = cid
        steps.append(
            {
                "round": a["round"],
                "parent": a["parent_candidate_id"],
                "candidate": cid,
                "action": a.get("upstream_action", a["decision"]),
                "retained": winner,
                "candidate_scores": [
                    sum(batches[cid, s]["scores"]) for s in ("train", "validation")
                ]
                if cid is not None
                else None,
                "retained_scores": [
                    sum(batches[winner, s]["scores"]) for s in ("train", "validation")
                ],
                "site_regression_passed": a.get("site_regression_passed"),
            }
        )
    frozen = record["frozen"]
    require(
        frozen["original"] == original
        and frozen["first_accepted"] == text(first)
        and frozen["final_retained"] == text(winner),
        "frozen texts differ",
    )
    meter = CashMeter(ARCHIVE.parent, p)
    protection_error = None
    try:
        check_protected(original, frozen["once"], body["optimizer"]["protected_text"])
    except UnsafeEdit as exc:
        protection_error = str(exc)
    require(record["once_protection_error"] == protection_error, "unreported format violation")
    usage = defaultdict(Counter)
    answers = defaultdict(dict)
    seen_once = False
    locked = False
    calls = Counter()
    retries = []
    prior = record["prior_calls"]
    if prior:
        prefix = [
            {k: v for k, v in row.items() if k not in ("arm", "messages", "format_error")}
            for row in record["receipts"][:prior]
        ]
        require(prior == PREFIX_SIZE and digest(prefix) == PREFIX_HASH, "changed prefix")
    for n, r in enumerate(record["receipts"], 1):
        arm, role = r["arm"], r["role"]
        temp, limit = p["settings"][role]
        data = {
            "model": MODEL,
            "temperature": float(temp) if arm == "site" else temp,
            "max_tokens": limit,
            "messages": r["messages"],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
        }
        require(
            r["n"] == n and r["model"] == MODEL and digest(data) == r["request_sha256"],
            f"request drift {n}",
        )
        calls[role] += 1
        if r.get("format_error"):
            require(
                role == "optimizer"
                and arm == "site"
                and n < len(record["receipts"])
                and record["receipts"][n]["request_sha256"] == r["request_sha256"],
                "retry changed prompt",
            )
            try:
                json.loads(r["content"])
            except json.JSONDecodeError:
                retries.append(n)
            else:
                raise ValueError("valid optimizer result discarded")
        system, user = [m["content"] for m in r["messages"]]
        if role == "optimizer":
            require(
                not locked
                and not any(
                    q in user + system for q, (_, c) in cases.items() if c["partition"] != "train"
                ),
                "feedback leak",
            )
            if arm == "once":
                require(
                    not seen_once and system == p["editor"] and meter.evidence() == user,
                    "different evidence",
                )
                require(
                    json.loads(r["content"])["prompt"].strip() == frozen["once"], "once modified"
                )
                require(
                    all(
                        q in user and c["expected_answer"] in user
                        for q, (_, c) in cases.items()
                        if c["partition"] == "train"
                    ),
                    "missing development input or reference",
                )
                seen_once = True
                stage = "once"
            else:
                require(not seen_once, "post-baseline optimization")
                stage = "skillopt"
        else:
            ident, case = cases[user]
            split = case["partition"]
            if split == "locked_test":
                require(seen_once and system in frozen.values(), "not frozen")
                locked = True
                stage = "test:" + next(k for k, v in frozen.items() if v == system)
                key = ("test", system)
            else:
                require(not locked, "training after test")
                require(
                    arm == "site" or (arm == "once" and seen_once and system == frozen["once"]),
                    "wrong arm",
                )
                stage = (
                    "shared"
                    if arm == "site" and system == original
                    else "skillopt"
                    if arm == "site"
                    else "once"
                )
                key = (arm, system)
            require(ident not in answers[key], "duplicate execution")
            result = r["content"]
            expected = case["expected_answer"]
            answers[key][ident] = {
                "ok": int(grader.grade(result, expected)[0]),
                "wrong": grader.wrong_fields(result, expected),
                "checks": sorted(grader.passed_checks(result, expected)),
            }
        usage[stage].update(
            calls=1,
            optimizer_calls=int(role == "optimizer"),
            input=r["input"],
            output=r["output"],
            ms=r["elapsed_ms"],
            micro_cny=2 * r["input"] + 8 * r["output"],
        )
        meter.receipts.append(r)
    require(
        calls.total() <= 361
        and calls["target"] <= 320
        and calls["optimizer"] <= 41
        and sum(v["micro_cny"] for v in usage.values())
        == record["cost_micro_cny_upper"]
        <= 2_000_000,
        "budget",
    )
    for (cid, split), b in batches.items():
        require(
            [answers["site", text(cid)][i]["ok"] for i in groups[split]] == b["scores"],
            "website score drift",
        )
    scores = {}
    wrong = {}
    held = {}
    for name, version in frozen.items():
        held[name] = answers["test", version]
        dev = answers["once" if name == "once" else "site", version]
        require(
            set(held[name]) == set(groups["locked_test"])
            and set(dev) == set(groups["train"] + groups["validation"]),
            "incomplete",
        )
        scores[name] = [
            sum((held[name] if s == "locked_test" else dev)[i]["ok"] for i in ids)
            for s, ids in groups.items()
        ]
        wrong[name] = {i: r["wrong"] for i, r in held[name].items() if not r["ok"]}
    changes = {k: delta(held["original"], held[k]) for k in frozen if k != "original"}
    families = defaultdict(Counter)
    for ident, case in cases.values():
        if case["partition"] == "locked_test":
            families[case["family_id"]].update({k: t[ident]["ok"] for k, t in held.items()})
    for v in changes.values():
        v["score_pass"] = bool(v["fixed"] and not v["lost"] and not v["lost_checks"])
    if winner is not None:
        require(
            json.loads(record["report"]["summary"])["locked_test_passed"]
            == changes["final_retained"]["score_pass"],
            "website verdict drift",
        )
    return {
        "steps": steps,
        "scores": scores,
        "wrong": wrong,
        "by_family": dict(families),
        "vs_original": changes,
        "vs_once": delta(held["once"], held["final_retained"]),
        "vs_first": delta(held["first_accepted"], held["final_retained"]),
        "usage": dict(usage),
        "calls": calls,
        "retried_receipts": retries,
        "once_protection_error": protection_error,
        "resumed_wall_seconds": record["elapsed_seconds"],
    }


def receipt_audit(record):
    """Export only paired counts, lost check names and non-overlapping cost buckets."""
    from packages.benchmark.cash_direct import usage as summarize

    audit = review(record)
    groups = {"site": [], "once": [], "extra": [], "failed": []}
    for row in record["receipts"]:
        groups["failed" if row.get("format_error") else row["arm"]].append(row)
    costs = {key: summarize(rows) for key, rows in groups.items()}
    report = record["report"]
    site = report["resource_consumption"]
    require(
        costs["site"]["calls"] == site["target_calls"] + site["optimizer_calls"]
        and costs["site"]["edits"] == site["optimizer_calls"]
        and costs["site"]["tokens"] == site["total_tokens"]
        and sum(g["micro_cny"] for g in costs.values()) == record["cost_micro_cny_upper"],
        "report usage drift",
    )
    changes = audit["vs_original"]["final_retained"]
    key = digest([report, record["frozen"]["original"], record["frozen"]["final_retained"]])
    return {
        key: {
            "costs": costs,
            "first_correct": audit["scores"]["first_accepted"][2],
            "vs_first": {
                "fixed": len(audit["vs_first"]["fixed"]),
                "regressed": len(audit["vs_first"]["lost"]),
            },
            "fixed": len(changes["fixed"]),
            "regressed": len(changes["lost"]),
            "lost_checks": changes["lost_checks"],
        }
    }


if __name__ == "__main__":
    print(json.dumps(review(load(ARCHIVE)), ensure_ascii=False, indent=2))
