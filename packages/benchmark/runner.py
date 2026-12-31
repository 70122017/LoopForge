"""Orchestration and hash-verified replay of fixed artifacts."""

from __future__ import annotations

import json
from pathlib import Path

from . import grading, reporting
from .execution import WORKER, Meter, execute, fixture_plan, request_for
from .materials import GROUPS, SOURCE, canonical, digest, load, schedule, versions


def preview(frozen):
    cfg = frozen["config"]
    cases = len(frozen["cases"])
    base = cfg["repeats"] * cases
    return {
        "source": SOURCE,
        "groups": len(GROUPS),
        "cases": cases,
        "repeats": cfg["repeats"],
        "tasks": base * len(GROUPS),
        "external_requests": 0,
        "max_simulated_calls": min(
            cfg["max_calls"], base * sum(1 if g[0] == "direct" else 4 for g in GROUPS.values())
        ),
        "max_tokens": cfg["max_tokens"],
        "max_simulated_seconds": cfg["max_seconds"],
        "trial_timeout_ms": cfg["timeout_ms"],
    }


def manifest(frozen):
    return {
        "schema": 1,
        "plan": preview(frozen),
        "versions": versions(frozen),
        "seed": frozen["config"]["seed"],
        "model": frozen["config"]["model"],
        "sampling": "deterministic_fixture",
        "reasoning": "simulated",
        "sdk": None,
        "pricing": None,
        "materials_sha256": digest(frozen),
        "grading_sha256": digest(Path(grading.__file__).read_bytes()),
        "reporting_sha256": digest(Path(reporting.__file__).read_bytes()),
        "worker_sha256": digest(WORKER.read_bytes()),
        "inputs": {k: v["input_sha256"] for k, v in frozen["cases"].items()},
    }


def trial(frozen, identity, version, response):
    group, cid, repeat = identity
    case = frozen["cases"][cid]
    return {
        "source": SOURCE,
        "group": group,
        "case_id": cid,
        "repeat": repeat,
        "dataset_id": case["dataset_id"],
        "split": case["split"],
        "input_sha256": case["input_sha256"],
        "prompt_sha256": version["prompt_sha256"],
        "skill_sha256": version["skill_sha256"],
        "response": response,
        "score": grading.grade(case, frozen["keys"][cid], version["profile"], response),
    }


def serialize(value):
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"


def run(frozen, out, planner=fixture_plan):
    spec = manifest(frozen)
    out.mkdir(parents=True, exist_ok=False)
    (out / "frozen.json").write_text(serialize(frozen), encoding="utf-8")
    meter = Meter(frozen["config"])
    rows = []
    with (out / "results.jsonl").open("x", encoding="utf-8") as stream:
        for identity in schedule(frozen):
            group, cid, repeat = identity
            version = spec["versions"][group]
            req = request_for(frozen, version, frozen["cases"][cid], repeat)
            response = execute(req, meter, planner)
            row = trial(frozen, identity, version, response)
            rows.append(row)
            stream.write(canonical(row) + "\n")
    summary = reporting.summarize(rows, frozen)
    (out / "summary.json").write_text(serialize(summary), encoding="utf-8")
    (out / "report.md").write_text(reporting.report(summary, rows, frozen), encoding="utf-8")
    spec["files"] = {
        name: digest((out / name).read_bytes())
        for name in ("frozen.json", "results.jsonl", "summary.json", "report.md")
    }
    (out / "manifest.json").write_text(serialize(spec), encoding="utf-8")
    (out / "manifest.sha256").write_text(
        digest((out / "manifest.json").read_bytes()) + "\n", encoding="ascii"
    )
    return summary


def replay(out):
    """Read frozen records only. Never import or execute historical Python code."""
    if (
        digest((out / "manifest.json").read_bytes())
        != (out / "manifest.sha256").read_text().strip()
    ):
        raise ValueError("Manifest checksum mismatch")
    spec = load(out / "manifest.json")
    files = {}
    for name in ("frozen.json", "results.jsonl", "summary.json", "report.md"):
        data = (out / name).read_bytes()
        if digest(data) != spec["files"][name]:
            raise ValueError(f"Checksum mismatch for {name}")
        files[name] = data
    frozen = json.loads(files["frozen.json"])
    if (
        spec["schema"] != 1
        or digest(frozen) != spec["materials_sha256"]
        or spec["versions"] != versions(frozen)
        or spec["plan"] != preview(frozen)
    ):
        raise ValueError("Frozen materials or version mismatch")
    if spec["grading_sha256"] != digest(Path(grading.__file__).read_bytes()) or spec[
        "reporting_sha256"
    ] != digest(Path(reporting.__file__).read_bytes()):
        raise ValueError("Grading or reporting version mismatch")
    rows = []
    for line, identity in zip(files["results.jsonl"].splitlines(), schedule(frozen), strict=True):
        saved = json.loads(line)
        row = trial(frozen, identity, spec["versions"][identity[0]], saved["response"])
        if canonical(row) != canonical(saved):
            raise ValueError("Replayed trial differs")
        rows.append(row)
    summary = reporting.summarize(rows, frozen)
    if canonical(summary) != canonical(json.loads(files["summary.json"])):
        raise ValueError("Replayed summary differs")
    if reporting.report(summary, rows, frozen) != files["report.md"].decode("utf-8"):
        raise ValueError("Replayed report differs")
    return summary
