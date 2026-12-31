"""Audit archived deliveries offline. No generated answers or inferred corrections."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.evaluation.agent_delivery import digest
from packages.evaluation.reliability import MODES, instruction
from packages.evaluation.skill_bundle import Bundle, encode, lines
from scripts import skill_dimensions
from scripts.delivery_policy import DeliveryPolicy
from scripts.skill_dimensions import check, hashed
from scripts.skill_eval import load, save


def summarize(rows):
    counts = {
        k: 0
        for k in (
            "flagged_wrong",
            "false_alert",
            "missed_wrong",
            "quiet_correct",
            "verified_readback",
            "changed_after_read",
            "conflicts",
            "consistent_but_incorrect",
            "flags_among_conflicts",
            "flags_among_consistent_but_incorrect",
            "format_only",
        )
    }
    for row in rows:
        flagged = row["check"]["status"] == "flagged"
        counts[row["outcome"]] += 1
        counts["verified_readback"] += row["readback"] == "verified"
        counts["changed_after_read"] += row["changed_after_read"]
        counts["format_only"] += row["check"]["status"] == "format_only"
        if row["reply_status"] == "conflict":
            counts["conflicts"] += 1
            counts["flags_among_conflicts"] += flagged
        if row["reply_status"] == "full_match" and not row["passed"]:
            counts["consistent_but_incorrect"] += 1
            counts["flags_among_consistent_but_incorrect"] += flagged
    return {"files": len(rows), "correct": sum(r["passed"] for r in rows), **counts}


def audit(policy, evidence, replies):
    files = [e for e in evidence if e["grade"]["key"]["candidate"] in ("C", "D")]
    # Inspect the final bytes in isolation before joining with outcomes.
    verdicts = [policy.tools[e["grade"]["key"]["case"]].inspect(e["answer"]) for e in files]
    for e, verdict in zip(files, verdicts, strict=True):
        g = e["grade"]
        key = g["key"]
        arm = {"C": "A", "D": "B"}[key["candidate"]]
        reply = replies[f"{key['business']}/{arm}/{key['case']}/{key['repeat']}"]
        check(
            g["source"] == "verified_write"
            and g["status"] == "scored"
            and verdict["file_sha256"] == reply["file_sha256"],
            "unverified file",
        )
        if verdict["status"] == "flagged":
            outcome = "false_alert" if g["passed"] else "flagged_wrong"
        else:
            outcome = "quiet_correct" if g["passed"] else "missed_wrong"
        yield {
            "key": g["key"],
            "subject_sha": e["subject_sha"],
            "passed": g["passed"],
            "fields": g["fields"],
            "extra": g["extra"],
            "reply_status": e["delivery"]["status"],
            "readback": e["execution"]["readback"],
            "changed_after_read": e["execution"]["changed_after_read"],
            "check": verdict,
            "outcome": outcome,
        }


def run(pack, out, *, reference, history=None, simulated=None):
    bundle = Bundle(pack)
    path = pack / "checks.yaml"
    check(not path.is_symlink(), "checks.yaml must be local")
    policy = DeliveryPolicy.bind("checked", bundle.tasks, path.read_bytes().decode())
    plan = {
        "business": bundle.config.business,
        "pack": bundle.manifest,
        "checks_sha": policy.checks_sha,
        "instructions": {m: digest(instruction(m)) for m in MODES},
        "source": "historical" if history else "scripted",
        "planned_files": 2 * len(bundle.items) * bundle.config.repeats,
    }
    out.mkdir(parents=True, exist_ok=False)
    try:
        with TemporaryDirectory() as t:
            root = Path(t) / "verified"
            skill_dimensions.run(
                pack, root, history=history, simulated=simulated, lock=reference / "sources.json"
            )
            check(load(root / "integrity.json")["complete"], "incomplete source")
            plan["p1"] = {p.name: hashed(p) for p in sorted(root.iterdir())}
            check(
                all(v == hashed(reference / k) for k, v in plan["p1"].items()), "P1 report mismatch"
            )
            rows = list(
                audit(
                    policy,
                    lines(root / "evidence.jsonl"),
                    load((history or simulated) / "replies.json"),
                )
            )
        check(len(rows) == plan["planned_files"], "missing agent files")
        check(
            hashed(path) == policy.checks_sha
            and all(hashed(pack / k) == v for k, v in bundle.manifest.items()),
            "pack changed",
        )
    except Exception as err:
        save(out / "integrity.json", {"complete": False, "plan": plan, "error": type(err).__name__})
        raise
    summary = {
        "kind": "offline_final_file_check",
        "model_requests": 0,
        "micro_cny": 0,
        "observed_effect": None,
        "total": summarize(rows),
        "agents": {
            arm: summarize([r for r in rows if r["key"]["candidate"] == arm]) for arm in ("C", "D")
        },
    }
    (out / "trials.jsonl").write_text("".join(encode(r) + "\n" for r in rows))
    save(out / "summary.json", summary)
    save(
        out / "integrity.json",
        {
            "complete": True,
            "plan": plan,
            "files": len(rows),
            "trials_sha": hashed(out / "trials.jsonl"),
            "summary_sha": hashed(out / "summary.json"),
        },
    )
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("pack", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--reference", required=True, type=Path)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--archive", type=Path)
    source.add_argument("--simulation", type=Path)
    a = p.parse_args()
    print(
        encode(
            run(a.pack, a.out, reference=a.reference, history=a.archive, simulated=a.simulation)[
                "total"
            ]
        )
    )
