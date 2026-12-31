"""Replay unchanged print runs, then re-batch each frozen development snapshot offline."""

import argparse
import asyncio
import gzip
import io
import json
import logging
import re
import tempfile
from contextlib import redirect_stdout
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from packages.benchmark import basis_source, basis_study, rewrite_review, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.rewrite_diagnosis import receipt_index
from packages.benchmark.skillopt_refund import require, write

ROOT = basis_study.EVIDENCE
REPORT = ROOT.parent / "basis-01-minibatch.json"


class Capture(basis_source.PrintReplay):
    def __init__(self, *args):
        super().__init__(*args)
        self.inputs = {}

    async def send(self, arm, role, allowed, request, send):
        row = self.source[len(self.rows)]
        response = await super().send(arm, role, allowed, request, send)
        if row["n"] in self.analysts:
            self.inputs[row["n"]] = [m["content"] for m in json.loads(request.content)["messages"]]
        return response


def snapshot(folder, cases, rows, batch, order):
    """Reconstruct in the already shuffled order, including cached development executions."""
    errors = {f"D{int(f['task_id']) + 1:02}": f for f in batch["failures"]}
    require(len(order) == len(set(order)) == 24 and set(order) == set(rows), "development ids")
    items = []
    for key in order:
        case = cases[key]
        require(case["partition"] == "train", "non-development case")
        tid = str(int(key[1:]) - 1)
        dest = folder / "predictions" / tid
        dest.mkdir(parents=True)
        conversation = [
            {"role": "user", "content": case["question"]},
            {"role": "assistant", "content": rows[key]["content"]},
        ]
        (dest / "conversation.json").write_text(json.dumps(conversation, ensure_ascii=False))
        item = {
            "id": tid,
            "hard": int(key not in errors),
            "task_type": "skill",
            "n_turns": 1,
            "task_description": case["question"],
            "reference_text": case["expected_answer"],
        }
        if key in errors:
            fact = errors[key]
            item["fail_reason"] = fact["fail_reason"]
            if fact.get("grading_basis"):
                item["fail_reason"] += ": " + fact["grading_basis"]
        items.append(item)
    return items


def probe(folder, items, skill, history, goal, size, *, empty=(), config_only=False):
    """Use upstream reflection and aggregation with synthetic edits, never recorded replies."""
    from skillopt import prompts
    from skillopt.engine import trainer
    from skillopt.gradient import aggregate, reflect
    from skillopt.optimizer import skill_aware

    from packages.optimizers.skillopt_worker import TEMPLATES, LoopForgeEnv

    env = LoopForgeEnv()
    if config_only:
        env._cfg = {"minibatch_size": size}
    else:
        env.minibatch_size = size
    groups, merges = [], []

    def analyst(*, system, user, stage, **kwargs):
        require(stage == "analyst" and "L=4" in user, "analyst prompt")
        source = "failure" if "## Failed Trajectories (" in user else "success"
        ids = re.findall(r"### Trajectory \d+ \(id=(\d+)\)", user.rsplit(" Trajectories (", 1)[1])
        require(ids, "unrecognized trajectory")
        # Native bridge prepends the task goal. Neither run has protected fragments.
        user = json.dumps({"goal": goal}, ensure_ascii=False) + "\n\n" + user
        groups.append(
            {
                "source": source,
                "cases": [f"D{int(i) + 1:02}" for i in ids],
                "messages_sha256": digest([system, user]),
                "text_bytes": len((system + user).encode()),
            }
        )
        edits = (
            []
            if source in empty
            else [{"op": "append", "content": f"fixture-{len(groups)}-{i}"} for i in range(5)]
        )
        return json.dumps({"batch_size": len(ids), "patch": {"edits": edits}}), {}

    def merge(*, system, stage, **kwargs):
        require(stage == "merge", "merge stage")
        merges.append(
            next(
                k
                for k in ("failure", "success", "final")
                if system == prompts.load_prompt("merge_" + k)
            )
        )
        return json.dumps({"edits": [{"op": "append", "content": "fixture-" + merges[-1]}]}), {}

    with (
        tempfile.TemporaryDirectory(dir=folder) as tmp,
        patch.dict(skill_aware._RUNTIME),
        patch.object(prompts, "_PROMPTS_DIR", str(TEMPLATES)),
        patch.object(reflect, "chat_optimizer", analyst),
        patch.object(aggregate, "chat_optimizer", merge),
    ):
        trainer.configure_skill_aware_reflection(True, "both")
        raw = env.reflect(
            items,
            skill,
            tmp,
            prediction_dir=str(folder / "predictions"),
            random_seed=None,
            step_buffer_context=history,
        )
        failed, succeeded = trainer._normalise_patches(raw)
        patches = failed + succeeded
        expected = [g for g in groups if g["source"] not in empty]
        for group, payload in zip(expected, patches, strict=True):
            require(len(payload["edits"]) == env.edit_budget == 4, "proposal clipping")
            require(
                all(
                    e["support_count"] == len(group["cases"])
                    and e["source_type"] == group["source"]
                    for e in payload["edits"]
                ),
                "default support",
            )
        if patches:
            aggregate.merge_patches(
                skill, failed, succeeded, batch_size=4, workers=1, verbose=False
            )
    return {
        "groups": groups,
        "edit_capacity": len(groups) * env.edit_budget,
        "retained_fixture_edits": sum(len(p["edits"]) for p in patches),
        "merge_stages": merges,
    }


def inspect_step(folder, cases, rows, batch, meter, step, receipts):
    calls = [
        (r["n"], c) for r, c in zip(receipts, step["calls"], strict=True) if c["stage"] == "analyst"
    ]
    order = [k for n, _ in calls for k in meter.analysts[n][1]]
    items = snapshot(folder, cases, rows, batch, order)
    (sha,) = {r["system_sha"] for r in rows.values()}
    skill = meter.bodies[sha]
    first = meter.inputs[calls[0][0]][1]
    history = first.partition("## Previous Steps in This Epoch\n")[2].rsplit(
        "\n\n## Failed Trajectories (", 1
    )[0]
    before, after = [
        probe(folder, items, skill, history, meter.p["goal"], size) for size in (8, 24)
    ]
    for group, (n, call) in zip(before["groups"], calls, strict=True):
        require((group["source"], group["cases"]) == meter.analysts[n], "batch composition drift")
        require(
            group["messages_sha256"] == digest(meter.inputs[n]),
            f"analyst reconstruction drift at {n}",
        )
    require([k for g in after["groups"] for k in g["cases"]] == order, "case loss")
    if step["round"] == 1:
        require(
            before["groups"][0]["messages_sha256"] != after["groups"][0]["messages_sha256"],
            "expected new request",
        )
        require(before["groups"][-1] == after["groups"][-1], "success message drift")
        cfg = probe(folder, items, skill, history, meter.p["goal"], 24, config_only=True)
        require(cfg == before, "config alone now controls the adapter")
        for empty in [("failure",), ("success",), ("failure", "success")]:
            check = probe(folder, items, skill, history, meter.p["goal"], 24, empty=empty)
            require(
                not check["merge_stages"]
                and check["retained_fixture_edits"] == 4 * (2 - len(empty)),
                "empty side bypass",
            )
    return {
        "step": step["round"],
        "actual_8": {
            "analysts": [n for n, _ in calls],
            "parsed_edits": [len(c.get("proposals", [])) for _, c in calls],
            "merge_receipts": [
                r["n"]
                for r, c in zip(receipts, step["calls"], strict=True)
                if c["stage"] == "merge"
            ],
            "merged": len(step["merged_edits"]),
            "applied": sum(s.startswith("applied") for s in step["edit_statuses"]),
        },
        "fixture_8": before,
        "fixture_24": after,
    }


def visibility(cases, steps):
    """Diagnostic only. Same family with opposite review labels need not be minimal pairs."""
    from itertools import combinations

    dev = {k: v for k, v in cases.items() if v["partition"] == "train"}
    labels = {k: json.loads(v["expected_answer"])["复核"] for k, v in dev.items()}
    return {
        f"{a}/{b}": {
            size: [
                step["step"]
                for step in steps
                if any(
                    a in g["cases"] and b in g["cases"] for g in step["fixture_" + size]["groups"]
                )
            ]
            for size in ("8", "24")
        }
        for a, b in combinations(sorted(dev), 2)
        if dev[a]["family_id"] == dev[b]["family_id"] and labels[a] != labels[b]
    }


async def diagnose():
    require(version("skillopt") == "0.2.0", "wrong upstream version")
    record = json.loads(gzip.decompress((ROOT / "receipts.json.gz").read_bytes()))
    task = sar_study.training_task(record["plan"]["tasks"]["print"])
    subset = {
        "plan": {"tasks": {"print": task}},
        "results": {"print": {"search": record["results"]["print"]["search"]}},
    }
    report = {"skillopt": version("skillopt"), "print": {}}

    def collect(name, arm, meter, run):
        require(
            basis_source.print_trace(meter, run) == load(basis_source.REPORT)["print"][arm],
            "first step drift",
        )
        index = receipt_index(run)
        batches = {
            tuple(b["execution_ids"]): b
            for b in run["trace"]["batches"]
            if b["partition"] == "train"
        }
        steps = []
        for step in run["trace"]["attempts"]:
            ids = tuple(step["development_execution_ids"])
            receipts = [
                r
                for r in run["receipts"]
                if r["role"] == "optimizer" and r["step"] == step["round"]
            ]
            with tempfile.TemporaryDirectory() as tmp:
                steps.append(
                    inspect_step(
                        Path(tmp), task["cases"], index[ids], batches[ids], meter, step, receipts
                    )
                )
        report["print"][arm] = {
            "replayed": len(meter.rows),
            "steps": steps,
            "same_analyst_steps": visibility(task["cases"], steps),
        }

    await rewrite_review.replay(subset, trial=basis_study, meter_type=Capture, inspect_run=collect)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    with redirect_stdout(io.StringIO()):
        report = asyncio.run(diagnose())
    if args.export:
        write(REPORT, report)
    else:
        require(report == load(REPORT), "report drift")
    for arm, run in report["print"].items():
        print(arm, run["replayed"], "receipts,", len(run["steps"]), "offline snapshots")


if __name__ == "__main__":
    main()
