"""Offline audit of SkillOpt 0.2.0 using only course development and optimizer evidence."""

import argparse
import asyncio
import gzip
import io
import json
import logging
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.benchmark import minibatch_study, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write

site = sar_study.site
ROOT = minibatch_study.EVIDENCE
REPORT = ROOT.parent / "minibatch-01-appendix.json"


def history():
    """Project the joint archive onto train/optimizer rows and recorded gate actions."""
    with gzip.open(ROOT / "receipts.json.gz") as f:
        record = json.load(f)
    seed = record["plan"]["tasks"]["course"]["seed"]
    data = {}
    for arm, run in record["results"]["course"]["search"].items():
        trace = run["trace"]
        require(trace["consolidate_threshold"] == 0 and trace["skill_aware"], "unexpected setup")
        rows = [r for r in run["receipts"] if r["role"] == "target" and r["phase"] == "train"]
        it = iter(rows)
        batches = {}
        for b in trace["batches"]:
            if b["partition"] == "train":
                batch = [next(it) for _ in b["execution_ids"]]
                require(
                    len(batch) == 24 and all(x["case"].startswith("D") for x in batch),
                    "development only",
                )
                batches[tuple(b["execution_ids"])] = (b["version_id"], batch)
        require(next(it, None) is None, "unmatched training call")
        steps = []
        for e in trace["attempts"]:
            analysts = []
            calls = [
                r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == e["round"]
            ]
            for call, row in zip(e["calls"], calls, strict=True):
                if call["stage"] == "analyst":
                    analysts.append(
                        (row["n"], call["source"], row["content"], call.get("appendix_notes", []))
                    )
            steps.append(
                (
                    e["round"],
                    e["upstream_action"],
                    e["parent_version_id"],
                    batches[tuple(e["development_execution_ids"])],
                    analysts,
                    e["edits"],
                    e["edit_statuses"],
                    run["versions"][str(e["candidate_id"])],
                    e["appendix_checks"][-1],
                    trace["appendix"][e["round"]],
                )
            )
        data[arm] = (steps, run["versions"][str(run["retained"])])
    return seed, data


def replay(seed, steps, retained):
    from skillopt.engine import trainer
    from skillopt.optimizer import appendix, skill_aware
    from skillopt.optimizer.skill import apply_patch_with_report
    from skillopt.utils import extract_json

    working = appendix.inject_empty_appendix_field(seed)
    best = seed
    report = []
    snapshots = []
    seen = set()
    for n, action, parent, (vid, rows), analysts, edits, statuses, expected, flush, update in steps:
        require(
            vid == parent and all(r["system_sha"] == digest(working) for r in rows),
            "working skill drift",
        )
        cached = rows[0]["n"] in seen
        seen.add(rows[0]["n"])
        before = appendix.extract_appendix_notes(working)
        candidate, outcomes = apply_patch_with_report(working, {"edits": edits})
        require(
            candidate == expected and [r["status"] for r in outcomes] == statuses, "patch drift"
        )
        require(action in ("accept_new_best", "reject"), "unexpected gate action")
        if action == "accept_new_best":
            best = working = candidate
        raw = []
        origins = []
        for receipt, source, content, notes in analysts:
            response = extract_json(content)
            require(
                "patch" in response and skill_aware.extract_appendix_notes(response) == notes,
                "analyst drift",
            )
            raw.append(response)
            if notes:
                origins.append({"receipt": receipt, "source": source, "notes": notes})
        snapshots.append((working, raw))
        with tempfile.TemporaryDirectory() as tmp:
            working = trainer._flush_skill_aware_appendix(
                working, raw, {}, tmp, {"skill_aware_consolidate_threshold": 0}
            )
        after = appendix.extract_appendix_notes(working)
        require(
            flush["before"] == before and flush["after"] == after and update["round"] == n,
            "flush drift",
        )
        report.append(
            {
                "step": n,
                "action": action,
                "working_version": vid,
                "best_version": update["best_version_id"],
                "next_version": update["version_id"],
                "development_span": [rows[0]["n"], rows[-1]["n"]],
                "cached": cached,
                "notes_before": len(before),
                "notes_after": len(after),
                "notes_in_best": len(appendix.extract_appendix_notes(best)),
                "origins": origins,
                "added": flush["added"],
                "skipped": [
                    edit
                    for edit, status in zip(edits, statuses, strict=True)
                    if status == "skipped_protected_region"
                ],
            }
        )
    require(best == retained, "official retained skill drift")
    return report, snapshots


def compact(parent, raw, threshold, reply):
    """Supply one synthetic response at the compressor boundary; no other model calls."""
    from skillopt.engine import trainer
    from skillopt.optimizer import appendix, skill_aware

    config = {"skill_aware_consolidate_threshold": threshold}
    inputs = []

    def fixture(**kw):
        if reply is None:
            raise RuntimeError("simulated failure")
        return reply, {}

    def chat(**kw):
        inputs.append(kw)
        return fixture(**kw)

    step = {}
    with tempfile.TemporaryDirectory() as tmp, patch.object(trainer, "chat_optimizer", chat):
        doc = trainer._flush_skill_aware_appendix(parent, raw, step, tmp, config)
        log = Path(tmp) / "appendix_notes.json"
        previous = load(log)["appendix_after"] if log.exists() else None
    actual = appendix.extract_appendix_notes(doc)
    result = {
        "threshold": threshold,
        "calls": len(inputs),
        "before_compaction": previous,
        "written": actual,
        "adopted": "n_appendix_notes_consolidated" in step,
    }
    if inputs:
        require(
            len(inputs) == 1 and inputs[0]["stage"] == "appendix_consolidate", "unexpected stage"
        )
        numbered = "\n".join(f"{i}. {text}" for i, text in enumerate(previous, 1))
        require(
            inputs[0]["user"].split("\n\n")[0]
            == f"## Current Execution Notes ({len(previous)} total)\n" + numbered,
            "input drift",
        )
        result["request_sha256"] = digest(inputs[0])
        result["helper"] = skill_aware.consolidate_appendix_notes(previous, chat_fn=fixture)
    return result, doc


def probes(snapshots, replacement):
    from skillopt.optimizer import appendix
    from skillopt.optimizer.skill import apply_patch_with_report

    parent, raw = snapshots[1]
    old = appendix.extract_appendix_notes(parent)
    baseline, contested = compact(parent, raw, 0, None)
    notes = baseline["written"]
    require(len(notes) == 5 and len(old) == 2 and notes[:2] == old, "wrong step")
    bad, correct = notes[0], notes[-1]

    def payload(seq):
        return json.dumps({"appendix_notes": seq}, ensure_ascii=False)

    fixtures = {
        "disabled": (0, None),
        "equal_threshold": (5, None),
        "drop_wrong": (2, payload(notes[1:])),
        "drop_correction": (2, payload(notes[:-1])),
        "same_length_correction": (2, payload([replacement, *notes[1:]])),
        "empty": (2, payload([])),
        "invalid": (2, "{"),
        "exception": (2, None),
        "longer": (2, payload(notes + ["extra"])),
    }
    tests = {}
    for k, (threshold, reply) in fixtures.items():
        tests[k], doc = compact(parent, raw, threshold, reply)
        if k == "drop_wrong":
            cleaned = doc
    tests["no_incoming"], _ = compact(contested, [], 2, payload(notes[1:]))
    tests["duplicate_only"], _ = compact(
        contested, [{"appendix_notes": [correct]}], 2, payload(notes[1:])
    )
    tests["reintroduced"], _ = compact(cleaned, [{"appendix_notes": [bad]}], 0, None)
    tests["one_left"], _ = compact(
        appendix.append_to_appendix_field("fixture", [bad]),
        [{"appendix_notes": [bad]}],
        1,
        payload([]),
    )
    edits = {}
    for op in ("delete", "replace", "insert_after"):
        result, log = apply_patch_with_report(
            contested, {"edits": [{"op": op, "target": "- " + bad, "content": correct}]}
        )
        require(result == contested, "direct appendix edit unexpectedly applied")
        edits[op] = log[0]["status"]
    return {"target": bad, "counter_note": correct, "direct_patch": edits, "compression": tests}


class Flow(site.Study):
    """Synthetic site test. No historical questions, answers or scores are used."""

    train_count = 4

    def simulate(self, request, idx):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        result = site.mock_response(request, idx, self)
        body = result.json()
        reply = body["choices"][0]["message"]
        if idx:
            success = idx[1:] in ("01", "03") or (idx.endswith("02") and "mark1" in system)
            if self.arm == "promote" and "mark2" in system:
                success = True
            reply["content"] = self.p["cases"][idx]["expected_answer"] if success else "{}"
        elif "## Current Execution Notes" in user:
            self.requests.append(user)
            reply["content"] = json.dumps({"appendix_notes": ["revised"]})
        elif "## Selected Revise Suggestions" in user:
            parent = user.split("## Current Skill\n")[1].split(
                "\n\n## Selected Revise Suggestions"
            )[0]
            if self.arm == "clear":
                changed = parent.split("<!-- APPENDIX_START -->")[0].strip()
            elif self.arm == "remove":
                changed = parent.replace("- obsolete\n", "")
            else:
                changed = parent.replace("- obsolete", "- revised")
            reply["content"] = json.dumps({"new_skill": "mark1\n" + changed})
        elif " Trajectories (" in user:
            failure = "## Failed Trajectories (" in user
            update = (
                {
                    "revise_suggestions": [{"type": "clarify", "instruction": "revise notes"}]
                    if failure
                    else []
                }
                if self.rewriting
                else {
                    "edits": [{"op": "append", "content": f"mark{self.round}"}] if failure else []
                }
            )
            notes = []
            if failure and self.round == 1:
                if not self.rewriting:
                    notes = ["revised"]
                elif self.arm == "readd":
                    notes = ["obsolete"]
            reply["content"] = json.dumps({"patch": update, "appendix_notes": notes})
        return httpx.Response(200, request=request, json=body)


async def pipeline(folder, mode):
    from skillopt.optimizer.appendix import (
        append_to_appendix_field,
        extract_appendix_notes,
        has_appendix_field,
    )

    rewrite = mode not in ("promote", "reject")
    task = {
        "seed": append_to_appendix_field(
            "fixture document", ["obsolete", "other"] if rewrite else ["obsolete"]
        ),
        "protected": [],
        "settings": site.SETTINGS,
        "goal": "fixture goal",
        "cases": {
            f"{prefix}{i:02}": {
                "question": f"fixture {prefix} {i}",
                "partition": part,
                "expected_answer": '{"ok":true}',
            }
            for prefix, part in [("D", "train"), ("V", "validation")]
            for i in range(1, 5)
        },
    }
    meter = Flow(folder / mode, task, mode, 17, "mock", asyncio.Semaphore(1))
    meter.requests = []
    meter.rewriting = rewrite
    meter.limits["max_rounds"] = 1 if rewrite else 2
    engine = create_engine("sqlite://")
    try:
        site.Base.metadata.create_all(engine)
        run = await site.search(
            sessionmaker(bind=engine),
            meter,
            "offline",
            study=meter,
            skill_aware=True,
            consolidate_threshold=0 if rewrite else 1,
            skill_update_mode="rewrite_from_suggestions" if rewrite else "patch",
        )
    finally:
        engine.dispose()
    trace = run["trace"]
    require(
        trace["training_complete"] and len(trace["attempts"]) == meter.limits["max_rounds"],
        "incomplete simulation",
    )
    require(
        len(meter.requests) == int(not rewrite) and all("fixture" not in u for u in meter.requests),
        "wrong compressor context",
    )
    winning = run["versions"][str(run["retained"])]
    return {
        "actions": [e["upstream_action"] for e in trace["attempts"]],
        "compactor_requests": meter.requests,
        "candidate_notes": [extract_appendix_notes(text) for text in run["versions"].values()],
        "winning_notes": extract_appendix_notes(winning),
        "winning_block": has_appendix_field(winning),
        "after_flush": [e["appendix_checks"][-1].get("after", []) for e in trace["attempts"]],
    }


def first_trigger(snapshots):
    """Per threshold, stop at the first extra request. Never simulate later historical steps."""
    first = {}
    for threshold in (0, 1, 2, 3, 4, 5, 8, 12, 36):
        first[str(threshold)] = None
        for n, (parent, raw) in enumerate(snapshots, 1):
            event, _ = compact(parent, raw, threshold, None)
            if event["calls"]:
                first[str(threshold)] = n
                break
    return first


async def diagnose():
    site.check_skillopt()
    seed, runs = history()
    result = {
        "skillopt": site.SKILLOPT_VERSION,
        "history": {},
        "first_consolidation": {},
        "synthetic": {},
    }
    for arm, (steps, retained) in runs.items():
        records, snapshots = replay(seed, steps, retained)
        result["history"][arm] = records
        result["first_consolidation"][arm] = first_trigger(snapshots)
        if arm == "m24":
            result["isolated"] = probes(
                snapshots, records[1]["skipped"][0]["content"].removeprefix("- ")
            )
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ("reject", "promote", "revise", "remove", "clear", "readd"):
            result["synthetic"][mode] = await pipeline(Path(tmp), mode)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    with redirect_stdout(io.StringIO()):
        result = asyncio.run(diagnose())
    if args.export:
        write(REPORT, result)
    require(digest(load(REPORT)) == digest(result), "report drift")
    print(
        "offline only",
        len(result["history"]),
        "course paths,",
        len(result["synthetic"]),
        "synthetic flows",
    )


if __name__ == "__main__":
    main()
