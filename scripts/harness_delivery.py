"""Reconcile Agent claims and routing against immutable delivery evidence. Offline only."""

import argparse
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.evaluation.agent_delivery import routing_label
from scripts import harness_round as run
from scripts.harness_check import audit
from scripts.harness_smoke import FIXTURES, GUIDE

h = run.h
OUT = h.BASE / "harness-delivery-01"
TURN_SHA = "d928ffb75fdc0adf4c96a91dacc0f50dd6f49b87cd287f46b6ae544e3f9f14fa"


def attach_turns(records, replies, turns):
    by_trace = {row["trace_sha"]: row for row in turns}
    if len(by_trace) != len(turns) or len(records) != len(turns):
        raise ValueError("incomplete or duplicate message evidence")
    enriched = {}
    for record in records:
        uid = h.report.trial_id(record)
        evidence = by_trace.pop(record["trace_sha"], None)
        if not evidence or (
            evidence["case"],
            evidence["arm"],
            evidence["repeat"],
            evidence["positive"],
        ) != (
            record["case"],
            {"A": "C", "B": "D"}[record["arm"]],
            record["repeat"],
            record["positive"],
        ):
            raise ValueError("message evidence from another trial")
        enriched[uid] = {**replies[uid], "actions": evidence["actions"]}
    return enriched


def inspect(records, replies, *, simulation):
    """Observe delivery without answers. Add routing targets and business outcomes afterwards."""
    expected = {
        (n, c[0], rep, arm): c[1]
        for n, spec in run.CASES.items()
        for c in spec["cases"]
        if not simulation or c[0] in FIXTURES
        for rep in (1, 2)
        for arm in "AB"
    }
    if len(records) != len(expected) or set(replies) != {h.report.trial_id(r) for r in records}:
        raise ValueError("incomplete trials")
    rows = []
    seen = set()
    for r in records:
        info = replies[h.report.trial_id(r)]
        key = (r["business"], r["case"], r["repeat"], r["arm"])
        if key not in expected or not r["trace_sha"] or r["trace_sha"] in seen:
            raise ValueError("duplicate or unknown trial")
        seen.add(r["trace_sha"])
        outcome = h.delivery.check_delivery(
            r["events"], r["case"], r["trace_sha"], info, skill_available=r["arm"] == "B"
        )
        if outcome["delivery"]["status"] in {"digest_mismatch", "unverified"}:
            raise ValueError("unverified file")
        positive = expected.pop(key)
        if (
            positive is not r["positive"]
            or r["blocked"]
            or r["error"]
            or r["reward"]["input_preserved"] != 1
        ):
            raise ValueError("invalid original trial")
        rows.append(
            {
                "arm": {"A": "C", "B": "D"}[r["arm"]],
                "business": r["business"],
                "case": r["case"],
                "repeat": r["repeat"],
                "trace_sha": r["trace_sha"],
                "positive": positive,
                "routing": routing_label(outcome["route"], positive),
                "file_pass": r["reward"]["overall"] == 1,
                **outcome,
            }
        )
    return rows


def summarize(rows, mode):
    route = Counter(r["routing"] for r in rows if r["route"] is not None)
    claims = Counter(r["delivery"]["status"] for r in rows)
    false = [r for r in rows if r["routing"] == "false_trigger"]

    def rate(num, den):
        return num / den if den else None

    return {
        "mode": mode,
        "trials": len(rows),
        "reply": dict(claims),
        "conflicting_fields": sum(len(r["delivery"].get("conflicts", {})) for r in rows),
        "consistent_but_incorrect": sum(
            r["delivery"]["status"] == "full_match" and not r["file_pass"] for r in rows
        ),
        "readback": dict(Counter(r["readback"] for r in rows)),
        "changed_after_read": sum(r["changed_after_read"] for r in rows),
        "routes": dict(route),
        "attempts": sum(r["route"]["attempts"] for r in rows if r["route"]),
        "load_precision": rate(route["loaded"], route["loaded"] + route["false_trigger"]),
        "load_recall": rate(route["loaded"], route["loaded"] + route["missed"]),
        "false_trigger_rate": rate(len(false), len(false) + route["not_triggered"]),
        "first_attempt": dict(Counter(r["route"]["timing"] for r in rows if r["route"])),
        "false_trigger_timing": dict(Counter(r["route"]["timing"] for r in false)),
        "passed_despite_false_trigger": sum(r["file_pass"] for r in false),
        "positive_pass_after_load": sum(
            r["routing"] == "loaded" and r["route"]["loaded_before_write"] and r["file_pass"]
            for r in rows
        ),
    }


def archive():
    reference, _, _, _ = run.frozen()
    _, summary = h.evaluate(run.OUT, cases=run.CASES, source=reference)
    if summary != h.load(run.OUT / "summary.json") or audit() != h.load(run.OUT / "audit.json"):
        raise ValueError("original review failed")
    path = run.OUT / "tool_turns.json"
    if h.report.sha(path.read_bytes()) != TURN_SHA:
        raise ValueError("message log drift")
    records = h.load(run.OUT / "agent.json")["records"]
    replies = attach_turns(records, h.load(run.OUT / "replies.json"), h.load(path))
    return inspect(records, replies, simulation=False)


def simulation(folder):
    data = h.load(folder / "agent.json")
    if h.load(folder / "settings.json") != {
        "mode": "simulation",
        "guidance": GUIDE,
        "model_requests": 0,
    }:
        raise ValueError("fixture mode or instructions changed")
    if (
        data["mode"] != "simulated"
        or data["failures"]
        or any(row["execution_status"] != "succeeded" for row in data["official"].values())
    ):
        raise ValueError("invalid fixture")
    rows = inspect(data["records"], h.load(folder / "replies.json"), simulation=True)
    for row in rows:
        if (
            row["readback"] != "verified"
            or row["delivery"]["status"] != "full_match"
            or row["changed_after_read"] != row["positive"]
            or not row["file_pass"]
            or row["routing"] in ("missed", "false_trigger")
            or (row["routing"] == "loaded" and row["route"]["timing"] != "after_input")
        ):
            raise ValueError("scripted workflow diverged")
    return rows


def save_simulation(work, folder):
    cases = {
        n: {**s, "cases": [c for c in s["cases"] if c[0] in FIXTURES]}
        for n, s in run.CASES.items()
    }
    with TemporaryDirectory() as tmp:
        for n in cases:
            name = run.s.build(Path(tmp), n, "B", snapshot=True, cases=cases, guidance=GUIDE)
            staged = work / f"{n}-B" / name
            for path in (Path(tmp) / name).rglob("*"):
                if path.is_file() and path.read_bytes() != (
                    staged / path.relative_to(Path(tmp) / name)
                ).read_bytes():
                    raise ValueError("staged simulation differs from scripted task")
    data = h.report.collect(work, False, arms="AB", cases=cases)
    replies = h.delivery.capture(work, data, include_actions=True)
    folder.mkdir(parents=True, exist_ok=False)
    h.save(folder / "agent.json", data)
    h.save(folder / "replies.json", replies)
    h.save(folder / "settings.json", {"mode": "simulation", "guidance": GUIDE, "model_requests": 0})


def export(folder, fixture):
    former = archive()
    simulated = simulation(fixture)
    folder.mkdir(parents=True, exist_ok=False)
    for name, rows in (("archive", former), ("simulation", simulated)):
        result = summarize(rows, name)
        h.save(folder / (name + ".json"), {"summary": result, "trials": rows})
        print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--workspace", type=Path)
    args = parser.parse_args()
    sample = OUT / "fixture"
    if args.workspace:
        sample = args.out.with_name(args.out.name + "-fixture")
        save_simulation(args.workspace, sample)
    export(args.out, sample)
