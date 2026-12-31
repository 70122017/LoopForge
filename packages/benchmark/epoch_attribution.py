"""Read-only review of the two historical training archives. Never imported by training."""

import json
from collections import Counter

from packages.benchmark import epoch_coverage, epoch_mechanisms, epoch_reflection
from packages.benchmark.epoch_study import GRADER, digest, events, require, score

REPORT = epoch_reflection.REPORT.with_name("loss-attribution.json")
NOTES = REPORT.with_name("loss-review.json")


def development(run, task):
    """Index actual train batches, including repeated IDs after adding a placeholder."""
    from skillopt.optimizer.slow_update import inject_empty_slow_update_field

    data = iter(x for x in run["receipts"] if x.get("phase") == "train")
    batches = {}
    for batch in run["trace"]["batches"]:
        if batch["partition"] != "train":
            continue
        cid = batch["candidate_id"]
        body = task["seed"] if cid is None else run["versions"][str(cid)]
        version = batch.get("version_id")
        if version is not None and version == run["trace"].get("placeholder_version_id"):
            body = inject_empty_slow_update_field(body)
        rows = {}
        for i in batch["case_ids"]:
            row = next(data)
            case = f"D{i:02}"
            require(row["case"] == case and row["system_sha"] == digest(body), "wrong train body")
            checks = score(GRADER, task["cases"][case], row["content"])["checks"]
            rows[case] = (row["n"], set(checks))
        key = (cid, version)
        require(key not in batches and len(rows) == 20, "ambiguous batch")
        batches[key] = rows
    return batches


def changes(parent, child):
    return {
        case: fields
        for case, (_, checks) in parent.items()
        if (fields := sorted(k[1:] for k in checks - child[case][1] if k.startswith("/")))
    }


def probes(task, name):
    """Only report blind spots of explicit, previously audited alternative rules."""
    read = epoch_coverage.course if name == "course" else epoch_coverage.printing
    counters = {}
    for case, row in task["cases"].items():
        require(case[0] in "DV", "unexpected partition")
        _, ref, rules = read(row["question"])
        require(ref == json.loads(row["expected_answer"]), "reference changed")
        for label, field, scope, pred, kind in rules:
            if scope and pred != ref[field]:
                counters.setdefault((label, field, kind), []).append(case)
    return counters


def review_event(run, event, task, batches, view, gate, note, counters):
    cid, pid = event["candidate_id"], event["parent_candidate_id"]
    parent_key = (pid, event["parent_version_id"])
    parent = batches[parent_key] if parent_key in batches else batches[pid, None]
    child = batches[next(k for k in batches if k[0] == cid)]
    final_key = next(k for k in batches if k[0] == run["retained"])
    end = batches[final_key]
    require(
        final_key[1] is None or final_key[1] != run["trace"].get("placeholder_version_id"),
        "working copy cannot stand in for the retained body",
    )
    lost = changes(parent, child)
    expected = {f"D{int(k):02}": sorted(v) for k, v in gate["dev_lost"].items()}
    require(lost == expected and sorted(lost) == view["development_loss"], "loss drift")
    require(gate["before"][0] < gate["after"][0] and view["accepted"], "gate drift")
    slow = "positions" in event
    step = event["round"]
    rows = []
    for group in note:
        require(group["quote"] in run["versions"][str(cid)], "review quote missing")
        for number in group["cases"]:
            case = f"D{number:02}"
            fields = lost[case]
            missing = [f for f in fields if "/" + f not in end[case][1]]
            require(sorted(view["still_lost_at_end"].get(case, [])) == missing, "recovery drift")
            sent = case in (view["next_failure"] or [])
            if sent:
                following = run["trace"]["attempts"][step]
                require(following["parent_candidate_id"] == cid, "feedback parent changed")
            relevant = [
                (label, kind, ids)
                for (label, field, kind), ids in counters.items()
                if field in fields and case in ids
            ]
            literal = [label for label, kind, _ in relevant if kind == "原文明示"]
            blind = [label for label, _, ids in relevant if not any(i[0] == "V" for i in ids)]
            labels = set(group["labels"])
            if literal:
                labels.add("A")
            if blind:
                labels.add("E")
            require(labels and labels <= set("ABCDEF"), "missing review")
            receipts = [d[case][0] for d in (parent, child, end)]
            answers = []
            for index in receipts:
                raw = run["receipts"][index - 1]
                require(raw["n"] == index and raw["case"] == case, "receipt number drift")
                answers.append(json.loads(raw["content"]))
            rows.append(
                {
                    "case": case,
                    "family": task["cases"][case]["family_id"],
                    "receipts_parent_child_final": receipts,
                    "values_parent_child_final": {
                        name: [answer.get(name) for answer in answers] for name in fields
                    },
                    "lost": fields,
                    "still_lost": missing,
                    "prior_analysis": "slow"
                    if slow
                    else ("success" if case in view["previous_success"] else "failure"),
                    "next_failure_step": step + 1 if sent else None,
                    "labels": sorted(labels),
                    "literal_conflicts": literal,
                    "validation_blind_probes": blind,
                }
            )
    require(sorted(r["case"] for r in rows) == sorted(lost), "incomplete or duplicate review")
    return {
        "parent": pid,
        "parent_version": event["parent_version_id"],
        "candidate": cid,
        "retained": run["retained"],
        "validation_correct": [gate["before"][0], gate["after"][0]],
        "validation_lost": gate["validation_lost"],
        "optimizer_receipts_by_step": {
            str(s): [r["n"] for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == s]
            for s in sorted(
                {step} | {r["next_failure_step"] for r in rows if r["next_failure_step"]}
            )
        },
        "rows": rows,
    }


def summarize(records):
    def counts(rows):
        sent = [r for r in rows if r["next_failure_step"]]
        return {
            "events": len(rows),
            "fields": sum(len(r["lost"]) for r in rows),
            "sent": len(sent),
            "unrecovered_after_feedback": sum(bool(r["still_lost"]) for r in sent),
            "unrecovered_total": sum(bool(r["still_lost"]) for r in rows),
        }

    out = {}
    for business in ("course", "print", "all"):
        rows = [
            r
            for k, v in records.items()
            if business == "all" or f"/{business}-" in k
            for r in v["rows"]
        ]
        out[business] = {
            **counts(rows),
            "overlapping": {
                label: counts([r for r in rows if label in r["labels"]]) for label in "ABCDEF"
            },
            "lost_fields": dict(Counter(f for r in rows for f in r["lost"])),
            "unique_cases": len({(r["family"], r["case"]) for r in rows}),
        }
    return out


def audit():
    notes = json.loads(NOTES.read_text())
    prior = json.loads(epoch_reflection.REPORT.read_text())
    records = {}
    for folder in epoch_reflection.ARCHIVES:
        archive = epoch_reflection.training_only(folder)
        reference = prior["archives"][folder.name]["proposals"]
        gates = epoch_mechanisms.inspect_training(archive)["proposals"]
        require(gates.keys() == reference.keys(), "candidate list drift")
        for name, result in archive["results"].items():
            task = archive["plan"]["tasks"][name]
            epoch_coverage.extract(archive, name)
            counters = probes(task, name)
            for tag, run in result["search"].items():
                batches = development(run, task)
                for e in events(run):
                    mode = "slow" if "positions" in e else "ordinary"
                    key = f"{name}-{tag}-{e['round']}-{mode}"
                    if e["decision"] != "accepted" or not gates[key]["dev_lost"]:
                        continue
                    pk = folder.name + "/" + key
                    records[pk] = review_event(
                        run, e, task, batches, reference[key], gates[key], notes[pk], counters
                    )
    require(notes.keys() == records.keys(), "wrong archive for review")
    return {"summary": summarize(records), "events": records}


if __name__ == "__main__":
    report = audit()
    if REPORT.exists():
        require(json.loads(REPORT.read_text()) == report, "report drift")
    else:
        REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(report["summary"])
