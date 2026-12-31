"""Frozen observatory comparison using isolated Codex subscription turns. No training."""

import argparse
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from itertools import islice
from pathlib import Path

from packages.evaluation.comparison import Candidate, Case, Plan, fingerprint
from packages.evaluation.graders import Grader
from packages.evaluation.skill_bundle import encode, parse
from scripts import codex_development as development
from scripts import codex_probe as probe
from scripts.observatory_pilot_data import expected

SOURCE = probe.ROOT / "docs/checkpoints/2026-12-30/codex-development-01"
ARCHIVE = SOURCE.with_name("codex-acceptance-01")
OUT = probe.ROOT / "benchmark_runs/codex-acceptance-01"
FREEZE = "5c0ba0e368b537d8b6c6c909c1bf30af72e4ba79a850df63365c212ad05d22a4"
# The public development pack omits sealed families. Only the previously checked
# panel can be replayed without consulting that private index.
FROZEN_CASES = "e13f01e0dd95f58e4a81cc38eb0b52c3e86ac2a68e21114586bdaf9445eff198"
ROLES = ("original", "revised")
GRADER = Grader(kind="json")


def load(path):
    return parse(path.read_text())


def frozen_versions():
    freeze = load(ARCHIVE / "frozen.json")
    record = load(SOURCE / "report.json")
    if (
        fingerprint(freeze) != FREEZE
        or fingerprint(record) != freeze["source_report_sha"]
        or fingerprint(probe.CLI) != freeze["subscription_cli_sha"]
        or parse(record["turns"][8]["answer"])["prompt"].strip() != record["revised"]
    ):
        raise ValueError("changed freeze or source")
    for role, root in zip(ROLES, (probe.PACK, SOURCE), strict=True):
        doc = (root / "SKILL.md").read_text()
        stamp = freeze["versions"][role]
        if (
            probe.digest(doc) != stamp["document_sha"]
            or doc.split("\n---\n", 1)[1].strip() != record[role]
            or fingerprint(record[role]) != stamp["body_sha"]
        ):
            raise ValueError("body differs from the frozen skill")
    return {role: record[role] for role in ROLES}


def cases(groups):
    # Only development records and family indexes are needed to exclude training overlaps.
    old = set()
    prior_families = set()
    for pack, count in ((probe.PACK, 16), (probe.ROOT / "examples/iteration-observatory", 3)):
        index = load(pack / ("families.json" if pack == probe.PACK else "simulation.json"))
        split = index if pack == probe.PACK else index["families"]
        prior_families.update(split)
        with (pack / "dataset.jsonl").open() as stream:
            for text in islice(stream, count):
                row = parse(text)
                if split[row["family"]] != "train":
                    raise ValueError("unexpected training prefix")
                old.add(row["input"]["观测参数"])
    values = [v for group in groups.values() for v in group]
    if (
        len(groups) != 4
        or any(len(g) != 4 for g in groups.values())
        or len(set(values)) != 16
        or old.intersection(values)
        or prior_families.intersection(groups)
    ):
        raise ValueError("reused family or input, or incomplete question set")
    if fingerprint(groups) != FROZEN_CASES:
        raise ValueError("question panel differs from the frozen cases")
    return {
        f"n{i * 4 + j:02}": (family, value)
        for i, (family, group) in enumerate(groups.items())
        for j, value in enumerate(group, 1)
    }


def prepare():
    bodies = frozen_versions()
    inputs = cases(load(ARCHIVE / "cases.json"))
    grader_sha = fingerprint(GRADER.model_dump())
    plan = Plan(
        cases=tuple(
            Case(
                "observatory",
                "locked_test",
                uid,
                family,
                fingerprint([family, params]),
                fingerprint(encode(expected(params))),
                grader_sha,
            )
            for uid, (family, params) in inputs.items()
        ),
        candidates=tuple(Candidate(k, {"observatory": fingerprint(v)}) for k, v in bodies.items()),
        repeats=2,
        context={
            "model": "codex-subscription",
            "tools": {},
            "permissions": "read-only",
            "requests": 64,
            "micro_cny": 0,
            "freeze": FREEZE,
            "cli": probe.CLI,
        },
    )
    # Reverse the order of the two versions across repeats and alternate the first arm by case.
    jobs = []
    for key, contract in sorted(
        plan.expected(),
        key=lambda item: (
            item[0].repeat,
            item[0].case,
            (int(item[0].case[1:]) + item[0].repeat + ROLES.index(item[0].candidate)) % 2,
        ),
    ):
        family, params = inputs[key.case]
        params_json = json.dumps({"观测参数": params}, ensure_ascii=False, indent=2)
        prompt = (
            development.PREFIX
            + bodies[key.candidate]
            + f"\n为{family}生成本次观测执行单。\n{params_json}\n只返回 JSON。"
        )
        jobs.append(
            (
                {
                    "turn": len(jobs) + 1,
                    "key": asdict(key),
                    "contract": contract,
                    "prompt_sha256": probe.digest(prompt),
                },
                prompt,
            )
        )
    if len(jobs) != 64 or len({i["prompt_sha256"] for i, _ in jobs}) != 32:
        raise ValueError("unexpected request set")
    return plan, inputs, jobs


def manifest(plan, jobs):
    return {
        "plan": asdict(plan),
        "requests": [row for row, _ in jobs],
        "runtime": fingerprint([Path(__file__).read_text(), Path(probe.__file__).read_text()]),
    }


def record(out, job):
    identity, prompt = job
    path = out / f"{identity['turn']:02}.json"
    row = {**identity, "status": "started"}
    with path.open("x") as f:
        f.write(encode(row))
    start = time.monotonic()
    try:
        thread, usage, answer = probe.answer(prompt)
        row.update(status="completed", thread_sha256=thread, usage=usage, answer=answer)
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        row.update(status="stopped", error=type(exc).__name__)
        raise RuntimeError(f"stopped at {identity['turn']}: {type(exc).__name__}") from None
    finally:
        row["seconds"] = round(time.monotonic() - start, 2)
        development.save(path, row)
    print(identity["turn"], row["seconds"], flush=True)
    return thread


def run(out, seal):
    plan, _, jobs = prepare()
    spec = manifest(plan, jobs)
    if fingerprint(spec) != seal:
        raise ValueError("unconfirmed plan")
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    development.save(out / "plan.json", spec)
    start = time.monotonic()
    seen = {record(out, jobs[0])}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(1, len(jobs), 4):
            for thread in pool.map(lambda job: record(out, job), jobs[i : i + 4]):
                if thread in seen:
                    raise ValueError("thread reused")
                seen.add(thread)
    development.save(
        out / "completed.json",
        {"plan_sha": seal, "sessions": len(seen), "seconds": round(time.monotonic() - start, 2)},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    if args.confirm:
        run(OUT, args.confirm)
    else:
        p, _, tasks = prepare()
        print("Preview only. 64 Codex subscription turns:", fingerprint(manifest(p, tasks)))
