"""Reproducible offline checks of pre-existing development and validation receipts."""

import gzip
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from packages.benchmark.materials import digest
from packages.evaluation.graders import Grader
from packages.optimizers import skillopt_runtime as runtime

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "docs/checkpoints/2026-12-27"
INSPECT = ROOT / "vendor-pkgs/repeat-env/bin/python"
GRADER = Grader(kind="json")
SOURCES = (("paired", "B"), ("rotating", "B"), ("retention", "v1"))


def _worker(name, vectors, python, upstream=False):
    with tempfile.TemporaryDirectory() as tmp:
        args = [str(python), "-I", str(Path(__file__).resolve().with_name(name + ".py"))]
        if upstream:
            archive = Path(tmp) / "verified.zip"
            archive.write_bytes(runtime.source_bytes())
            args.append(f"{archive}/SkillOpt-{runtime.REVISION}")
        proc = subprocess.run(
            args,
            check=False,
            input=json.dumps(vectors),
            text=True,
            capture_output=True,
            cwd=tmp,
            env={"HOME": tmp, "PYTHONUTF8": "1"},
            timeout=60,
        )
        if proc.returncode:
            raise RuntimeError(proc.stderr[-1200:])
        return json.loads(proc.stdout)


def repeat_scores(epochs):
    """Each epoch maps sample IDs to (request + reference digest, binary score dict)."""
    if len(epochs) < 2 or not epochs[0] or any(e.keys() != epochs[0].keys() for e in epochs):
        raise ValueError("Incomplete repeat sample")
    ids = sorted(epochs[0])
    vectors = []
    for key in ids:
        ref, metrics = epochs[0][key]
        attempts = []
        for epoch in epochs:
            identity, scores = epoch[key]
            if (
                not ref
                or identity != ref
                or scores.keys() != metrics.keys()
                or "whole" not in scores
            ):
                raise ValueError("Repeat request, reference or fields changed")
            if any(x not in (0, 1) for x in scores.values()):
                raise ValueError("Expected binary scores")
            attempts.append([int(scores[k]) for k in metrics])
        vectors.append(attempts)
    reduced = _worker("inspect_repeats", vectors, INSPECT)
    means = reduced.pop("means")
    items = {}
    for key, values in zip(ids, means, strict=True):
        avg = dict(zip(epochs[0][key][1], values, strict=True))
        items[key] = {
            "whole": [int(e[key][1]["whole"]) for e in epochs],
            "means": avg,
            "varying": [k for k, v in avg.items() if 0 < v < 1],
        }
    return {**reduced, "samples": items}


def scores(task, row):
    case = task["cases"][row["case"]]
    if case["partition"] not in {"train", "validation"} or row["role"] != "target" or row["probe"]:
        raise ValueError("Expected development or validation answer")
    ref = case["expected_answer"]
    checks = GRADER.passed_checks(row["content"], ref)
    return {
        "whole": int(GRADER.grade(row["content"], ref)[0]),
        **{
            "/" + name: int("/" + name in checks)
            for name in sorted(json.loads(case["expected_answer"]))
        },
    }


def originals(batch, arm):
    epoch = {}
    for name, task in batch["plan"]["tasks"].items():
        for row in batch["results"][name][arm]["receipts"][:28]:
            key = name + "/" + row["case"]
            if (
                key in epoch
                or row["shared"]
                or not row["request_sha256"]
                or row["system_sha"] != digest(task["seed"])
            ):
                raise ValueError("Expected distinct original calls")
            case = task["cases"][row["case"]]
            identity = digest([row["request_sha256"], case["question"], case["expected_answer"]])
            epoch[key] = (identity, scores(task, row))
    if len(epoch) != 56:
        raise ValueError("Missing original receipts")
    return epoch


def pairs(batch):
    events, vectors = [], []
    for name, task in batch["plan"]["tasks"].items():
        for arm in ("v1", "v2"):
            data = batch["results"][name][arm]
            tr = data["trace"]
            steps = tr["attempts"]
            reference = tr["appendix"][0]["best_version_id"]
            previous = 0

            def validation(step, data=data, task=task):
                selected = [
                    r
                    for r in data["receipts"]
                    if r["step"] == step and (r["case"] or "").startswith("V")
                ]
                by_id = {r["case"]: scores(task, r) for r in selected}
                if set(by_id) != {f"V{i:02d}" for i in range(1, 13)} or len(selected) != 12:
                    raise ValueError("Incomplete validation")
                return by_id

            for i, (a, z) in enumerate(zip(steps, tr["appendix"][1:], strict=True), 1):
                if (
                    a["validation_reference_version_id"] != reference
                    or a["round"] != z["round"]
                    or i != a["round"]
                    or (i < len(steps) and steps[i]["parent_version_id"] != z["version_id"])
                ):
                    raise ValueError("Invalid historical lineage")
                before, after = validation(previous), validation(i)
                keys = sorted(before)
                if keys != sorted(after):
                    raise ValueError("Validation samples changed")
                vectors.append(
                    [[list(source[k].values()) for k in keys] for source in (before, after)]
                )
                changed = z["parent_version_id"] != z["version_id"]
                events.append(
                    {
                        "task": name,
                        "arm": arm,
                        "step": i,
                        "reference_step": previous,
                        "official": a["upstream_action"],
                        "post_gate_change": changed,
                        "inherited_next": changed and i < len(steps),
                        "lost_fields": [
                            k + f
                            for k in keys
                            for f, x in before[k].items()
                            if f != "whole" and x and not after[k][f]
                        ],
                    }
                )
                if a["decision"] == "accepted":
                    previous = i
                reference = z["best_version_id"]
    results = _worker("skillopt_gate_audit", vectors, sys.executable, True)
    for event, result in zip(events, results, strict=True):
        if event["official"] != result["hard"]["action"]:
            raise ValueError("Historical hard gate mismatch")
        for metric in result.values():
            metric["regressions"] = [f"V{i + 1:02d}" for i in metric["regressions"]]
        event["fixed_pair"] = result
    return events


def audit():
    epochs = []
    for name, arm in SOURCES:
        with gzip.open(DATA / f"{name}-skill-01/receipts.json.gz", "rt", encoding="utf-8") as f:
            batch = json.load(f)
        epochs.append(originals(batch, arm))
    return {
        "revision": runtime.REVISION,
        "sources": SOURCES,
        "originals": repeat_scores(epochs),
        "historical_pairs": pairs(batch),
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
