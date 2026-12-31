"""Evaluate one task pack offline. No provider lookup or network model transport."""

import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path

from packages.evaluation.agent_delivery import digest, inspect_actions, routing_label
from packages.evaluation.comparison import Plan, TrialKey, fingerprint
from packages.evaluation.harness import classify_tools
from packages.evaluation.skill_bundle import Bundle, encode, imported, lines, parse, report
from scripts import skill_runtime as runtime


def load(path):
    return parse(path.read_text())


def save(path, obj):
    path.write_text(
        json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"
    )


def agent_rows(bundle, plan, data, replies, tools):
    """Use only verified writes. Recheck official rewards against the pack's own labels."""
    contracts = dict(plan.expected())
    name = bundle.config.business
    if data["versions"][name + "-B"] != digest(bundle.skill):
        raise ValueError("Skill changed")
    for r in data["records"]:
        if r["business"] != name:
            continue
        arm = {"A": "C", "B": "D"}[r["arm"]]
        key = TrialKey(name, "execution", r["case"], r["repeat"], arm)
        info = replies[runtime.trial_id(r)]
        events = r["events"]
        reward = r["reward"]
        writes = [
            e["content"] for e in events if e["tool"] == "write" and e.get("file") == "result.json"
        ]
        tools[key] = classify_tools(events, key.case)
        if (
            r["error"]
            or r["blocked"]
            or not r["trace_sha"]
            or info["trace_sha"] != r["trace_sha"]
            or not writes
            or digest(writes[-1]) != info["file_sha256"]
            or not tools[key]["read_before_write"]
            or any(not e["allowed"] or not e["success"] for e in events)
            or reward["input_preserved"] != 1
            or reward["overall"] not in (0, 1)
            or reward["overall"] != reward["correct_file"]
            or r["positive"] is not bundle.items[key.case].should_trigger
        ):
            raise ValueError(f"invalid file evidence: {key}")
        if plan.context["mode"] == "simulation":
            observed, raw = inspect_actions(
                events,
                info.get("actions"),
                key.case,
                skill_available=arm == "D",
                observed_reads=info.get("read_digests"),
            )
            if (
                observed["readback"] != "verified"
                or raw != writes[-1]
                or info["final_text"] != raw.strip()
            ):
                raise ValueError("scripted file readback or final reply mismatch")
            tools[key]["verified_readback"] = 1
        calls = [e for e in events if e["tool"] == "skill"]
        if any(arm != "D" or not e["target"] or not e["body_verified"] for e in calls):
            raise ValueError("unverified Skill load")
        route = {"loads": len(calls)} if arm == "D" else None
        routing = (
            {
                "attempted": bool(calls),
                "loaded": bool(calls),
                "outcome": routing_label(route, r["positive"]),
            }
            if route is not None
            else None
        )
        yield bundle.score(
            key,
            contracts[key],
            writes[-1],
            official=bool(reward["overall"]),
            source="verified_write",
            trace=r["trace_sha"],
            routing=routing,
        )


def archived(bundle, plan, folder, tools):
    """Read the original payload receipts, never copy the previous score or candidate."""
    files = load(folder / "sha256.json")
    for name in ("plan.json", "answers.json", "agent.json", "replies.json"):
        if runtime.sha((folder / name).read_bytes()) != files[name]:
            raise ValueError(f"archive digest mismatch: {name}")
    old = Plan.from_dict(load(folder / "plan.json"))
    business = bundle.config.business
    prior = {c.case: c for c in old.cases if c.business == business}
    if (
        old.repeats != plan.repeats
        or old.ids != plan.ids
        or old.context["mode"] != "live"
        or old.context["model"] != bundle.config.model
        or prior.keys() != bundle.items.keys()
        or any(
            c.bodies[business] != n.bodies[business]
            for c, n in zip(old.candidates, plan.candidates, strict=True)
        )
    ):
        raise ValueError("archive plan differs from pack")
    for case in plan.cases:
        src = prior[case.case]
        payloads = {
            a: fingerprint(
                bundle.tasks[case.case].payload(a, bundle.config.model, old.context["max_tokens"])
            )
            for a in "AB"
        }
        if (
            payloads != old.context["direct_payloads"][business][case.case]
            or src.family != case.family
            or src.positive is not case.positive
            or src.answer_sha != case.answer_sha
            or src.grader != runtime.sha((runtime.VERIFIER / "grader.py").read_bytes())
        ):
            raise ValueError(f"archive task differs: {case.case}")
    original = dict(old.expected())
    contracts = dict(plan.expected())
    for r in load(folder / "answers.json"):
        key = TrialKey(**r["key"])
        if key.business != business:
            continue
        if (
            key.candidate not in ("A", "B")
            or r["contract"] != original[key]
            or r["payload_sha"] != old.context["direct_payloads"][business][key.case][key.candidate]
            or r["mode"] != "live"
        ):
            raise ValueError("archive response mismatch")
        yield bundle.score(
            key,
            contracts[key],
            r["answer"],
            source="text",
            trace=fingerprint(["direct", r["call"]["n"], r]),
        )
    data = load(folder / "agent.json")
    if data["mode"] != "deepseek" or data["failures"]:
        raise ValueError("invalid historical run")
    yield from agent_rows(bundle, plan, data, load(folder / "replies.json"), tools)


def template(plan):
    for key, contract in plan.expected():
        yield {
            "case": key.case,
            "repeat": key.repeat,
            "candidate": key.candidate,
            "contract": contract,
            "answer": None,
        }


def execute(bundle, out, *, archive=None, responses=None, simulate=None):
    if sum(x is not None for x in (archive, responses, simulate)) > 1:
        raise ValueError("select one evidence source")
    if (archive or simulate) and bundle.config.grader != "strict_json":
        raise ValueError("Harbor file evaluation requires strict_json")
    mode = "replay" if archive else "simulation" if simulate else "imported"
    plan = bundle.plan(mode)
    if archive or simulate:
        source = simulate or archive / "sha256.json"
        plan = replace(
            plan, context={**plan.context, "evidence_sha": runtime.sha(source.read_bytes())}
        )
    out.mkdir(parents=True, exist_ok=False)
    save(out / "plan.json", asdict(plan))
    tools = {}
    if archive:
        rows = list(archived(bundle, plan, archive, tools))
    elif simulate:
        from scripts.skill_sandbox import simulate_local

        fixtures, data, replies = simulate_local(bundle, simulate, out)
        rows = [
            bundle.score(k, c, fixtures[k.case].answer, source="text")
            for k, c in plan.expected()
            if k.candidate in ("A", "B")
        ]
        rows.extend(agent_rows(bundle, plan, data, replies, tools))
        for row in rows:
            fixture = fixtures[row.key.case]
            if row.key.candidate == "D" and row.routing["loaded"] != fixture.load_skill:
                raise ValueError("scripted Skill action differs from plan")
            if row.key.candidate in ("C", "D"):
                raw = replies[
                    "/".join(
                        (
                            row.key.business,
                            {"C": "A", "D": "B"}[row.key.candidate],
                            row.key.case,
                            str(row.key.repeat),
                        )
                    )
                ]
                if raw["file_sha256"] != digest(fixture.answer):
                    raise ValueError("scripted file differs from fixture")
    elif responses:
        rows = list(imported(bundle, plan, lines(responses)))
    else:
        # Separate public task inputs from the private references and routing labels.
        save(
            out / "tasks.json",
            [
                {"case": item.id, "prompt": item.prompt, "input": item.input}
                for item in bundle.items.values()
            ],
        )
        (out / "responses.jsonl").write_text("".join(encode(r) + "\n" for r in template(plan)))
        return None
    if (archive or simulate) and plan.context["evidence_sha"] != runtime.sha(source.read_bytes()):
        raise ValueError("evidence changed during execution")
    summary = report(plan, rows, tools)
    save(out / "trials.json", [asdict(r) for r in rows])
    save(out / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("out", type=Path, help="new output directory")
    parser.add_argument(
        "--trust-evaluator", action="store_true", help="execute reviewed evaluator.py locally"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--prepare", action="store_true", help="freeze plan and create a blank response template"
    )
    mode.add_argument("--responses", type=Path, help="score a completed JSONL template offline")
    mode.add_argument("--archive", type=Path, help="replay a frozen four-arm archive")
    mode.add_argument(
        "--simulate",
        type=Path,
        help="scripted JSONL replies with local OpenCode/Harbor, no external calls",
    )
    args = parser.parse_args()
    summary = execute(
        Bundle(args.pack, trust_evaluator=args.trust_evaluator),
        args.out,
        archive=args.archive,
        responses=args.responses,
        simulate=args.simulate,
    )
    if summary is None:
        print(args.out / "responses.jsonl")
    else:
        print(summary["mode"], summary["valid"], "/", summary["planned"], args.out / "summary.json")
        if not summary["complete"]:
            raise SystemExit(1)
        print({arm: s["passed"] for arm, s in summary["candidates"].items()})


if __name__ == "__main__":
    main()
