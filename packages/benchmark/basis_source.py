"""Offline SkillOpt 0.2.0 appendix-source probes and print step-one receipt audit."""

import argparse
import asyncio
import gzip
import io
import json
import logging
import tempfile
from contextlib import redirect_stdout
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from packages.benchmark import basis_study, rewrite_review, sar_diagnosis, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write

ROOT = basis_study.EVIDENCE
REPORT = ROOT.parent / "basis-01-source.json"


def probe(directory, source, *, skip_success=False, unsolicited=False):
    """Use the installed adapter and trainer helpers with two synthetic replies only."""
    from skillopt import prompts
    from skillopt.engine import trainer
    from skillopt.gradient import aggregate, reflect
    from skillopt.optimizer import appendix, skill_aware

    from packages.optimizers.skillopt_worker import TEMPLATES, LoopForgeEnv

    env = LoopForgeEnv()
    env.failure_only = skip_success
    doc = appendix.inject_empty_appendix_field("offline fixture")
    cases = []
    for index in range(2):
        case_id = str(index)
        case = directory / "predictions" / case_id
        case.mkdir(parents=True, exist_ok=True)
        conversation = [
            {"role": "user", "content": "Q" + case_id},
            {"role": "assistant", "content": "output"},
        ]
        (case / "conversation.json").write_text(json.dumps(conversation))
        cases.append(
            {
                "id": case_id,
                "task_description": "Q" + case_id,
                "hard": index,
                "n_turns": 1,
                "reference_text": "ref",
                "fail_reason": "" if index else "error",
            }
        )

    calls = {}

    def fixture(*, system, user, stage, **kwargs):
        require(stage == "analyst", "unexpected model stage")
        kind = "success" if "## Successful Trajectories (" in user else "failure"
        calls[kind] = {
            "system": digest(system),
            "user": digest(user),
            "asks_notes": "appendix_notes" in system,
        }
        reply = {"batch_size": 1, "patch": {"edits": [{"op": "append", "content": kind + " edit"}]}}
        if calls[kind]["asks_notes"] or unsolicited:
            reply["appendix_notes"] = [kind + " note"]
        return json.dumps(reply), {}

    merge_input = []

    def merge_stub(*, user, stage, **kwargs):
        require(stage == "merge", "unexpected model stage")
        groups = json.loads(user.rsplit("\n\n", 1)[-1])
        merge_input.extend(e["content"] for group in groups for e in group["edits"])
        return json.dumps({"edits": []}), {}

    cfg = {"skill_aware_appendix_source": source, "skill_aware_consolidate_threshold": 0}
    with (
        patch.dict(skill_aware._RUNTIME),
        patch.object(prompts, "_PROMPTS_DIR", str(TEMPLATES)),
        patch.object(reflect, "chat_optimizer", fixture),
        patch.object(aggregate, "chat_optimizer", merge_stub),
    ):
        trainer.configure_skill_aware_reflection(True, source)
        raw = env.reflect(cases, doc, str(directory), random_seed=17)
        failed, succeeded = trainer._normalise_patches(raw)
        aggregate.merge_patches(doc, failed, succeeded, workers=1, verbose=False)
        updated = trainer._flush_skill_aware_appendix(doc, raw, {}, str(directory), cfg)
    return {
        "source": source,
        "skip_success": skip_success,
        "unsolicited": unsolicited,
        "calls": calls,
        "merge_input": merge_input,
        "body_groups": [len(failed), len(succeeded)],
        "written": appendix.extract_appendix_notes(updated),
    }


def probes():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        both = probe(root / "both", "both")
        normal = probe(root / "normal", "failure_only")
        extra = probe(root / "extra", "failure_only", unsolicited=True)
        full = probe(root / "full", "both", skip_success=True)
        reuse = probe(root / "both", "failure_only")
    require(
        both["calls"]["failure"] == normal["calls"]["failure"]
        and both["calls"]["success"]["user"] == normal["calls"]["success"]["user"]
        and both["calls"]["success"]["asks_notes"]
        and not normal["calls"]["success"]["asks_notes"],
        "unexpected analyst prompts",
    )
    require(
        both["merge_input"]
        == normal["merge_input"]
        == extra["merge_input"]
        == ["failure edit", "success edit"],
        "missing edit",
    )
    require(
        normal["written"] == full["written"] == ["failure note"] and full["body_groups"] == [1, 0],
        "failed control",
    )
    require(
        extra["written"] == both["written"] == reuse["written"] == ["failure note", "success note"]
        and not reuse["calls"],
        "check upstream source behavior",
    )
    return {
        "both": both,
        "failure_notes": normal,
        "unexpected_field": extra,
        "skip_success": full,
        "reuse_directory": reuse,
    }


class PrintReplay(sar_diagnosis.TraceReplay):
    """Capture model inputs only after the recorded request hash matches."""

    def __init__(self, *args):
        super().__init__(*args)
        self.first = {}

    async def send(self, arm, role, allowed, request, send):
        item = self.source[len(self.rows)]
        response = await super().send(arm, role, allowed, request, send)
        if role == "optimizer" and item["step"] == 1:
            self.first[item["n"]] = [m["content"] for m in json.loads(request.content)["messages"]]
        return response


def print_trace(meter, run):
    from skillopt.engine import trainer

    from packages.optimizers.skillopt_worker import TEMPLATES

    step = run["trace"]["attempts"][0]
    require(step["round"] == 1 and step["decision"] == "accepted", "wrong checkpoint")
    calls = dict(zip(meter.first, step["calls"], strict=True))
    require(
        [c["stage"] for c in step["calls"][:7]]
        == ["analyst"] * 4 + ["merge"] * 2 + ["lr_autonomous"],
        "stage drift",
    )
    raw = []
    trace = []
    batch = next(b for b in run["trace"]["batches"] if b["partition"] == "train")
    failures = {f"D{int(f['task_id']) + 1:02}": f["wrong_fields"] for f in batch["failures"]}
    for i in range(41, 47):
        row = run["receipts"][i - 1]
        call = calls[i]
        system, user = meter.first[i]
        item = {"receipt": i, "request_sha256": row["request_sha256"], "stage": call["stage"]}
        trace.append(item)
        if i <= 44:
            source, keys = meter.analysts[i]
            require(
                source == call["source"]
                and all((k in failures) == (source == "failure") for k in keys),
                "wrong source",
            )
            item.update(
                source=source,
                cases=keys,
                wrong_fields={k: failures.get(k, []) for k in keys},
                evidence_count=user.count("判分依据："),
            )
            if "response_issue" in call:
                require(
                    call["response_issue"]["code"] == "invalid_json", "unexpected response issue"
                )
                item["issue"] = call["response_issue"]
                continue
            obj = json.loads(row["content"])
            obj["source_type"] = source
            raw.append(obj)
            item.update(batch_size=obj["batch_size"])
        else:
            prompt = "merge_failure" if i == 45 else "merge_final"
            require(system == (TEMPLATES / (prompt + ".md")).read_text(), "merge template drift")
            groups = json.loads(
                user.split(" total, merge level 1)\n", 1)[1]
                if i == 45
                else user.rsplit("\n\n", 1)[1]
            )
            require(
                all(
                    x not in user
                    for x in ("#### Hidden Reference", "判分依据：", "### Trajectory ")
                )
                and all(row["question"] not in user for row in meter.p["cases"].values()),
                "unexpected case in merge",
            )
            if i == 45:
                failed, success = trainer._normalise_patches(raw)
                require(len(success) == 1 and groups == failed, "failure inputs changed")
                combined = json.loads(row["content"])
                for edit in combined["edits"]:
                    edit["merge_level"] = 1
            else:
                require(groups == [combined, success[0]], "final inputs changed")
            item.update(template=prompt, inputs=groups, reasoning=call["reasoning"])
        edits = call["proposals"]
        item["review_edits"] = [edit for edit in edits if "复核" in edit["content"]]
        require(len(item["review_edits"]) == 1, "unexpected disposition proposal")

    rule = trace[-1]["review_edits"][0]
    require(rule == trace[-2]["review_edits"][0], "final merge changed the clause")
    require(
        step["merged_edits"] == json.loads(run["receipts"][45]["content"])["edits"], "pool drift"
    )
    idx = step["merged_edits"].index(rule)
    picked = step["ranking"]["selected_indices"]
    position = picked.index(idx)
    require(
        step["edits"][position] == rule
        and step["edit_statuses"][position] == "applied_replace"
        and rule["content"] in run["versions"][str(step["candidate_id"])],
        "not applied",
    )
    require(
        step["appendix_checks"][0]["before"] == step["appendix_checks"][0]["after"] == [],
        "nonempty appendix",
    )
    return {
        "replayed": len(run["receipts"]),
        "messages": trace,
        "lr": step["lr_decision"],
        "ranking": step["ranking"],
        "applied_rule_index": idx,
        "lost": step["development"]["lost_checks"],
        "validation": [
            sum(b["scores"])
            for b in run["trace"]["batches"]
            if b["partition"] == "validation" and b["candidate_id"] in (None, step["candidate_id"])
        ],
    }


async def diagnose():
    require(version("skillopt") == "0.2.0", "not the audited release")
    record = json.loads(gzip.decompress((ROOT / "receipts.json.gz").read_bytes()))
    print_only = {
        "plan": {"tasks": {"print": sar_study.training_task(record["plan"]["tasks"]["print"])}},
        "results": {"print": {"search": record["results"]["print"]["search"]}},
    }
    report = {"skillopt": version("skillopt"), "simulation": probes(), "print": {}}

    def collect(name, arm, meter, run):
        report["print"][arm] = print_trace(meter, run)

    await rewrite_review.replay(
        print_only, trial=basis_study, meter_type=PrintReplay, inspect_run=collect
    )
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
        require(digest(report) == digest(load(REPORT)), "report drift")
    print(
        "offline probes",
        len(report["simulation"]),
        "print receipts",
        sum(r["replayed"] for r in report["print"].values()),
    )


if __name__ == "__main__":
    main()
