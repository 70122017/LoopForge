"""Compare single-response and Agent delivery. The CLI has no key lookup or paid mode."""

import argparse
import json
import runpy
import shutil
import subprocess
import tempfile
from dataclasses import asdict
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

from packages.evaluation.comparison import EvaluationResult, TrialKey, fingerprint, score_file
from packages.evaluation.harness import Task, classify_tools, combine, matrix
from packages.experiments.runner import Limits
from scripts import skill_delivery as delivery
from scripts import skill_execution as suite
from scripts import skill_gateway as gateway
from scripts import skill_report as report

VERIFY = runpy.run_path(suite.DATA / "grader.py")["verify"]
BASE = suite.RECHECK.parent
LIMITS = Limits(gateway.LIMIT, gateway.CAP)


def load(path):
    return json.loads(path.read_text())


def save(path, data):
    with path.open("x") as handle:
        json.dump(data, handle, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
        handle.write("\n")


def prepare(mode, *, cases=suite.CASES, source=None):
    if source is None:
        source = report.suite_plan(("A", "B"))
    if not suite.manifest().items() <= source.context["manifest"].items():
        raise ValueError("suite drift")
    tasks, gold = {}, {}
    for business, spec in cases.items():
        document = suite.skill_document(business, "B")
        if suite.sha(document.encode()) != source.candidates[1].bodies[business]:
            raise ValueError("Skill changed")
        for uid, positive, prompt, text, answer in spec["cases"]:
            raw = suite.input_bytes(spec, positive, text)
            tasks[business, uid] = Task(prompt, raw.decode(), document)
            gold[business, uid] = answer
    plan = matrix(source, tasks, mode=mode, max_tokens=gateway.MAX_OUT, limits=LIMITS)
    return source, plan, tasks, gold


def direct(plan, tasks, ledger, answer):
    """One call per planned text trial. No labels, tool schemas, retries or selection."""
    results = []
    for key, contract in plan.expected():
        arm = key.candidate
        if arm not in ("A", "B"):
            continue
        payload = tasks[key.business, key.case].payload(
            arm, plan.context["model"], plan.context["max_tokens"]
        )
        digest = fingerprint(payload)
        expected = plan.context["direct_payloads"][key.business][key.case][arm]
        if digest != expected or gateway.PATHS.search(json.dumps(payload, ensure_ascii=False)):
            raise ValueError("unexpected direct input")
        job = f"{key.business}/{key.case}/{key.repeat}"
        row = {
            "key": asdict(key),
            "contract": contract,
            "payload_sha": digest,
            "mode": plan.context["mode"],
        }
        previous = ledger.count
        try:
            response, usage = ledger.invoke(answer, arm, job, payload)
            row["call"] = usage
            message = response["choices"][0]["message"]
            if message.get("tool_calls") or not isinstance(message.get("content"), str):
                raise ValueError("not a direct answer")
            row["answer"] = message["content"]
        except (TimeoutError, ConnectionError, ValueError, TypeError, KeyError, IndexError) as exc:
            row["error"] = type(exc).__name__
            if ledger.count > previous and "call" not in row:
                row["unsettled"] = ledger.count
        results.append(row)
    return results


def score_direct(key, contract, task, raw, gold, **meta):
    """Materialize text locally, then run exactly the same verifier as Harbor."""
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        src = root / "input" / key.case / "request.json"
        src.parent.mkdir(parents=True)
        src.write_bytes(task.input_json.encode())
        (root / "result.json").write_bytes(raw.encode())
        verdict = VERIFY(root, {key.case: (suite.sha(task.input_json.encode()), gold)})
    try:
        obj = report.parse_object(raw)
    except (ValueError, TypeError, RecursionError):
        obj = None
    return score_file(
        key, contract, obj, gold, official=bool(verdict["overall"]), source="text", **meta
    )


def read_direct(plan, tasks, gold, rows, ledger):
    expected = dict(plan.expected())
    calls = {call["n"]: call for call in ledger}
    if len(calls) != len(ledger):
        raise ValueError("duplicate ledger")
    observations = []
    for row in rows:
        k = TrialKey(**row["key"])
        arm = k.candidate
        if k not in expected or arm not in ("A", "B") or row["mode"] != plan.context["mode"]:
            raise ValueError("unexpected text trial")
        if row["payload_sha"] != plan.context["direct_payloads"][k.business][k.case][arm]:
            raise ValueError("payload mismatch")
        item = row.get("call")
        usage = {}
        if row.get("unsettled"):
            reserved = calls.pop(row["unsettled"], None)
            if (
                not reserved
                or "cost" in reserved
                or item
                or not row.get("error")
                or reserved["label"] != arm
                or reserved["job"] != f"{k.business}/{k.case}/{k.repeat}"
            ):
                raise ValueError("unsettled call mismatch")
            usage = {"calls": 1, "reserved_micro_cny": reserved["reserved"]}
        if item:
            receipt = calls.pop(item["n"], None)
            if (
                not receipt
                or receipt["label"] != arm
                or receipt["job"] != f"{k.business}/{k.case}/{k.repeat}"
                or any(
                    receipt[name] != item.get(name)
                    for name in ("input", "output", "cost", "elapsed_ms")
                )
            ):
                raise ValueError("direct ledger mismatch")
            usage = {
                "calls": 1,
                "input": item["input"],
                "output": item["output"],
                "seconds": item["elapsed_ms"] / 1000,
                "micro_cny": item["cost"] if plan.context["mode"] == "live" else 0,
            }
        if not usage or "error" in row or not isinstance(row.get("answer"), str):
            observations.append(
                EvaluationResult(
                    k,
                    row["contract"],
                    None,
                    status="failed",
                    reason=row.get("error", "missing_response"),
                    usage=usage,
                )
            )
            continue
        observations.append(
            score_direct(
                k,
                row["contract"],
                tasks[k.business, k.case],
                row["answer"],
                gold[k.business, k.case],
                usage=usage,
                trace=fingerprint(["direct", item["n"], row]),
            )
        )
    if calls:
        raise ValueError("unattributed text usage")
    return observations


def file_results(source, plan, data, replies, *, cases=suite.CASES):
    archive = plan.context["mode"] == "archive"
    if data["mode"] != ("simulated" if plan.context["mode"] == "simulation" else "deepseek"):
        raise ValueError("incompatible evidence")
    if archive:
        # Validate the complete original archive before selecting the two predeclared arms.
        original, _ = report.audit(data, report.suite_plan(), replies)
        if original.issues:
            raise ValueError("historical integrity failure")
        records = [r for r in data["records"] if r["arm"] in source.ids]
        data = {
            **data,
            "records": records,
            "usage": [u for u in data["usage"] if u["label"].endswith("-B")],
        }
        replies = {report.trial_id(r): replies[report.trial_id(r)] for r in records}
    problems = []
    if data["failures"] or len(data["usage"]) != sum(r["calls"] for r in data["records"]):
        problems.append({"status": "incomplete_agent_ledger"})
    if len({call["n"] for call in data["usage"]}) != len(data["usage"]):
        raise ValueError("duplicate agent ledger entry")
    for call in data["usage"]:
        if "cost" in call and (
            call["cost"] != gateway.PRICE.cost(call["input"], call["output"])
            or call["cost"] > call["reserved"]
        ):
            raise ValueError("agent usage mismatch")
    for business in cases:
        status = data["official"][business + "-B"]
        planned = (
            sum(c.business == business for c in source.cases) * source.repeats * len(source.ids)
        )
        if (
            status["execution_status"] != "succeeded"
            or not status["scored_attempts"] == status["expected_attempts"] == planned
        ):
            problems.append({"status": "incomplete_harbor_task", "business": business})
    checked, details = report.audit(data, source, replies, cases=cases, reference=source)
    checked.issues.extend(problems)
    tools = {}
    for k, (record, result, obj, count, expected, info) in details.items():
        tools[k] = classify_tools(record["events"], k.case)
        delivery.delivery_detail(record, result, obj, count, expected, info)
        if info.get("actions") and result.status == "scored":
            delivery_check = delivery.check_delivery(
                record["events"],
                k.case,
                record["trace_sha"],
                info,
                skill_available=result.routing is not None,
            )
            tools[k]["final_read_verified"] = int(delivery_check["readback"] == "verified")
            route = delivery_check["route"]
            if route is not None:
                tools[k]["skill_with_input_read"] = int(route["timing"] == "same_message")
                tools[k]["skill_after_input_read"] = int(route["timing"] == "after_input")
            tools[k]["reply_conflict"] = int(delivery_check["delivery"]["status"] == "conflict")
        if not archive and result.source == "last_write":
            result.status, result.reason = "missing_evidence", "missing_file_digest"
    return checked, tools


def scripted(payload):
    """Oracle fixture only for plumbing tests. Its scores have no predictive meaning."""
    if "tools" in payload:
        return suite.mock_workspace(payload)
    prompt = payload["messages"][-1]["content"]
    answer = next(
        answer
        for spec in suite.CASES.values()
        for _, _, task, _, answer in spec["cases"]
        if prompt.startswith(task)
    )
    return {
        "choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 3},
    }


def run_matrix(folder, plan, tasks, answer, *, cases=suite.CASES, source=None, work=None):
    """The caller supplies the transport. No fallback to project keys."""
    simulated = plan.context["mode"] == "simulation"
    if (answer is scripted) != simulated or plan.context["mode"] not in ("simulation", "live"):
        raise ValueError("provider mode mismatch")
    if plan != prepare(plan.context["mode"], cases=cases, source=source)[1] or load(
        folder / "plan.json"
    ) != json.loads(json.dumps(asdict(plan))):
        raise ValueError("plan drift")
    for package in ("skillevaluator", "harbor"):
        if version(package) != plan.context["framework"][package]:
            raise ValueError("sandbox version mismatch")
    with tempfile.TemporaryDirectory() as version_home:
        binary = shutil.which("opencode")
        if (
            not binary
            or subprocess.check_output(
                [binary, "--version"],
                text=True,
                timeout=15,
                env={
                    "HOME": version_home,
                    "OPENCODE_DISABLE_AUTOUPDATE": "1",
                    "OPENCODE_DISABLE_MODELS_FETCH": "1",
                },
            ).strip()
            != plan.context["framework"]["opencode"]
        ):
            raise ValueError("OpenCode version mismatch")
    wrapper = find_spec("nvidia_local_gateway")
    if (
        wrapper is None
        or suite.sha(Path(wrapper.origin).read_bytes())
        != suite.manifest()["scripts/nvidia_local_gateway.py"]
    ):
        raise ValueError("local gateway mismatch")
    if work is not None and (
        work.parent != Path("/private/tmp")
        or not work.name.startswith("lf-skill-")
        or work.exists()
    ):
        raise ValueError("use a fresh isolated workspace")
    ledger = gateway.Ledger(folder / "direct.jsonl", LIMITS)
    save(folder / "answers.json", direct(plan, tasks, ledger, answer))
    remaining = Limits(LIMITS.requests - ledger.count, LIMITS.micro_cny - ledger.used)
    with tempfile.TemporaryDirectory(prefix="lf-skill-matrix-", dir="/private/tmp") as tmp:
        root = work or Path(tmp) / "run"
        suite.execute(
            root,
            answer,
            labels=[n + "-B" for n in cases],
            limits=remaining,
            cases=cases,
            guidance=plan.context.get("agent_guidance", ""),
        )
        data = report.collect(root, not simulated, arms="AB", cases=cases)
        data.update(manifest=plan.context["manifest"], framework=plan.context["framework"])
        replies = delivery.capture(root, data, include_actions=True)
    save(folder / "agent.json", data)
    save(folder / "replies.json", replies)
    save(folder / "sha256.json", evidence_hashes(folder))
    # An evidence-only handoff. Preserve the model reply and never copy its claims into the file.
    save(folder / "handoff.json", handoff(data["records"], replies))


def handoff(records, replies):
    output = {}
    for record in records:
        identity = report.trial_id(record)
        if identity in output:
            raise ValueError("duplicate delivery")
        info = replies.get(identity)
        if not info or not info.get("actions"):
            output[identity] = {"status": "missing_evidence"}
            continue
        output[identity] = delivery.check_delivery(
            record["events"],
            record["case"],
            record["trace_sha"],
            info,
            skill_available=record["arm"] != "A",
        )
    return output


def evidence_hashes(folder):
    return {
        name: suite.sha((folder / name).read_bytes())
        for name in ("plan.json", "direct.jsonl", "answers.json", "agent.json", "replies.json")
    }


def evaluate(folder=None, *, cases=suite.CASES, source=None):
    mode = "archive" if folder is None else load(folder / "plan.json")["context"]["mode"]
    if folder and mode not in ("simulation", "live"):
        raise ValueError("cannot supplement archive")
    source, plan, tasks, gold = prepare(mode, cases=cases, source=source)
    if folder is None:
        path = suite.RECHECK / "live/receipts.json"
        package = load(BASE / "skill-delivery-01/replies.json")
        if package["receipts_sha256"] != suite.sha(path.read_bytes()):
            raise ValueError("mismatched receipt archive")
        data = load(path)
        replies = package["replies"]
        text = []
    else:
        if load(folder / "sha256.json") != evidence_hashes(folder):
            raise ValueError("evidence drift")
        if load(folder / "plan.json") != json.loads(json.dumps(asdict(plan))):
            raise ValueError("plan drift")
        data = load(folder / "agent.json")
        replies = load(folder / "replies.json")
        if any("actions" in r for r in replies.values()) and handoff(
            data["records"], replies
        ) != load(folder / "handoff.json"):
            raise ValueError("delivery report drift")
        ledger, errors = report.ledger(folder / "direct.jsonl")
        if errors:
            raise ValueError("direct ledger error")
        text = read_direct(plan, tasks, gold, load(folder / "answers.json"), ledger)
        calls = ledger + data["usage"]
        LIMITS.check(len(calls), sum(c.get("cost", c["reserved"]) for c in calls))
    files, tools = file_results(source, plan, data, replies, cases=cases)
    return combine(plan, text, files, tools)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("archive", "simulate", "rescore", "plan"))
    parser.add_argument("out", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if (args.action == "rescore") != bool(args.source):
        parser.error("--source required only for rescore")
    mode = "archive" if args.action == "archive" else "simulation"
    if args.source:
        mode = load(args.source / "plan.json")["context"]["mode"]
    _, plan, tasks, _ = prepare(mode)
    out = args.out
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    save(out / "plan.json", asdict(plan))
    if args.action == "plan":
        return
    if args.action == "simulate":
        run_matrix(out, plan, tasks, scripted)
    checked, summary = evaluate(out if args.action == "simulate" else args.source)
    save(out / "summary.json", summary)
    save(out / "trials.json", [asdict(r) for r in checked.observations])
    print(mode, summary["valid"], "/", summary["planned"], "complete:", summary["complete"])
    if args.action == "archive":
        if (
            len(checked.valid) != 32
            or len(checked.issues) != 32
            or any(
                i["status"] != "missing" or i["key"]["candidate"] not in ("A", "B")
                for i in checked.issues
            )
        ):
            raise SystemExit("unexpected archive gap")
    elif checked.issues:
        raise SystemExit("incomplete evaluation")


if __name__ == "__main__":
    main()
