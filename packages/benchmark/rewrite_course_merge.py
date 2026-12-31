"""Reconstruct the archived fourth course Rewrite path without calling a provider."""

import asyncio
import gzip
import json
import tempfile
from importlib.metadata import version
from pathlib import Path

from packages.benchmark import rewrite_diagnosis, sar_diagnosis, sar_review, sar_study
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require

REPORT = rewrite_diagnosis.ROOT.parents[1] / "2026-12-27/rewrite-course-merge.json"


class CourseReplay(sar_diagnosis.TraceReplay):
    def __init__(self, *args):
        super().__init__(*args)
        self.inputs = {}

    async def send(self, arm, role, allowed, request, send):
        item = self.source[len(self.rows)]
        response = await super().send(arm, role, allowed, request, send)
        if role == "optimizer":
            self.inputs[item["n"]] = [m["content"] for m in json.loads(request.content)["messages"]]
        return response


async def replay():
    require(version("skillopt") == "0.2.0", "check installed release")
    with gzip.open(rewrite_diagnosis.ROOT / "receipts.json.gz") as f:
        saved = json.load(f)
    task = sar_study.training_task(saved["plan"]["tasks"]["course"])
    original = saved["results"]["course"]["search"]["rewrite"]
    del saved
    with tempfile.TemporaryDirectory() as tmp:
        m = sar_review.replay_meter(tmp, "course", "rewrite", task, original, CourseReplay)
        got = await rewrite_diagnosis.trial.train(m, "offline")
        require(len(m.rows) == len(m.source), "missing receipt")
        for field in ("trace", "versions", "retained", "stop", "tokens", "peak_uncached_micro_cny"):
            require(digest(got[field]) == digest(original[field]), f"{field} drift")
    return task, original, m


def rows_for(run, e):
    from packages.benchmark.rewrite_diagnosis import receipt_index

    key = tuple(e["development_execution_ids"])
    (batch,) = [b for b in run["trace"]["batches"] if tuple(b["execution_ids"]) == key]
    require(batch["partition"] == "train", "wrong split")
    return batch, receipt_index(run)[key]


def preview(task, run, meter, step, receipt):
    """Reformat an isolated historical failure batch, never reuse responses after a change."""
    from types import SimpleNamespace

    from skillopt.gradient.reflect import fmt_minibatch_trajectories

    from packages.benchmark.basis_minibatch import snapshot
    from packages.benchmark.grading_basis import development_basis
    from packages.optimizers.skillopt_review import reflection_reason

    batch, rows = rows_for(run, run["trace"]["attempts"][step - 1])
    cases = task["cases"]
    basis = development_basis("course", cases)
    order = meter.analysts[receipt][1]
    errors = {f"D{int(f['task_id']) + 1:02}": f for f in batch["failures"]}
    require(set(order) == set(errors), "failure split drift")
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d)
        items = snapshot(folder, cases, rows, batch, order + sorted(set(rows) - set(order)))[
            : len(order)
        ]
        old = fmt_minibatch_trajectories(items, str(folder / "predictions"))
        original = meter.inputs[receipt][1]
        require(original.endswith(old) and "判分依据：" not in old, "archived trajectory drift")
        details = {}
        for key, item in zip(order, items, strict=True):
            case = SimpleNamespace(**cases[key])
            item["fail_reason"] = reflection_reason(dict(errors[key]), case, basis)
            details[key] = item["fail_reason"]
        new = fmt_minibatch_trajectories(items, str(folder / "predictions"))
        require(new.count("判分依据：") == len(items), "missing rationale")
        return {
            "step": step,
            "receipt": receipt,
            "matched_original_trajectories": True,
            "offline_only_no_new_response": True,
            "example_reasons": details,
        }


def trace(task, run, m):
    from skillopt.engine.trainer import _normalise_patches
    from skillopt.utils import extract_json

    from packages.benchmark.epoch_coverage import course
    from packages.optimizers.skillopt_worker import TEMPLATES

    attempt = run["trace"]["attempts"][-1]
    require(attempt["round"] == 6 and attempt["upstream_action"] == "accept_new_best", "wrong step")
    receipts = {r["n"]: r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == 6}
    require(list(receipts) == list(range(318, 327)), "optimizer order")
    replies = {i: extract_json(x["content"]) for i, x in receipts.items()}
    users = {i: m.inputs[i][1] for i in receipts}
    cases = {k: v for k, v in task["cases"].items() if v["partition"] == "train"}
    require(len(cases) == 24, "wrong development split")
    batch, rows = rows_for(run, attempt)
    (scored,) = [
        b
        for b in run["trace"]["batches"]
        if b["partition"] == "train" and b["candidate_id"] == attempt["candidate_id"]
    ]
    newrows = rewrite_diagnosis.receipt_index(run)[tuple(scored["execution_ids"])]
    stages = []
    for i, c in zip(receipts, attempt["calls"], strict=True):
        s = {
            "receipt": i,
            "stage": c["stage"],
            "request_sha256": receipts[i]["request_sha256"],
            "has_history": "## Previous Steps in This Epoch" in users[i],
            "questions": [k for k, v in cases.items() if v["question"] in users[i]],
        }
        if i in m.analysts:
            side, ids = m.analysts[i]
            require(side == c["source"] and sorted(ids) == sorted(s["questions"]), "source drift")
            for k in ids:
                require(
                    cases[k]["expected_answer"] in users[i] and rows[k]["content"] in users[i],
                    "missing trajectory",
                )
            s.update(side=side, order=ids)
        else:
            require(not s["questions"], "unexpected raw trajectory")
        stages.append(s)
    raw = []
    groups = {}
    for i in range(318, 322):
        source, ids = m.analysts[i]
        reply = replies[i]
        raw.append({**reply, "source_type": source})
        groups[str(i)] = {
            "source": source,
            "cases": ids,
            "proposals": len(reply["patch"]["revise_suggestions"]),
            "items": [
                q
                for q in reply["patch"]["revise_suggestions"]
                if "复核" in q["title"] or "资格与占用" in q["title"]
            ],
        }
    require(sorted(k for g in groups.values() for k in g["cases"]) == sorted(cases), "missing case")
    failure, success = _normalise_patches(raw, "rewrite_from_suggestions")
    require(len(failure) == 1 and len(success) == 2, "wrong merge groups")
    require(
        users[322].endswith(json.dumps(success, ensure_ascii=False, indent=2)),
        "success payload drift",
    )
    # Official _merge_batch adds the hierarchy level to each returned suggestion.
    for suggestion in replies[322]["revise_suggestions"]:
        suggestion["merge_level"] = 1
    require(
        users[323].endswith(json.dumps([failure[0], replies[322]], ensure_ascii=False, indent=2)),
        "final merge drift",
    )
    require(
        m.inputs[323][0].strip() == (TEMPLATES / "merge_final_rewrite.md").read_text().strip(),
        "merge prompt drift",
    )
    final = replies[323]["revise_suggestions"]
    choice = replies[325]["selected_indices"]
    require(
        final == attempt["merged_suggestions"] and choice == attempt["ranking"]["selected_indices"],
        "selection drift",
    )
    selected = [final[i] for i in choice]
    require(
        selected == attempt["selected_suggestions"]
        and json.dumps(selected, ensure_ascii=False, indent=2) in users[326],
        "rewrite payload",
    )
    require(replies[324]["risk_notes"] == attempt["lr_decision"]["risk_notes"], "risk drift")
    warning = replies[324]["risk_notes"][0]
    require(
        all(warning not in users[i] and "risk_notes" not in users[i] for i in (325, 326)),
        "risk propagation changed",
    )
    body = run["versions"][str(run["retained"])]
    require(replies[326]["new_skill"].rstrip() == body.rstrip(), "retained mismatch")
    contrast = {}
    for k, v in cases.items():
        facts, ref, _ = course(v["question"])
        require(ref == json.loads(v["expected_answer"]), "reference drift")
        _, _, study, free, held, access, _, _ = facts
        if study != "先修合格" or not (access and ref["占席"]):
            continue
        (analyst,) = [i for i in range(318, 322) if k in m.analysts[i][1]]
        contrast[k] = {
            "receipt": analyst,
            "free": free,
            "reserved": held,
            "ordinary": free - held,
            "expected": ref["复核"],
            "working": json.loads(rows[k]["content"])["复核"],
            "candidate": json.loads(newrows[k]["content"])["复核"],
            "working_receipt": rows[k]["n"],
            "candidate_receipt": newrows[k]["n"],
        }
    return {
        "archive": "rewrite-04/course/rewrite",
        "offline_replayed": len(m.rows),
        "calls": stages,
        "reflection": groups,
        "contrast": contrast,
        "step5_summary_in_failure_input": [
            l for l in users[318].splitlines() if "参考结果显示普通录取" in l
        ],
        "success_merge": replies[322]["revise_suggestions"][2],
        "final_merge": [final[i] for i in (0, 1, 4)],
        "budget": replies[324]["learning_rate"],
        "risk": warning,
        "risk_forwarded": False,
        "choice": choice,
        "written": [l for l in body.splitlines() if "视为实际占用" in l or "录取占席即" in l],
        "working_correct": int(sum(batch["scores"])),
        "candidate_correct": int(sum(scored["scores"])),
        "isolated_feedback_preview": [preview(task, run, m, n, i) for n, i in ((5, 245), (6, 318))],
    }


async def diagnose():
    return trace(*await replay())


def main():
    import argparse
    import io
    from contextlib import redirect_stdout

    from packages.benchmark.materials import load
    from packages.benchmark.skillopt_refund import write

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    with redirect_stdout(io.StringIO()):
        report = asyncio.run(diagnose())
    if args.export:
        write(REPORT, report)
    require(digest(load(REPORT)) == digest(report), "report drift")
    print("offline only", report["offline_replayed"], "archived calls verified")


if __name__ == "__main__":
    main()
