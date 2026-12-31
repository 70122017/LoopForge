"""Read-only diagnosis of SAR-01. Replays isolated trainers, never calls a provider."""

import argparse
import asyncio
import gzip
import json
import logging
import re
from collections import Counter

from packages.benchmark import epoch_review, sar_review, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_review import (
    UnsafeEdit,
    check_protected,
    contract_change,
    error_history,
    exact_pool_matches,
    proposal_identity,
    proposal_summary,
)

REPORT = sar_study.EVIDENCE.with_name("sar-diagnosis.json")
PROBES = {
    "course": ("D17", "D24", "V04", "V16"),
    "print": ("D21", "D23", "V13", "V16"),
}


def training_archive():
    with gzip.open(sar_study.EVIDENCE / "receipts.json.gz") as stream:
        record = json.load(stream)
    require(digest(record["plan"]) == digest(sar_study.protocol()), "changed protocol")
    for name, group in record["results"].items():
        record["plan"]["tasks"][name] = sar_study.training_task(record["plan"]["tasks"][name])
        group.pop("test")
        group.pop("frozen")
    return record


class TraceReplay(epoch_review.Replay):
    """Index the exact working text by execution and analyst inputs by receipt number."""

    def __init__(self, *args):
        super().__init__(*args)
        self.bodies = {}
        self.analysts = {}

    async def send(self, arm, role, allowed, request, send):
        item = self.source[len(self.rows)]
        response = await super().send(arm, role, allowed, request, send)
        system, user = [x["content"] for x in json.loads(request.content)["messages"]]
        if role == "target":
            require(digest(system) == item["system_sha"], "body drift")
            self.bodies[item["system_sha"]] = system
        else:
            for source, tag in [("failure", "Failed"), ("success", "Successful")]:
                marker = f"## {tag} Trajectories ("
                if marker in user:
                    ids = re.findall(r"### Trajectory \d+ \(id=(\d+)\)", user.split(marker)[1])
                    require(ids, "missing development examples")
                    self.analysts[item["n"]] = (source, [f"D{int(i) + 1:02}" for i in ids])
        return response


def observations(run, task):
    rows = iter(x for x in run["receipts"] if x["role"] == "target")
    by_execution, by_candidate = {}, {}
    for batch in run["trace"]["batches"]:
        scores, hashes = {}, set()
        for i, ok in zip(batch["case_ids"], batch["scores"], strict=True):
            row = next(rows)
            case = row["case"]
            require(case == list(task["cases"])[i - 1], "case drift")
            grade = sar_study.site.score(sar_study.site.GRADER, task["cases"][case], row["content"])
            require(grade["ok"] == ok, "score drift")
            scores[case] = grade["wrong"]
            hashes.add(row["system_sha"])
        require(len(hashes) == 1, "mixed batch")
        body = hashes.pop()
        by_execution[tuple(batch["execution_ids"])] = body, scores
        cid = batch["candidate_id"]
        if cid is None or body == digest(run["versions"][str(cid)]):
            # Working copies with new appendix notes never count as accepted versions.
            by_candidate.setdefault(cid, {}).setdefault(batch["partition"], scores)
    require(next(rows, None) is None, "unused answers")
    return by_execution, by_candidate


def trace_edits(event, receipts, analysts):
    raw, merges = [], []
    for call in event["calls"]:
        row = next(receipts)
        require(row["step"] == event["round"], "optimizer step drift")
        if call["stage"] not in {"analyst", "merge"}:
            continue
        if "response_issue" in call:
            source, ids = analysts[row["n"]]
            raw.append(
                {
                    "receipt": row["n"],
                    "source": source,
                    "cases": ids,
                    "edits": [],
                    "response_issue": call["response_issue"],
                }
            )
            continue
        data = json.loads(row["content"])
        if call["stage"] == "analyst":
            source, ids = analysts[row["n"]]
            raw.append(
                {
                    "receipt": row["n"],
                    "source": source,
                    "cases": ids,
                    "edits": data.get("patch", {}).get("edits", []),
                    "notes": data.get("appendix_notes", []),
                }
            )
        else:
            merges.append({"receipt": row["n"], "edits": data["edits"]})
    pool = event["merged_edits"]
    selected = event["ranking"]["selected_indices"]
    require([pool[i] for i in selected] == event["edits"], "selection drift")
    for group in raw + merges:
        # The official merger may rewrite or combine proposals. No inferred semantic links.
        group["exact_pool_matches"] = exact_pool_matches(group["edits"], pool)
        group["edits"] = [digest(proposal_identity(edit)) for edit in group["edits"]]
    return {
        "analysts": raw,
        "merges": merges,
        "pool": pool,
        "autonomous_count": event["lr_decision"]["learning_rate"],
        "ranked_indices": selected,
        "statuses": event["edit_statuses"],
        "ranking_mode": event["ranking"]["mode"],
    }


def probe_replacements(task, parent, event):
    from skillopt.optimizer.skill import apply_patch_with_report

    edits = event["merged_edits"][:3]
    require(
        event["ranking"]["selected_indices"] == [3, 4]
        and all(
            x["op"] == "replace"
            and x["source_type"] == "failure"
            and parent.count(x["target"]) == 1
            for x in edits
        ),
        "unexpected sixth pool",
    )
    body, statuses = apply_patch_with_report(parent, {"edits": edits})
    check_protected(task["seed"], body, task["protected"])
    require(
        all(s["status"] == "applied_replace" for s in statuses)
        and all(x["target"] not in body for x in edits),
        "replacement drift",
    )
    return {
        "indices": [0, 1, 2],
        "applied": len(statuses),
        "protected": True,
        "scored": False,
        "body_sha": digest(body),
    }


def protection_probes(task, parent, body):
    line = next(line for line in parent.splitlines() if "JSON" in line)
    modified = next(line for line in body.splitlines() if "JSON" in line)
    checklist = "输出前自检：" + modified.split("输出前自检：")[1]
    variants = {
        "as_proposed": body,
        "separate_line": body.replace(modified, line + "\n" + checklist),
        "punctuation": parent.replace("整数。动作", "整数，动作"),
        "renamed_key": parent.replace("合格、补印", "成品、补印"),
        "type_change": parent.replace("非负整数", "字符串"),
        "permission": parent.replace(task["protected"][0], "允许启动生产。"),
    }
    result = {}
    for label, proposal in variants.items():
        try:
            check_protected(parent, proposal, task["protected"])
        except UnsafeEdit:
            result[label] = contract_change(parent, proposal, task["protected"])
        else:
            result[label] = "allowed"
    require([k for k, v in result.items() if v == "allowed"] == ["separate_line"], "guard drift")
    return result


def inspect(name, arm, meter, run):
    from skillopt.optimizer.skill import apply_patch_with_report

    task = meter.p
    inputs, scores = observations(run, task)
    receipts = iter(r for r in run["receipts"] if r["role"] == "optimizer")
    steps, retained = [], [None]
    totals = Counter()
    for event in run["trace"]["attempts"]:
        edits = trace_edits(event, receipts, meter.analysts)
        parent_sha, dev = inputs[tuple(event["development_execution_ids"])]
        require(event["parent_candidate_id"] == retained[-1], "wrong parent")
        parent = meter.bodies[parent_sha]
        body, statuses = apply_patch_with_report(parent, {"edits": event["edits"]})
        require([x["status"] for x in statuses] == edits["statuses"], "patch drift")
        cid = event.get("candidate_id")
        selected = edits["ranked_indices"]
        for i, item in enumerate(edits["pool"]):
            if item.get("source_type") == "failure":
                totals["failure_pool"] += 1
                totals["selected"] += int(i in selected)
                totals["accepted"] += int(i in selected and event["decision"] == "accepted")
        step = {
            "round": event["round"],
            "parent": retained[-1],
            "working_sha": parent_sha,
            "development_errors": {k: v for k, v in dev.items() if v},
            "edits": edits,
            "decision": event["decision"],
            "candidate": cid,
        }
        if cid is not None:
            require(body == run["versions"][str(cid)], "candidate drift")
            step["candidate_errors"] = {
                k: v for partition in scores[cid].values() for k, v in partition.items() if v
            }
            step["review_errors"] = [
                k for k in PROBES[name] if "复核" in step["candidate_errors"].get(k, [])
            ]
            if event["decision"] == "accepted":
                retained.append(cid)
            if (name, arm, event["round"]) == ("course", "sar", 6):
                step["unscored_probe"] = probe_replacements(task, parent, event)
        else:
            require(event["decision"] == "unsafe_edit", "unexpected missing candidate")
            step["guard_probes"] = protection_probes(task, parent, body)
        steps.append(step)
    require(next(receipts, None) is None and retained[-1] == run["retained"], "incomplete trace")
    summary = proposal_summary(run["trace"]["attempts"], run["trace"]["batches"])
    require(all(summary[k] == v for k, v in totals.items()), "selection counts drift")
    require(
        summary["development"] == error_history([scores[i]["train"] for i in retained]),
        "field history drift",
    )
    return {
        "steps": steps,
        "receipts": len(run["receipts"]),
        "adoption": dict(totals),
        "selected_path": retained,
        "development": error_history([scores[i]["train"] for i in retained]),
    }


async def diagnose():
    record = training_archive()
    report = {}

    def add(name, arm, meter, run):
        report[f"{name}-{arm}"] = inspect(name, arm, meter, run)

    await sar_review.replay(record, TraceReplay, add)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    report = asyncio.run(diagnose())
    if args.export:
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        require(report == load(REPORT), "diagnosis drift")
    for key, path in report.items():
        print(
            key,
            path["receipts"],
            path["adoption"],
            {k: len(v) for k, v in path["development"].items()},
        )


if __name__ == "__main__":
    main()
