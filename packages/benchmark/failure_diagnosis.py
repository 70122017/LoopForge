"""Offline attribution of Failure Only training receipts. Never query a provider or use holdouts."""

import argparse
import asyncio
import csv
import gzip
import io
import json
import logging
import tempfile
from collections import Counter

from packages.benchmark import failure_study as trial
from packages.benchmark import sar_diagnosis as sd
from packages.benchmark import sar_review
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_review import exact_pool_matches

ROOT = trial.EVIDENCE
REPORT = ROOT / "diagnosis.json"
TABLE = ROOT / "fields.tsv"


class Evidence(sd.TraceReplay):
    """Only request bodies reconstructed from hash-checked archive rows are inspected."""

    def __init__(self, *args):
        super().__init__(*args)
        self.pairs = {}

    async def send(self, arm, role, allowed, request, send):
        row = self.source[len(self.rows)]
        response = await super().send(arm, role, allowed, request, send)
        if row["n"] in self.analysts:
            user = json.loads(request.content)["messages"][1]["content"]
            pairs = []
            for section in user.split("Development pair ")[1:]:
                pair, _ = json.JSONDecoder().raw_decode(section)
                if pair["this"] != pair["failure"]:
                    continue
                i = f"D{int(pair['control'][1:]):02}"
                control = self.p["cases"][i]
                require(
                    pair["compare"]["question"] == control["question"]
                    and pair["compare"]["reference"] == control["expected_answer"],
                    "wrong control",
                )
                failure = f"D{int(pair['failure'][1:]):02}"
                require(
                    pair["expected"] == self.p["cases"][failure]["expected_answer"],
                    "wrong reference",
                )
                pairs.append([failure, i, pair["wrong_fields"]])
            self.pairs[row["n"]] = pairs
        return response


def changes(before, after):
    return {"fixed": sorted(before - after), "lost": sorted(after - before)}


def proposal_chain(event, rows, meter):
    pool = event.get("merged_edits", [])
    selected = event.get("ranking", {}).get("selected_indices", [])
    require([pool[i] for i in selected] == event.get("edits", []), "selection drift")
    calls = []
    for call in event["calls"]:
        row = next(rows)
        require(row["step"] == event["round"], "step drift")
        n = row["n"]
        item = {"receipt": n, "stage": call["stage"]}
        calls.append(item)
        if call["stage"] == "analyst":
            source, ids = meter.analysts[n]
            require(source == call["source"], "source drift")
            item.update(source=source, examples=ids, pairs=meter.pairs[n])
            if "response_issue" not in call:
                item["notes"] = json.loads(row["content"]).get("appendix_notes", [])
        if "response_issue" in call:
            item["issue"] = call["response_issue"]
            continue
        if call["stage"] not in ("analyst", "merge"):
            continue
        edits = call["proposals"]
        matches = exact_pool_matches(edits, pool)
        require(matches == call["exact_pool_matches"], "pool identity drift")
        item["matches"] = matches
        item["proposals"] = edits
        item["review_content_indices"] = [
            i for i, p in enumerate(edits) if "复核" in p.get("content", "")
        ]
    return {
        "calls": calls,
        "pool": pool,
        "selected": selected,
        "ranking": event.get("ranking", {}).get("mode"),
        "autonomous": event.get("lr_decision", {}).get("learning_rate"),
        "status": event.get("edit_statuses", []),
    }


LABELS = {
    "fixed": "起点错，末稿对",
    "still_right": "起点和末稿对",
    "never": "候选均错",
    "rejected_only": "仅拒绝稿对",
    "lost_after_accept": "曾入选后丢失",
}


def outcome(initial_wrong, final_wrong, correct, accepted):
    """Focus on candidate answers, excluding appendix refreshes and the seed."""
    if not final_wrong:
        return "fixed" if initial_wrong else "still_right"
    if not correct:
        return "never"
    return "lost_after_accept" if accepted.intersection(correct) else "rejected_only"


def inspect(name, run, meter, task, prior):
    from skillopt.optimizer.skill import apply_patch_with_report

    batches, states = sd.observations(run, task)
    rows = iter(r for r in run["receipts"] if r["role"] == "optimizer")
    retained = None
    steps = []
    errors = trial.errors
    initial = errors(states[None]["train"])
    for event in run["trace"]["attempts"]:
        require(event["parent_candidate_id"] == retained, "parent drift")
        chain = proposal_chain(event, rows, meter)
        sha, working = batches[tuple(event["development_execution_ids"])]
        parent = errors(states[retained]["train"])
        current = errors(working)
        cid = event.get("candidate_id")
        parent_text = run["versions"][str(retained)] if retained else task["seed"]
        working_text = meter.bodies[sha]
        body, _, appendix = working_text.partition("<!-- APPENDIX_START -->")
        require(
            body.strip() == parent_text.partition("<!-- APPENDIX_START -->")[0].strip(),
            "working body drift",
        )
        step = {
            "working_appendix": appendix.partition("<!-- APPENDIX_END -->")[0].strip(),
            "round": event["round"],
            "working_sha": sha,
            "parent": retained,
            "candidate": cid,
            "decision": event["decision"],
            "gate": event.get("upstream_action"),
            "working_errors": sorted(current),
            "parent_to_working": changes(parent, current),
            **chain,
        }
        if cid is not None:
            text, report = apply_patch_with_report(meter.bodies[sha], {"edits": event["edits"]})
            require(
                text == run["versions"][str(cid)]
                and [v["status"] for v in report] == chain["status"],
                "patch drift",
            )
            new = errors(states[cid]["train"])
            v0, v1 = [states[i]["validation"] for i in [retained, cid]]
            step.update(
                candidate_errors=sorted(new),
                working_to_candidate=changes(current, new),
                parent_to_candidate=changes(parent, new),
                validation=trial.delta(v0, v1),
                validation_errors=sorted(errors(v1)),
            )
            if event["decision"] == "accepted":
                retained = cid
        else:
            require(event["decision"] == "skip_no_patches", "unknown gap")
        step["kept_errors"] = sorted(errors(states[retained]["train"]))
        steps.append(step)
    require(next(rows, None) is None and retained == run["retained"], "selection drift")
    history = run["trace"]["proposal_summary"]["development"]
    focus = set(prior) | set(history["repeated"]) | set(history["relapsed"])
    accepted = {s["round"] for s in steps if s["decision"] == "accepted"}
    fields = {}
    for key in sorted(focus):
        case, field = key.split("/", 1)
        correct = [s["round"] for s in steps if s["candidate"] and key not in s["candidate_errors"]]
        exposures = []
        for s in steps:
            if key not in s["working_errors"]:
                continue
            for c in s["calls"]:
                if c.get("source") == "failure" and case in c["examples"]:
                    contrasts = [j for i, j, wrong in c["pairs"] if i == case and field in wrong]
                    exposures.append(
                        {"round": s["round"], "receipt": c["receipt"], "controls": contrasts}
                    )
        fields[key] = {
            "prior": key in prior,
            "repeated": key in history["repeated"],
            "relapsed": key in history["relapsed"],
            "exposures": exposures,
            "correct_candidates": correct,
            "initial_error": key in initial,
            "outcome": outcome(key in initial, key in steps[-1]["kept_errors"], correct, accepted),
        }
    return {
        "receipts": len(run["receipts"]),
        "probes": list(sd.PROBES[name]),
        "totals": {
            "raw": sum(
                len(c["matches"])
                for s in steps
                for c in s["calls"]
                if c["stage"] == "analyst" and "matches" in c
            ),
            "exact": sum(
                bool(m)
                for s in steps
                for c in s["calls"]
                if c["stage"] == "analyst"
                for m in c.get("matches", [])
            ),
            "pool": sum(len(s["pool"]) for s in steps),
            "selected": sum(len(s["selected"]) for s in steps),
            "applied": sum(v.startswith("applied") for s in steps for v in s["status"]),
            "accepted": sum(len(s["selected"]) for s in steps if s["decision"] == "accepted"),
            "prior_residual_working_errors": sum(
                k in s["working_errors"]
                for k in prior
                if k in steps[-1]["kept_errors"]
                for s in steps
            ),
            "prior_residual_paired": sum(
                bool(e["controls"])
                for k in prior
                if k in steps[-1]["kept_errors"]
                for e in fields[k]["exposures"]
            ),
        },
        "prior_outcomes": dict(Counter(fields[k]["outcome"] for k in prior)),
        "steps": steps,
        "fields": fields,
    }


async def diagnose():
    with gzip.open(ROOT / "receipts.json.gz") as stream:
        record = json.load(stream)
    old = load(sd.REPORT)
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("course", "print"):
            spec = record["plan"]["tasks"][name]
            require(spec["prior"] == old[name + "-sar"]["development"]["repeated"], "prior drift")
            task = trial.base.training_task(spec)
            require(
                len(task["cases"]) == 40 and all(i.startswith(("D", "V")) for i in task["cases"]),
                "training scope",
            )
            for arm, enabled in trial.ARMS.items():
                run = record["results"][name]["search"][arm]
                trial.site.checkpoints(run, task)
                meter = sar_review.replay_meter(tmp, name, arm, task, run, Evidence)
                got = await trial.site.train(
                    meter, "offline", single_epoch_sar=True, failure_only=enabled, guide_edits=True
                )
                require(len(meter.rows) == len(meter.source), "receipt count")
                for field in (
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ):
                    require(digest(got[field]) == digest(run[field]), field + " drift")
                out[f"{name}-{arm}"] = inspect(name, run, meter, task, spec["prior"])
    return out


def table(report):
    stream = io.StringIO()
    w = csv.writer(stream, delimiter="\t", lineterminator="\n")
    w.writerow(
        [
            "路径",
            "题号/字段",
            "历史连续错",
            "本轮连续错",
            "修后复发",
            "起点",
            *[f"第{i}步 工作/候选/保留" for i in range(1, 7)],
            "失败反思回执(正确对照)",
            "答对的候选步",
            "结果",
        ]
    )
    for path, r in report.items():
        for key, d in r["fields"].items():

            def cell(step, kind, key=key):
                return "—" if kind not in step else "错" if key in step[kind] else "对"

            w.writerow(
                [
                    path,
                    key,
                    *["是" if d[k] else "否" for k in ("prior", "repeated", "relapsed")],
                    "错" if d["initial_error"] else "对",
                    *[
                        "/".join(
                            cell(s, k)
                            for k in ("working_errors", "candidate_errors", "kept_errors")
                        )
                        for s in r["steps"]
                    ],
                    " ".join(
                        str(e["receipt"]) + "(" + ",".join(e["controls"]) + ")"
                        for e in d["exposures"]
                    ),
                    " ".join(map(str, d["correct_candidates"])) or "—",
                    LABELS[d["outcome"]],
                ]
            )
    return stream.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    report = asyncio.run(diagnose())
    if args.export:
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        TABLE.write_text(table(report))
    else:
        require(
            digest(report) == digest(load(REPORT)) and table(report) == TABLE.read_text(),
            "evidence drift",
        )
    for k, d in report.items():
        print(k, d["prior_outcomes"])


if __name__ == "__main__":
    main()
