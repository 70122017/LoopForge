"""Audit archived Rewrite development data only. No API, training or re-selection."""

import argparse
import gzip
import json
from collections import Counter
from pathlib import Path

from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write

ROOT = Path(__file__).resolve().parents[2] / "docs/checkpoints"
REPORT = ROOT / "2026-12-27/rewrite-notes.json"

# Human review of specific archived strings, NOT an evaluator. Numbered by first
# occurrence within each run. Leave ambiguous, process and mixed claims ungraded.
# For errors, give one counterexample in that business's frozen development data.
REVIEW = {
    "1c": ("5f5124652073400f", [1, 3, 5, 7, 8, 9, 10], {2: "D17", 4: "D17"}),
    "1p": (
        "0508653290158084",
        [2, 3, 4, 5, 9, 10, 12, 20, 21, 23],
        {6: "D13", 11: "D13", 13: "D22", 15: "D22", 17: "D13", 22: "D22"},
    ),
    "2c": (
        "869fa4b880a4b1a2",
        [1, 3, 4, 6, 7, 8, 10, 11, 13, 14, 15, 17, 19, 20, 21, 23, 24, 26, 29, 30, 31, 33],
        {2: "D07", 9: "D12", 12: "D07"},
    ),
    "2p": ("5b9e1ec2af8afe42", [3], {1: "D21", 2: "D09"}),
    "3c": ("36190f7582f0ed67", [], {}),
    "3p": ("a44fb6b13ecd444c", [], {}),
    "4c": ("bcaffbbc220e882f", [2, 3, 5, 6, 7, 8, 11, 12, 14, 16], {17: "D17"}),
    "4p": ("5553180e80637203", [1, 3, 4, 6, 8], {2: "D22", 5: "D22", 7: "D22", 9: "D21"}),
}

# Explicit meaning checks for non-verbatim *accepted* transitions of reviewed
# valid reminders. Key is old id, value is the new id covering the old claim.
PARAPHRASES = {("4c", 6): {2: 14, 3: 15, 5: [16, 17], 7: 14, 8: 16, 11: 16, 12: 14}}


def training(task, run):
    dev = {k: v for k, v in task["cases"].items() if v["partition"] == "train"}
    require(set(dev) == {f"D{i:02}" for i in range(1, 25)}, "development split")
    answers = {i: json.loads(q["expected_answer"]) for i, q in dev.items()}
    rows = iter(x for x in run["receipts"] if x["role"] == "target" and x["phase"] == "train")
    batches = {}
    for b in run["trace"]["batches"]:
        if b["partition"] != "train":
            continue
        ids = tuple(b["execution_ids"])
        rr = [next(rows) for _ in ids]
        require(
            len(rr) == 24 and {x["case"] for x in rr} == set(dev) and ids not in batches,
            "batch drift",
        )
        require(len({x["system_sha"] for x in rr}) == 1, "mixed systems")
        failed = []
        for row in rr:
            expected = answers[row["case"]]
            actual = json.loads(row["content"])
            failed.extend(
                row["case"] + "/" + k for k in expected if digest(actual[k]) != digest(expected[k])
            )
        batches[ids] = {
            "version": b["version_id"],
            "candidate": b["candidate_id"],
            "sha": rr[0]["system_sha"],
            "receipts": [rr[0]["n"], rr[-1]["n"]],
            "wrong": sorted(failed),
        }
    require(next(rows, None) is None, "unused training rows")
    return batches, answers


def inspect(key, task, run):
    from skillopt.optimizer import appendix, skill_aware
    from skillopt.utils import extract_json

    stamp, good, bad = REVIEW[key]
    trace = run["trace"]
    require(
        trace["skill_aware"] and trace["consolidate_threshold"] == 0, "unexpected configuration"
    )
    batches, answers = training(task, run)
    catalog = {}

    def notes(text):
        return [
            catalog.setdefault(x, len(catalog) + 1) for x in appendix.extract_appendix_notes(text)
        ]

    working = appendix.inject_empty_appendix_field(task["seed"])
    best = task["seed"]
    parent = None
    seen = set()
    history = []
    for e in trace["attempts"]:
        n = e["round"]
        ids = tuple(e["development_execution_ids"])
        b = batches[ids]
        cached = ids in seen
        seen.add(ids)
        require(
            e["parent_candidate_id"] == b["candidate"] == parent
            and e["parent_version_id"] == b["version"]
            and b["sha"] == digest(working)
            and digest(working.encode()) == e["rewrite"]["parent_sha256"],
            "working drift",
        )
        before = notes(working)
        op = [x for x in run["receipts"] if x["role"] == "optimizer" and x["step"] == n]
        raw = []
        sources = []
        for x, y in zip(op, e["calls"], strict=True):
            if y["stage"] == "analyst":
                parsed = extract_json(x["content"]) or {}
                incoming = skill_aware.extract_appendix_notes(parsed)
                require(incoming == y.get("appendix_notes", []), "reflection drift")
                raw.extend(incoming)
                if incoming:
                    sources.append({"receipt": x["n"], "side": y["source"], "notes": incoming})
        require(e["calls"][-1]["stage"] == "rewrite", "missing rewrite")
        parsed = extract_json(op[-1]["content"]) or {}
        body = str(parsed.get("new_skill", "")).rstrip()
        candidate = body + "\n" if body else None
        require(
            (digest(candidate.encode()) if candidate else None) == e["rewrite"]["candidate_sha256"],
            "rewrite drift",
        )
        proposed = notes(candidate) if candidate else None
        action = e.get("upstream_action")
        cid = e.get("candidate_id")
        scored = None
        if cid is not None:
            require(
                candidate == run["versions"][str(cid)] and action in ("accept_new_best", "reject"),
                "candidate drift",
            )
            (batch,) = [
                (i, v)
                for i, v in batches.items()
                if v["candidate"] == cid and v["sha"] == digest(candidate)
            ]
            seen.add(batch[0])
            scored = batch[1]
        else:
            require(
                action is None
                and e["decision"] == ("unsafe_edit" if candidate else "skip_no_rewrite"),
                "unexpected interruption",
            )
        if action == "accept_new_best":
            best = working = candidate
            parent = cid
        blocked = e["decision"] == "unsafe_edit"
        if not blocked and raw:
            working = appendix.append_to_appendix_field(working, raw)
        after = None if blocked else notes(working)
        for check in e.get("appendix_checks", []):
            if check["stage"] == "flush":
                require(check["after"] == appendix.extract_appendix_notes(working), "flush drift")
        covered = PARAPHRASES.get((key, n), {})
        if action == "accept_new_best":
            require(
                (set(before) & set(good)) - set(proposed) == set(covered)
                and all(
                    set(v if isinstance(v, list) else [v]) <= set(proposed)
                    for v in covered.values()
                ),
                "unreviewed disappearance",
            )
        history.append(
            {
                "step": n,
                "proposal_receipts": [x["n"] for x in op[:-1]],
                "decision": e["decision"],
                "official": action,
                "working": before,
                "development": b,
                "cache": cached,
                "selected": [
                    {"title": s["title"], "instruction": s["instruction"]}
                    for s in e["selected_suggestions"]
                ],
                "rewrite_receipt": op[-1]["n"],
                "candidate": proposed,
                "removed": [i for i in before if i not in proposed] if candidate else None,
                "block_absent": not appendix.has_appendix_field(candidate) if candidate else None,
                "candidate_development": scored,
                "retained": notes(best),
                "retained_id": parent,
                "reflections": sources,
                "after_flush": after,
                "meaning_retained": {str(i): j for i, j in covered.items()},
            }
        )
    require(
        seen == set(batches) and run["retained"] == parent and run["versions"][str(parent)] == best,
        "incomplete chain",
    )
    require(
        digest(list(catalog))[:16] == stamp and set(good).isdisjoint(bad), "review catalog changed"
    )
    return {
        "adapter": trace.get("adapter_protocol"),
        "steps": history,
        "notes": [
            {
                "id": i,
                "text": x,
                "review": "supported" if i in good else "conflict" if i in bad else "ungraded",
                "counterexample": bad.get(i),
            }
            for x, i in catalog.items()
        ],
        "development_reference": answers,
        "counterexamples": {
            case: task["cases"][case]["question"] for case in sorted(set(bad.values()))
        },
    }


def audit():
    paths = {}
    for j in range(1, 5):
        with gzip.open(ROOT / f"2026-12-25/rewrite-0{j}/receipts.json.gz") as f:
            archive = json.load(f)
        for name in ("course", "print"):
            paths[str(j) + name[0]] = inspect(
                str(j) + name[0],
                archive["plan"]["tasks"][name],
                archive["results"][name]["search"]["rewrite"],
            )
    counts = Counter()
    for path in paths.values():
        good = {x["id"] for x in path["notes"] if x["review"] == "supported"}
        bad = {x["id"] for x in path["notes"] if x["review"] == "conflict"}
        counts.update(x["review"] for x in path["notes"])
        for s in path["steps"]:
            counts[s["decision"]] += 1
            if s["candidate"] is None:
                continue
            if s["working"]:
                counts["with_old_notes"] += 1
                if s["removed"]:
                    counts["block_lost" if s["block_absent"] else "old_text_changed"] += 1
            if bad.intersection(s["working"]):
                counts["with_flagged_old_notes"] += 1
                if bad.intersection(s["removed"]):
                    counts["flagged_text_removed"] += 1
                    counts["flagged_removed_" + s["decision"]] += 1
            if s["official"] == "accept_new_best":
                counts["conflict_seen"] += len(bad.intersection(s["working"]))
                counts["conflict_verbatim"] += len(bad.intersection(s["working"], s["candidate"]))
                counts["supported_seen"] += len(good.intersection(s["working"]))
                counts["supported_verbatim"] += len(good.intersection(s["working"], s["candidate"]))
                counts["supported_paraphrase"] += len(s["meaning_retained"])
    return {
        "scope": "Archived Rewrite only. Per-run note ids. Human labels are partial. Training errors only.",
        "counts": dict(counts),
        "runs": paths,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    result = audit()
    if args.export:
        write(REPORT, result)
    require(digest(load(REPORT)) == digest(result), "report drift")
    print(result["counts"])


if __name__ == "__main__":
    main()
