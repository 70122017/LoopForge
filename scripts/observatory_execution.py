"""Run the website's OpenCode sandbox with a frozen Skill. Never train on its output."""

import argparse
import shutil
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.api.app import evaluation_online as online
from apps.api.app.iteration_acceptance import snapshots
from packages.evaluation.comparison import fingerprint, pair_metrics
from packages.evaluation.dimensions import agent_evidence, evaluate
from packages.evaluation.skill_bundle import Bundle, encode, lines
from packages.experiments.runner import Limits
from scripts import skill_gateway as gw
from scripts import skill_runtime as rt
from scripts.iteration_offline import write
from scripts.observatory_study import AGENT, PACK, ROOT, STUDY, Provider, credential, protocol, read
from scripts.skill_eval import agent_rows
from scripts.skill_sandbox import Fixture, scripted


class Ledger(gw.Ledger):
    """Same server, prompts, permissions and meter. Only the parent runs the chosen transport."""

    blocked = False

    def __init__(self, path, limits, transport):
        super().__init__(path, limits)
        self.transport = transport

    def invoke(self, answer, label, job, payload):
        return super().invoke(self.transport, label, job, payload)


def documents(folder):
    plan = read(folder / "plan.json")
    frozen = read(folder / "frozen.json")
    trained = read(folder / "training.json")
    if (
        fingerprint(plan) != fingerprint(protocol())
        or frozen["training_sha"] != fingerprint(trained)
        or read(folder / "text.json")["frozen_sha"] != fingerprint(frozen)
        or any(snapshots(group)[1] != frozen["snapshots"][t] for t, group in trained.items())
    ):
        raise ValueError("unconfirmed or incomplete study")
    bodies, aliases = snapshots(trained["skill"])
    header, original = Bundle(PACK).skill.split("\n---\n", 1)
    if any(bodies[v["original"]] != original.strip() for v in aliases.values()):
        raise ValueError("wrong seed")
    return {
        key: header + "\n---\n" + body + "\n"
        for key, body in {
            "original": original.strip(),
            **{k: bodies[v["final"]] for k, v in aliases.items()},
        }.items()
    }


def stage(folder, document, items, repeats):
    folder.mkdir()
    (folder / "config.yaml").write_text(
        encode(
            {
                "version": 1,
                "business": "observatory",
                "model": gw.MODEL,
                "repeats": repeats,
                "grader": "strict_json",
            }
        )
    )
    (folder / "SKILL.md").write_text(document)
    (folder / "dataset.jsonl").write_text("".join(encode(i) + "\n" for i in items))
    return Bundle(folder)


def score(bundle, baseline, data, replies):
    plan = bundle.plan("live")
    keep = "CD" if baseline else "D"
    plan = replace(
        plan,
        candidates=tuple(c for c in plan.candidates if c.id in keep),
        comparisons=(("C", "D"),) if baseline else (),
    )
    if (
        data["failures"]
        or len(data["usage"]) != sum(r["calls"] for r in data["records"])
        or any(c["cost"] != gw.PRICE.cost(c["input"], c["output"]) for c in data["usage"])
        or set(replies) != {rt.trial_id(r) for r in data["records"]}
    ):
        raise ValueError("incomplete agent evidence")
    grades = list(agent_rows(bundle, plan, data, replies, {}))
    sources = {}
    by_trace = {r["trace_sha"]: r for r in data["records"]}
    for grade in grades:
        r = by_trace[grade.trace]
        ev = agent_evidence(r, replies[rt.trial_id(r)], available=grade.key.candidate == "D")
        ev.usage = {k: r[k] for k in ("calls", "input", "output", "micro_cny", "seconds")}
        sources[grade.key] = ev
    result, trials = evaluate(plan, grades, sources)
    if not result["complete"]:
        raise ValueError("agent grading incomplete")
    for name, arm in result["arms"].items():
        arm["usage"] = {
            k: sum(s.usage[k] for key, s in sources.items() if key.candidate == name)
            for k in ("calls", "input", "output", "micro_cny", "seconds")
        }
    result.pop("offline")
    return result, trials, {(g.key.case, g.key.repeat): g for g in grades if g.key.candidate == "D"}


def execute(out, docs, items, transport, *, smoke=False):
    labels = {}
    remaining = AGENT
    arms, grades = {}, {}
    for label, doc in docs.items():
        owner = next(k for k, v in docs.items() if v == doc)
        labels[label] = owner
        if owner != label:
            continue
        active = out / label
        bundle = stage(active, doc, items, 1 if smoke else 2)
        baseline = label == "original"
        with TemporaryDirectory(dir="/private/tmp", prefix="lf-stars-agent-") as tmp:
            root = Path(tmp)
            ledger = Ledger(root / "ledger.jsonl", remaining, transport)
            try:
                data, replies = online.agent(bundle, root, baseline, ledger, "opencode")
            finally:
                shutil.copyfile(root / "ledger.jsonl", active / "ledger.jsonl")
        remaining = Limits(remaining.requests - ledger.count, remaining.micro_cny - ledger.used)
        if smoke:
            data["mode"] = "scripted_local"
        write(active / "agent.json", data)
        write(active / "replies.json", replies)
        result, trials, grades[label] = score(bundle, baseline, data, replies)
        result["mode"] = data["mode"]
        arms[label] = result
        write(active / "trials.json", trials)
        print(label, "sandbox", result["valid"], ledger.count, ledger.used, flush=True)
    reference = grades["original"]
    pairs = {
        label: pair_metrics([(g, grades[owner][k]) for k, g in reference.items()])
        for label, owner in labels.items()
    }
    report = {
        "mode": "scripted_local" if smoke else "deepseek",
        "aliases": labels,
        "vs_original": pairs,
        "versions": arms,
        "independent_cases": len(items),
        "external_requests": 0 if smoke else AGENT.requests - remaining.requests,
        "micro_cny": AGENT.micro_cny - remaining.micro_cny,
    }
    write(out / "agent-report.json", report)
    return report


def preflight(out):
    # Prior public regression fixtures only, no phase-four execution cases or credential.
    old = ROOT / "examples/iteration-observatory/agent"
    ids = {"s01", "s06"}
    tasks = [r for r in lines(old / "dataset.jsonl") if r["id"] in ids]
    fixtures = {
        r["case"]: Fixture.model_validate(r)
        for r in lines(old / "fixture.jsonl")
        if r["case"] in ids
    }
    seed = Bundle(PACK).skill
    return execute(
        out,
        {"original": seed, "direct": seed, "skillopt": seed + "\n离线回归。\n"},
        tasks,
        lambda p: scripted(p, fixtures),
        smoke=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preflight", type=Path)
    group.add_argument("--confirm")
    args = parser.parse_args()
    if args.preflight:
        args.preflight.mkdir(exist_ok=False)
        preflight(args.preflight)
    else:
        docs = documents(STUDY)
        if args.confirm != fingerprint(read(STUDY / "plan.json")):
            raise ValueError("confirmation mismatch")
        out = STUDY / "execution"
        out.mkdir(exist_ok=False)
        write(
            out / "manifest.json",
            {
                "frozen": fingerprint(read(STUDY / "frozen.json")),
                "documents": {k: fingerprint(v) for k, v in docs.items()},
                "limits": asdict(AGENT),
            },
        )
        client = Provider(out, credential())
        try:
            execute(out, docs, list(lines(PACK / "agent.jsonl")), client)
        finally:
            client.client.close()
