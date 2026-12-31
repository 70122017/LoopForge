"""Inspect archived SkillOpt requests and Sleep gate inputs. No live mode or holdout."""

import asyncio
import gzip
import io
import json
import logging
import re
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

from packages.benchmark import epoch_mechanisms, epoch_pairs, epoch_repeat
from packages.benchmark.epoch_review import Replay, verify_interrupted
from packages.benchmark.epoch_study import GRADER, check_skillopt, digest, require, score, train

ARCHIVES = (epoch_repeat.EVIDENCE, epoch_pairs.EVIDENCE)
REPORT = epoch_pairs.EVIDENCE.with_name("reflection-audit.json")


def training_only(folder):
    record = json.loads(gzip.decompress((folder / "receipts.json.gz").read_bytes()))
    for name, group in record["results"].items():
        group.pop("test")
        group.pop("frozen")
        p = record["plan"]["tasks"][name]
        p.pop("prior_pairs", None)
        p["cases"] = {
            i: x for i, x in p["cases"].items() if x["partition"] in {"train", "validation"}
        }
    return record


class InspectReplay(Replay):
    """The parent replay checks each request digest before supplying its saved response."""

    async def send(self, arm, role, allowed, request, send):
        response = await super().send(arm, role, allowed, request, send)
        if role == "optimizer":
            system, user = [m["content"] for m in json.loads(request.content)["messages"]]
            for kind, marker in (
                ("failure", "## Failed Trajectories ("),
                ("success", "## Successful Trajectories ("),
            ):
                if marker not in user:
                    continue
                from skillopt.optimizer import skill_aware as sar

                text = user.split(marker, 1)[1]
                ids = []
                for part in re.split(r"### Trajectory \d+ \(id=", text)[1:]:
                    key = f"D{int(part.split(')', 1)[0]) + 1:02}"
                    c = self.p["cases"][key]
                    require(
                        c["question"] in part
                        and "#### Hidden Reference\n" + c["expected_answer"] in part,
                        "invalid development evidence",
                    )
                    ids.append(key)
                require(ids and "## Current Skill\n" in user, "missing trajectories")
                suffix = (
                    sar.augment_error_prompt if kind == "failure" else sar.augment_success_prompt
                )
                require(
                    suffix(system).startswith(system.rstrip()) and suffix(system) != system,
                    "unchanged SAR prompt",
                )
                bucket = self.views.setdefault(self.round, {})
                bucket.setdefault(kind, []).extend(ids)
                break
            if "## Longitudinal Comparison Summary" in user:
                ids = [k for k, c in self.p["cases"].items() if c["question"] in user]
                require(
                    len(ids) == 20 and all(k.startswith("D") for k in ids),
                    "invalid slow comparison",
                )
                self.views.setdefault(self.round, {})["slow"] = ids
        return response


async def inspect_run(root, p, tag, run, cap):
    seed, arm = tag.split("-")
    m = InspectReplay(root / tag, p, arm, int(seed), "replay", asyncio.Semaphore(1))
    m.views = {}
    m.replay_original = False
    m.cap = cap
    m.source = run["receipts"]
    m.interrupted = run.get("interrupted")
    m.retries = run["retries"]
    m.used = sum(x["reserve"] for x in m.retries)
    m.unconfirmed = run.get("unconfirmed", [])
    result = await train(m, "offline")
    if m.interrupted:
        verify_interrupted(run, p)
    else:
        require(len(m.rows) == len(m.source), "receipt count changed")
    for k in ("trace", "versions", "retained", "stop"):
        require(digest(result[k]) == digest(run[k]), f"{tag}: {k} changed")
    for step, view in m.views.items():
        require(
            sorted(view.get("failure", []) + view.get("success", []))
            == [f"D{i:02}" for i in range(1, 21)],
            f"{tag} step {step}: incomplete analyst evidence",
        )
    return m.views


def sleep_accepts(row, *, fields=False):
    """Only the official scalar gate, with the existing bridge scores or field fractions."""
    from skillopt_sleep.gate import evaluate_gate, select_gate_score

    def scores(pair):
        hard, keys = pair
        return hard / 12, keys / 60 if fields else hard / 12

    baseline = select_gate_score(*scores(row["before"]), metric="mixed")
    hard, soft = scores(row["after"])
    return evaluate_gate(
        "candidate",
        hard,
        "current",
        baseline,
        "current",
        baseline,
        0,
        1,
        cand_soft=soft,
        metric="mixed",
    ).action.startswith("accept")


def final_checks(run, p):
    """Use only the retained version's own development answers, never a placeholder."""
    if run["retained"] is None:
        return {}
    text_sha = digest(run["versions"][str(run["retained"])])
    data = iter(r for r in run["receipts"] if r.get("phase") == "train")
    found = []
    for batch in run["trace"]["batches"]:
        if batch["partition"] != "train":
            continue
        rows = [next(data) for _ in batch["case_ids"]]
        if batch["candidate_id"] != run["retained"] or rows[0]["system_sha"] != text_sha:
            continue
        require(all(x["system_sha"] == text_sha for x in rows), "mixed version in batch")
        found.append(
            {x["case"]: score(GRADER, p["cases"][x["case"]], x["content"])["checks"] for x in rows}
        )
    require(len(found) == 1 and len(found[0]) == 20, "ambiguous retained development results")
    return found[0]


def analyze(record, views):
    from skillopt.optimizer.appendix import inject_empty_appendix_field

    evidence = epoch_mechanisms.inspect_training(record)["proposals"]
    details = {}
    same = {}
    for name, g in record["results"].items():
        seed = record["plan"]["tasks"][name]["seed"]
        require(inject_empty_appendix_field(seed) != seed, "already contains SAR placeholder")
        for tag, run in g["search"].items():
            v = views[f"{name}.{tag}"]
            steps = run["trace"]["attempts"]
            final = final_checks(run, record["plan"]["tasks"][name])
            for e in epoch_mechanisms.events(run):
                step = e["round"]
                slow = "positions" in e
                key = f"{name}-{tag}-{step}-" + ("slow" if slow else "ordinary")
                if key not in evidence:
                    continue
                row = evidence[key]
                seen = v[step]
                loss = {f"D{int(i):02}" for i in row["dev_lost"]}
                accepted = row["gates"]["hard"]
                require(sleep_accepts(row) == accepted, "different Sleep action")
                require(sleep_accepts(row, fields=True) == row["gates"]["mixed"], "mixed mismatch")
                if slow:
                    require(loss <= set(seen["slow"]), "missing slow cases")
                    pairs = [
                        (x["request_sha256"], x["case"])
                        for x in run["receipts"]
                        if x["step"] == step and x.get("phase") == "rollout_prev"
                    ]
                    curr = [
                        (x["request_sha256"], x["case"])
                        for x in run["receipts"]
                        if x["step"] == step and x.get("phase") == "rollout_curr"
                    ]
                    if sorted(pairs) == sorted(curr):
                        require(len(pairs) == 20, "missing comparison")
                        same[key] = [
                            a["case_id"]
                            for a in e["pairs"]
                            if a["category"] in {"improved", "regressed"}
                        ]
                # Only count feedback when the same selected candidate actually
                # became the parent and the new failure reached a failure analyst.
                next_failures = None
                if (
                    accepted
                    and step < len(steps)
                    and steps[step]["parent_candidate_id"] == e["candidate_id"]
                    and step + 1 in v
                ):
                    next_failures = sorted(loss.intersection(v[step + 1].get("failure", [])))
                remaining = {}
                if accepted:
                    for cid, fields in row["dev_lost"].items():
                        code = f"D{int(cid):02}"
                        missing = [field for field in fields if "/" + field not in final[code]]
                        if missing:
                            remaining[code] = missing
                details[key] = {
                    "still_lost_at_end": remaining if accepted else None,
                    "accepted": accepted,
                    "sleep_field_mixed": row["gates"]["mixed"],
                    "both_up": all(b > a for a, b in zip(row["before"], row["after"], strict=True)),
                    "validation_loss": bool(row["validation_lost"]),
                    "validation_wrong_again": bool(row["validation_wrong_again"]),
                    "development_loss": sorted(loss),
                    "previous_success": sorted(loss.intersection(seen.get("success", [])))
                    if not slow
                    else None,
                    "stable_success": sorted(row.get("stable_success_lost", {}), key=int)
                    if slow
                    else None,
                    "next_failure": next_failures,
                }
    require(details.keys() == evidence.keys(), "missing proposal")
    return {"views": views, "same_request_changed_correctness": same, "proposals": details}


def summary(reports):
    rows = [x for r in reports.values() for x in r["proposals"].values()]
    summary = {}
    for metric in ("accepted", "sleep_field_mixed", "both_up"):
        selected = [x for x in rows if x[metric]]
        summary[metric] = {
            "count": len(selected),
            **{
                field: sum(bool(x[field]) for x in selected)
                for field in ("validation_loss", "validation_wrong_again", "development_loss")
            },
        }
    for mode in ("ordinary", "slow"):
        chosen = [
            x
            for x in rows
            if x["accepted"] and (x["stable_success"] is not None) == (mode == "slow")
        ]
        damaged = [x for x in chosen if x["development_loss"]]
        summary[mode] = {
            "accepted": len(chosen),
            "development_loss": len(damaged),
            "lost_on_previously_correct": sum(
                bool(x["stable_success"] or x["previous_success"]) for x in damaged
            ),
            "next_same_parent": sum(x["next_failure"] is not None for x in damaged),
            "next_failure_still_lost": sum(
                bool(set(x["next_failure"] or []) & set(x["still_lost_at_end"])) for x in damaged
            ),
            "next_failure_cases": sum(len(x["next_failure"] or []) for x in damaged),
            "next_failure_cases_still_lost": sum(
                len(set(x["next_failure"] or []) & set(x["still_lost_at_end"])) for x in damaged
            ),
            "next_failure": sum(bool(x["next_failure"]) for x in damaged),
            "lost_case_events": sum(len(x["development_loss"]) for x in damaged),
            "previously_correct_case_events": sum(
                len(x["stable_success"] or x["previous_success"] or []) for x in damaged
            ),
        }
    return summary


async def audit():
    check_skillopt()
    reports = {}
    with tempfile.TemporaryDirectory() as tmp:
        for folder in ARCHIVES:
            record = training_only(folder)
            views = {}
            for name, g in record["results"].items():
                p = record["plan"]["tasks"][name]
                for tag, run in g["search"].items():
                    views[f"{name}.{tag}"] = await inspect_run(
                        Path(tmp) / folder.name / name,
                        p,
                        tag,
                        run,
                        record["plan"]["max_micro_per_training"],
                    )
            reports[folder.name] = analyze(record, views)
    return {"summary": summary(reports), "archives": reports}


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with redirect_stdout(io.StringIO()):
        report = asyncio.run(audit())
    if REPORT.exists():
        require(digest(report) == digest(json.loads(REPORT.read_text())), "offline audit drift")
    else:
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(report["summary"])
