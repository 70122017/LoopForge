"""Bind frozen SkillOpt bodies to offline OpenCode file trials and replay their evidence."""

import argparse
import os
import shutil
import subprocess
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.evaluation.agent_delivery import digest
from packages.evaluation.comparison import TrialKey, fingerprint, pair_metrics
from packages.evaluation.dimensions import agent_evidence, evaluate
from packages.evaluation.skill_bundle import Bundle, encode, lines
from scripts import skill_runtime as runtime
from scripts.iteration_offline import summary, write
from scripts.skill_eval import load
from scripts.skill_sandbox import Fixture

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples/iteration-observatory"
VERSIONS = ("original", "final")
FILES = ("config.yaml", "dataset.jsonl", "fixture.jsonl", "overrides.json")


def documents(pack, training):
    index = summary(training)
    seed = Bundle(pack)
    preview = index["preview"]
    config = load(pack / "simulation.json")
    # Archives predate the explicit legacy marker. All other fields remain signed.
    if "skillopt_profile" not in preview and config.get("skillopt_profile") == "legacy":
        del config["skillopt_profile"]
    if (
        preview["manifest"] != seed.manifest
        or preview["simulation_sha"] != fingerprint(config)
        or index["mode"] != "simulation"
    ):
        raise ValueError("training pack mismatch")
    header, body = seed.skill.split("\n---\n", 1)
    lane = load(training / "training.json")["skill"]["skillopt"]
    frozen = load(training / "frozen.json")["versions"]["skill"]["skillopt"]
    docs = {}
    for name in VERSIONS:
        text = lane["versions"][str(lane["milestones"][name])]
        if fingerprint(text) != frozen[name] or (name == "original" and text != body.strip()):
            raise ValueError("SkillOpt body mismatch")
        docs[name] = header + "\n---\n" + text + "\n"
    return index["frozen_sha"], docs


def prepare(pack, training, folder):
    frozen, docs = documents(pack, training)
    old = Bundle(pack)
    previous = {i.family.strip().casefold() for i in old.items.values()}
    inputs = {fingerprint(i.input) for i in old.items.values()}
    plans = {}
    for version, text in docs.items():
        work = folder / version
        work.mkdir()
        for file in FILES:
            shutil.copyfile(pack / "agent" / file, work / file)
        (work / "SKILL.md").write_text(text)
        bundle = Bundle(work)
        if (
            bundle.config.grader != "strict_json"
            or bundle.config.business != old.config.business
            or any(
                i.family.strip().casefold() in previous or fingerprint(i.input) in inputs
                for i in bundle.items.values()
            )
        ):
            raise ValueError("invalid execution pack or reused training data")
        plan = bundle.plan("simulation")
        plans[version] = replace(
            plan,
            candidates=tuple(c for c in plan.candidates if c.id in ("C", "D")),
            comparisons=(("C", "D"),),
            context={
                **plan.context,
                "version": version,
                "frozen_sha": frozen,
                "fixture_sha": runtime.sha((work / "fixture.jsonl").read_bytes()),
                "overrides_sha": runtime.sha((work / "overrides.json").read_bytes()),
                "grader_source": {
                    f: runtime.sha((runtime.VERIFIER / f).read_bytes())
                    for f in ("grader.py", "snapshot.py")
                },
            },
        )
    left, right = (plans[v] for v in VERSIONS)
    if (
        left.cases != right.cases
        or left.repeats != right.repeats
        or any(left.context[k] != right.context[k] for k in ("fixture_sha", "overrides_sha"))
    ):
        raise ValueError("execution cases or scripts changed")
    return plans


def audit(bundle, plan, data, replies, fixtures, overrides):
    business = bundle.config.business
    label = business + "-B"
    expected = dict(plan.expected())
    records = data["records"]
    official = data["official"][label]
    if (
        data["mode"] != "simulated"
        or data["failures"]
        or data["versions"] != {label: digest(bundle.skill)}
        or official["execution_status"] != "succeeded"
        or official["expected_attempts"] != len(expected)
        or official["scored_attempts"] != len(expected)
        or len(records) != len(expected)
        or set(replies) != {runtime.trial_id(r) for r in records}
        or set(fixtures) != bundle.items.keys()
        or not overrides.keys() <= fixtures.keys()
    ):
        raise ValueError("invalid sandbox run")
    for n, call in enumerate(data["usage"], 1):
        if call["n"] != n or call["label"] != label or call["cost"] != 0:
            raise ValueError("invalid simulation ledger")
    counts = Counter(c["job"] for c in data["usage"])
    grades, sources = {}, {}
    for record in records:
        uid, attempt = record["case"], record["repeat"]
        arm = {"A": "C", "B": "D"}[record["arm"]]
        available = arm == "D"
        key = TrialKey(record["business"], "execution", uid, attempt, arm)
        if key not in expected or key in grades or type(attempt) is not int:
            raise ValueError("unexpected or repeated attempt")
        info = replies[runtime.trial_id(record)]
        ev = agent_evidence(record, info, available=available)
        ops, route = ev.execution, ev.route
        reward = record["reward"]
        job = (
            f"{bundle.name}-opencode-{'with' if available else 'without'}-{uid}-attempt{attempt:03}"
        )
        if (
            record["positive"] is not bundle.items[uid].should_trigger
            or record["calls"] != counts.pop(job, None)
            or record["calls"] != ops["actions"] + 1
            or record["micro_cny"] != 0
            or reward["overall"] not in (0, 1)
            or reward["overall"] != reward["correct_file"]
            or not ops["input_preserved"]
            or not ops["read_before_write"]
            or ops["readback"] != "verified"
            or ops["allowed_successes"] != ops["actions"]
            or ops["blocked"]
            or ops["error"]
        ):
            raise ValueError(f"incomplete execution: {key}")
        fixture = fixtures[uid]
        load_expected = available and fixture.load_skill
        if available and (
            route["loads"] != int(load_expected)
            or load_expected
            and (route["timing"] != "after_input" or not route["loaded_before_write"])
        ):
            raise ValueError(f"scripted route mismatch: {key}")
        # Check what the simulator actually induced, independently of the business verdict.
        spec = overrides.get(uid, {})
        file = fixture.answer
        if load_expected and spec.get("when_loaded") in bundle.skill.splitlines():
            file = encode(spec["file"])
        reply = encode(spec["reply"]) if "reply" in spec else file
        if ev.answer != file or ev.final_reply != reply:
            raise ValueError(f"scripted output mismatch: {key}")
        sources[key] = ev
        grades[key] = bundle.score(
            key,
            expected[key],
            ev.answer,
            official=bool(reward["overall"]),
            source="verified_write",
            trace=record["trace_sha"],
        )
    report, _ = evaluate(plan, list(grades.values()), sources)
    if counts or not report["complete"]:
        raise ValueError("incomplete evidence or grade mismatch")
    report["local_gateway_calls"] = len(data["usage"])
    report["sandbox_seconds_sum"] = round(sum(r["seconds"] for r in records), 3)
    report["official"] = official
    report["receipts_sha"] = fingerprint([data, replies])
    report["skill_sha256"] = digest(bundle.skill)
    report["skill_document"] = bundle.skill
    report["trials"] = [
        {
            "receipt": "/".join(
                [business, "A" if k.candidate == "C" else "B", k.case, str(k.repeat)]
            ),
            "grade": asdict(g),
            "file": sources[k].answer,
            "reply": sources[k].final_reply,
            "route": sources[k].route,
            "delivery": sources[k].delivery,
            "execution": sources[k].execution,
        }
        for k, g in sorted(grades.items())
    ]
    return report, grades


def launch(work):
    nv = ROOT / "benchmark_runs/nvcheck"
    subprocess.run(
        [nv / "nv/bin/python", "-B", "-m", "scripts.iteration_sandbox", work.resolve()],
        cwd=ROOT,
        env={"PATH": f"{nv / 'bin'}:{os.environ['PATH']}", "HOME": str(work.resolve())},
        check=True,
    )


def verify(folder, plans):
    reports, versions = {}, {}
    traces = set()
    for version, plan in plans.items():
        work = folder / version
        bundle = Bundle(work)
        fixtures = [Fixture.model_validate(obj) for obj in lines(work / "fixture.jsonl")]
        if (
            len(fixtures) != len(bundle.items)
            or bundle.manifest != plan.context["manifest"]
            or runtime.sha((work / "fixture.jsonl").read_bytes()) != plan.context["fixture_sha"]
            or runtime.sha((work / "overrides.json").read_bytes()) != plan.context["overrides_sha"]
        ):
            raise ValueError("sandbox input drift")
        report, grades = audit(
            bundle,
            plan,
            load(work / "agent.json"),
            load(work / "replies.json"),
            {f.case: f for f in fixtures},
            load(work / "overrides.json"),
        )
        if any(g.trace in traces for g in grades.values()):
            raise ValueError("reused execution trace")
        traces.update(g.trace for g in grades.values())
        reports[version] = report
        versions[version] = grades
    old, new = (versions[v] for v in VERSIONS)
    pairs = [(a, new[k]) for k, a in old.items() if k.candidate == "D"]
    return {
        "mode": "scripted_local_opencode",
        "external_calls": 0,
        "micro_cny": 0,
        "independent_cases": len(plans["original"].cases),
        "cases": {uid: item.model_dump() for uid, item in bundle.items.items()},
        "sandbox_attempts": len(traces),
        "skill_final_vs_original": pair_metrics(pairs),
        "changes": [
            {"case": a.key.case, "repeat": a.key.repeat, "fixed": fixed, "harmed": harmed}
            for a, b in pairs
            for fixed, harmed in [a.changes_to(b)]
            if fixed or harmed
        ],
        "approval": "not_requested",
        "recovery": "untested",
        "runs": reports,
    }


def replay(pack, training, archive):
    # Rebuild contracts from the original pack, never from editable report fields.
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        plans = prepare(pack, training, folder)
        for version, plan in plans.items():
            src = archive / version
            if fingerprint(load(src / "plan.json")) != fingerprint(asdict(plan)):
                raise ValueError("archived plan mismatch")
            for name in ("agent.json", "replies.json"):
                shutil.copyfile(src / name, folder / version / name)
        report = verify(folder, plans)
        if fingerprint(report) != fingerprint(load(archive / "agent-report.json")):
            raise ValueError("report mismatch")
        return report


def execute(pack, training, out):
    out.mkdir(parents=True, exist_ok=False)
    plans = prepare(pack, training, out)
    for version, plan in plans.items():
        write(out / version / "plan.json", asdict(plan))
    for version in plans:
        launch(out / version)
    report = verify(out, plans)
    write(out / "agent-report.json", report)
    return replay(pack, training, out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("training", type=Path)
    parser.add_argument("--pack", type=Path, default=PACK)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--execute", type=Path, help="new output path, local sandbox only")
    actions.add_argument("--replay", type=Path, help="verify existing receipt directory")
    args = parser.parse_args()
    result = (
        execute(args.pack, args.training, args.execute)
        if args.execute
        else replay(args.pack, args.training, args.replay)
    )
    print(result["mode"], result["sandbox_attempts"], result["skill_final_vs_original"])
