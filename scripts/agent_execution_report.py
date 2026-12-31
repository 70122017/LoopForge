"""Replay the local Agent receipts, keeping observed behavior separate from scoring."""

from dataclasses import asdict

from packages.evaluation import agent_outcomes as outcomes
from packages.evaluation import dimensions
from packages.evaluation.agent_delivery import digest
from packages.evaluation.comparison import fingerprint, score_file
from scripts.agent_execution import actions, prepare
from scripts.skill_dimensions import check, deliveries, hashed, load
from scripts.skill_eval import save
from scripts.skill_runtime import trial_id


def check_trace(record, info, steps, final, input_sha):
    """Confirm the injected scenario actually ran. No assumptions about the correct answer."""
    events = record["events"]
    check(
        not record["blocked"]
        and not record["error"]
        and len(steps) == len(events) == record["calls"] - 1
        and info["final_text"] == final.strip(),
        "incomplete scripted execution",
    )
    inputs, reads = {}, {}
    latest = None
    for index, ((tool, args), event, turn) in enumerate(
        zip(steps, events, info["actions"], strict=True)
    ):
        check(
            turn == [tool, index + 1] and event["tool"] == tool and event["allowed"] is True,
            "unexpected or simultaneous action",
        )
        path = args.get("filePath")
        if tool == "skill":
            check(
                event["target"] and event["body_verified"] and event["success"],
                "missing Skill body",
            )
            continue
        check(event["file"] == path, "different tool target")
        if tool == "write":
            check(event["success"] and event["content"] == args["content"], "write did not execute")
            latest = event["content"]
        elif path == "result.json":
            check(event["success"] is (latest is not None), "unexpected result read status")
            if latest is not None:
                reads[str(index)] = digest(latest.removesuffix("\n"))
        else:
            check(event["success"], "failed input read")
            inputs[str(index)] = input_sha
    check(
        info["input_digests"] == inputs and info["read_digests"] == reads, "read content mismatch"
    )


def trial(bundle, key, contract, record, info, ev, fixture, spec):
    uid = key.case
    available = key.candidate == "D"
    check(record["positive"] is bundle.items[uid].should_trigger, "routing label mismatch")
    source = digest(bundle.tasks[uid].input_json)
    changes = outcomes.workspace_diff(info, source, available)
    steps, final = actions(
        f"input/{uid}/request.json", bundle.name if available else None, fixture, spec
    )
    check_trace(record, info, steps, final, source)
    reward = record["reward"]
    check(
        all(type(v) in (float, int) and v in (0, 1) for v in reward.values())
        and reward["overall"] == reward["correct_file"] * reward["input_preserved"]
        and (reward["input_preserved"] or changes["input_changed"]),
        "invalid or conflicting verifier results",
    )

    # The ordinary file grade never absorbs tool failures or the verifier's input guard.
    if ev.answer is None:
        grade = score_file(
            key,
            contract,
            None,
            bundle.items[uid].expected,
            official=bool(reward["correct_file"]),
            trace=record["trace_sha"],
            source="verified_absence",
            grader_sha=bundle.grader_sha,
        )
    else:
        grade = bundle.score(
            key,
            contract,
            ev.answer,
            official=bool(reward["correct_file"]),
            trace=record["trace_sha"],
            source="verified_write",
        )
    writes = [e["content"] for e in record["events"] if e["tool"] == "write" and e["success"]]
    scores = [bundle.score(key, contract, text) for text in writes]
    check(
        grade.status == "scored" and (not scores or scores[-1].passed == grade.passed),
        "official file grade mismatch",
    )
    return grade, {
        "key": asdict(key),
        "positive": record["positive"],
        "trace_sha": record["trace_sha"],
        "calls": ev.call_numbers,
        "reward": reward,
        "input_verifier_disagreement": bool(reward["input_preserved"])
        != info["workspace"]["input_preserved"],
        "workspace": changes,
        "routing": ev.route,
        "execution": ev.execution,
        "delivery": ev.delivery,
        "file_correct": grade.passed,
        **outcomes.revisions(scores, spec.protected),
    }


def audit(bundle, plan, fixtures, scripts, data, replies):
    report, rows, _, _ = _evaluate(bundle, plan, fixtures, scripts, data, replies)
    return report, rows


def _evaluate(bundle, plan, fixtures, scripts, data, replies):
    name = bundle.config.business
    label = name + "-B"
    check(
        data["mode"] == "simulated"
        and not data["failures"]
        and data["versions"] == {label: digest(bundle.skill)}
        and set(data["official"]) == {label}
        and all(r["business"] == name for r in data["records"])
        and all(
            c["label"] == label and c["cost"] == c["input"] == c["output"] == 0
            for c in data["usage"]
        ),
        "unexpected source, Skill or usage",
    )
    evidence = deliveries(bundle, data, replies)
    expected = dict(plan.expected())
    check(expected.keys() == evidence.keys(), "coverage mismatch")
    records = {trial_id(r): r for r in data["records"]}
    grades, rows, traces = [], [], {}
    for key, contract in expected.items():
        arm = "B" if key.candidate == "D" else "A"
        uid = key.case
        token = f"{name}/{arm}/{uid}/{key.repeat}"
        traces[key] = records[token], replies[token]
        grade, row = trial(
            bundle,
            key,
            contract,
            records[token],
            replies[token],
            evidence[key],
            fixtures[uid],
            scripts[uid],
        )
        grades.append(grade)
        rows.append(row)
    report, items = dimensions.evaluate(plan, grades, evidence)
    check(report["complete"], "invalid or repeated evidence")
    for arm, summary in report["arms"].items():
        group = [r for r in rows if r["key"]["candidate"] == arm]
        summary["execution"]["workspace_diff"] = {
            "inspected": len(group),
            "unexpected_changes": sum(r["workspace"]["unexpected_change"] for r in group),
        }
        summary["by_trigger"] = {
            kind: outcomes.summarize([r for r in group if r["positive"] is positive])
            for kind, positive in (("should_load", True), ("should_not_load", False))
        }
    report.update(
        {
            "protocol": "agent-execution.v1",
            "framework": plan.context["framework"],
            "transport": "scripted_loopback",
            "official": data["official"][label],
            "local_gateway_calls": len(data["usage"]),
            "receipts_sha": fingerprint([data, replies]),
            "independent_tasks": len(bundle.items),
            "families": len({r.family for r in bundle.items.values()}),
            "outcomes": outcomes.summarize(rows),
            "trials_sha": fingerprint(rows),
        }
    )
    return report, rows, items, traces


def verified(prepared, source):
    """Use the very same verified observations for CLI replay and workbench details."""
    bundle, plan, fixtures, scripts = prepared
    check(
        load(source / "sha256.json")
        == {f: hashed(source / f) for f in ("plan.json", "agent.json", "replies.json")}
        and fingerprint(asdict(plan)) == fingerprint(load(source / "plan.json")),
        "source or plan changed",
    )
    return _evaluate(
        bundle, plan, fixtures, scripts, load(source / "agent.json"), load(source / "replies.json")
    )


def replay(pack, source, out):
    report, rows, _, _ = verified(prepare(pack), source)
    out.mkdir(parents=True, exist_ok=False)
    save(out / "trials.json", rows)
    save(out / "report.json", report)
    return report
