"""Local scripted control-flow test. No credential lookup, provider, or skill training."""

import argparse
from functools import partial
from pathlib import Path

from packages.evaluation.agent_delivery import digest, inspect_actions
from packages.evaluation.reliability import MODES, instruction
from packages.evaluation.skill_bundle import Bundle, parse
from scripts.delivery_policy import MARKER, DeliveryPolicy, latest_read
from scripts.skill_eval import save
from scripts.skill_runtime import trial_id
from scripts.skill_sandbox import scripted_step, simulate_local


def probe(mode, payload, fixtures):
    """An intentionally bad first draft, followed by a fixture, never the answer key."""
    tools = {
        t["function"]["name"]: t["function"]["parameters"]["properties"] for t in payload["tools"]
    }
    path = tools["read"]["filePath"]["enum"][0]
    entry = fixtures[path.split("/")[1]]
    request = str([m["content"] for m in payload["messages"] if m["role"] == "user"])
    for m in ("readback", "checked"):
        part = instruction(m).splitlines()[-1]
        if (part in request) != (mode == m or (mode == "checked" and m == "readback")):
            return scripted_step(payload, [], "unexpected guidance")
    steps = [("read", {"filePath": path})]
    if entry.load_skill and "skill" in tools:
        steps.append(("skill", {"name": tools["skill"]["name"]["enum"][0]}))
    steps.append(("write", {"filePath": "result.json", "content": "{}"}))
    if mode == "baseline":
        return scripted_step(payload, steps, "{}")
    read = ("read", {"filePath": "result.json"})
    steps.extend([read, ("write", {"filePath": "result.json", "content": entry.answer}), read])
    messages = payload["messages"]
    n = sum(len(m.get("tool_calls") or []) for m in messages)
    if n in (len(steps) - 2, len(steps)):
        # Follow the feedback *as delivered to the agent*, not the gateway's private log.
        text, marker, feedback = messages[-1]["content"].rpartition(MARKER)
        clean = [*messages[:-1], {**messages[-1], "content": text if marker else feedback}]
        expected = entry.answer if n == len(steps) else "{}"
        ok = latest_read(clean) == (len(messages) - 1, expected)
        if mode == "checked":
            verdict = parse(feedback) if marker else {}
            ok = ok and verdict.get("file_sha256") == digest(expected)
            if expected == "{}":
                ok = ok and verdict.get("status") == "flagged"
        if not ok or bool(marker) != (mode == "checked"):
            return scripted_step(payload, [], "readback or feedback unavailable")
    return scripted_step(payload, steps, entry.answer)


def run(pack, out, mode):
    bundle = Bundle(pack)
    path = pack / "checks.yaml"
    if mode == "checked" and path.is_symlink():
        raise ValueError("checks.yaml must be local")
    policy = DeliveryPolicy.bind(
        mode, bundle.tasks, path.read_bytes().decode() if mode == "checked" else None
    )
    folder = out / mode
    folder.mkdir(parents=True)
    fixtures, data, replies = simulate_local(
        bundle, pack / "fixture.jsonl", folder, policy=policy, probe=partial(probe, mode)
    )
    report = verify(bundle, fixtures, data, replies, policy)
    save(folder / "probe.json", report)


def verify(bundle, fixtures, data, replies, policy):
    mode = policy.mode
    rows = []
    planned = {
        f"{bundle.config.business}/{arm}/{case}/{i}"
        for case in bundle.tasks
        for arm in "AB"
        for i in range(1, bundle.config.repeats + 1)
    }
    label = bundle.config.business + "-B"
    official = data["official"][label]
    if (
        set(replies) != planned
        or data["versions"][label] != digest(bundle.skill)
        or official["execution_status"] != "succeeded"
        or official["expected_attempts"] != len(planned)
        or official["scored_attempts"] != len(planned)
        or data["failures"]
        or data["mode"] != "simulated"
        or len(data["records"]) != len(planned)
    ):
        raise ValueError("unexpected trial plan")
    if any(
        c["label"] != label or c["n"] != i or c["cost"] or c["input"] or c["output"]
        for i, c in enumerate(data["usage"], 1)
    ):
        raise ValueError("expected scripted calls only")

    for r in data["records"]:
        key = trial_id(r)
        reply = replies[key]
        obs, raw = inspect_actions(
            r["events"],
            reply["actions"],
            r["case"],
            skill_available=r["arm"] == "B",
            observed_reads=reply["read_digests"],
        )
        expected = "{}" if mode == "baseline" else fixtures[r["case"]].answer
        job = f"{bundle.name}-opencode-{'with' if r['arm'] == 'B' else 'without'}-{r['case']}-attempt{r['repeat']:03}"
        results = sorted(
            [f for f in policy.feedback if f["job"] == job], key=lambda f: f["request"]
        )
        expected_feedback = (
            [policy.tools[r["case"]].inspect(x) for x in ("{}", expected)]
            if mode == "checked"
            else []
        )
        calls = [c["n"] for c in data["usage"] if c["job"] == job]
        if len(calls) != len(r["events"]) + 1 or len(calls) != r["calls"]:
            raise ValueError("missing or extra scripted calls")
        observed_reads = {
            str(i): digest(("{}" if i < len(r["events"]) - 1 else expected).removesuffix("\n"))
            for i, e in enumerate(r["events"])
            if e.get("file") == "result.json" and e["tool"] == "read"
        }
        # Each read is followed by exactly one simulated completion.
        feedback_calls = [
            calls[i + 1]
            for i, e in enumerate(r["events"])
            if mode == "checked" and e.get("file") == "result.json" and e["tool"] == "read"
        ]
        if (
            [f["request"] for f in results] != feedback_calls
            or reply["read_digests"] != observed_reads
            or r["positive"] is not bundle.items[r["case"]].should_trigger
            or r["events"][0].get("file") != f"input/{r['case']}/request.json"
            or r["events"][0]["tool"] != "read"
            or [e["content"] for e in r["events"] if e["tool"] == "write"]
            != (["{}"] if mode == "baseline" else ["{}", expected])
            or (obs["route"] and obs["route"]["loads"] != int(fixtures[r["case"]].load_skill))
            or r["blocked"]
            or r["error"]
            or r["reward"]["input_preserved"] != 1
            or any(not e["allowed"] or not e["success"] for e in r["events"])
            or reply["trace_sha"] != r["trace_sha"]
            or reply["file_sha256"] != digest(expected)
            or raw != expected
            or reply["final_text"] != expected.strip()
            or obs["readback"] != ("not_read" if mode == "baseline" else "verified")
            or obs["changed_after_read"] != (mode != "baseline")
            or obs["reads"] != (0 if mode == "baseline" else 2)
            or obs["writes"] != (1 if mode == "baseline" else 2)
            or [{k: v for k, v in f.items() if k not in ("job", "request")} for f in results]
            != expected_feedback
        ):
            raise ValueError(f"scripted trajectory mismatch: {key} {obs} {results}")
        planned.remove(key)
        rows.append(
            {
                "trial": key,
                "trace_sha": r["trace_sha"],
                "file_sha256": reply["file_sha256"],
                "calls": r["calls"],
                "actions": reply["actions"],
                "feedback": results,
                **obs,
            }
        )
    if (
        planned
        or sum(row["calls"] for row in rows) != len(data["usage"])
        or sum(len(row["feedback"]) for row in rows) != len(policy.feedback)
    ):
        raise ValueError("missing or duplicate probe")
    return {
        "mode": mode,
        "pack": bundle.manifest,
        "scripted": True,
        "model_requests": 0,
        "instruction_sha": digest(instruction(mode)),
        "checks_sha": policy.checks_sha,
        "trials": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--mode", choices=MODES, action="append")
    args = parser.parse_args()
    for mode in args.mode or MODES:
        run(args.pack, args.out, mode)
