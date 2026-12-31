"""Offline multidimensional audit of a Skill pack. Never dispatch a model or sandbox."""

import argparse
import csv
import math
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from pathlib import Path

from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.dimensions import Evidence, agent_evidence, evaluate, json_claims
from packages.evaluation.skill_bundle import Bundle, encode, imported, lines
from scripts import skill_eval as cli
from scripts import skill_runtime as runtime

load = cli.load


def check(condition, message):
    if not condition:
        raise ValueError(message)


def hashed(path):
    return runtime.sha(path.read_bytes())


def history_cost(folder, old, answers, data):
    """Validate the entire shared ledger first. Attribute only this pack's jobs later."""
    check(
        hashed(folder / "direct.jsonl") == load(folder / "sha256.json")["direct.jsonl"],
        "direct ledger drift",
    )
    calls, errors = runtime.ledger(folder / "direct.jsonl")
    pending = {c["n"]: c for c in calls}
    check(not errors and len(pending) == len(answers), "direct ledger count")
    for row in answers:
        k = TrialKey(**row["key"])
        call = row["call"]
        event = pending.pop(call["n"], {})
        check(
            event.get("job") == f"{k.business}/{k.case}/{k.repeat}"
            and event.get("label") == k.candidate
            and all(event[i] == call[i] for i in ("cost", "elapsed_ms", "input", "output")),
            "direct ledger mismatch",
        )
    provider = list(lines(folder / "provider.jsonl"))
    check(
        len({p["id_sha"] for p in provider}) == len(provider)
        and all(
            p["model"] == old["model"]
            and p["id_sha"] not in ("", runtime.sha(b"null"), None)
            and p["channel"] in ("agent", "direct")
            and p["finish"] != "length"
            and 0 <= p["cached"] <= p["input"]
            for p in provider
        ),
        "provider identity or model",
    )
    check(
        Counter(p["payload_sha"] for p in provider if p["channel"] == "direct")
        == Counter(a["payload_sha"] for a in answers),
        "provider payloads",
    )
    price = old["price_micro"]
    total = 0
    for channel, entries in (("direct", calls), ("agent", data["usage"])):
        check(
            Counter((c["input"], c["output"]) for c in entries)
            == Counter((p["input"], p["output"]) for p in provider if p["channel"] == channel),
            "provider usage mismatch",
        )
        for c in entries:
            check(
                all(
                    type(c[k]) is int and c[k] >= 0
                    for k in ("input", "output", "elapsed_ms", "cost")
                )
                and c["cost"]
                == price["input_micro"] * c["input"] + price["output_micro"] * c["output"],
                "price mismatch",
            )
            total += c["cost"]
    check(len(provider) <= old["requests"] and total <= old["micro_cny"], "historical budget")
    return {
        "scope": "shared_archive_do_not_sum_across_packs",
        "requests": len(provider),
        "micro_cny": total,
        "request_limit": old["requests"],
        "micro_cny_limit": old["micro_cny"],
        "price_micro": price,
        "cached_input_tokens": sum(p["cached"] for p in provider),
        "cache_discount_applied": False,
    }


def deliveries(bundle, data, replies, *, history=False, turns=(), extract=json_claims):
    name = bundle.config.business
    by_trace = {t["trace_sha"]: t for t in turns}
    if history:
        check(len(by_trace) == len(turns) == len(data["records"]), "tool turn coverage")
    check(set(replies) == {runtime.trial_id(r) for r in data["records"]}, "reply coverage")
    calls = defaultdict(list)
    for i, c in enumerate(data["usage"], 1):
        check(c["n"] == i, "agent ledger order")
        calls[c["label"], c["job"]].append(c)
    evidence = {}
    for r in data["records"]:
        arm = {"A": "C", "B": "D"}[r["arm"]]
        info = replies[runtime.trial_id(r)]
        if history:
            t = by_trace.pop(r["trace_sha"], None)
            check(
                t
                and (t["case"], t["arm"], t["repeat"], t["positive"])
                == (r["case"], arm, r["repeat"], r["positive"]),
                "tool turn identity",
            )
            info = {**info, "actions": t["actions"]}
        if r["business"] != name:
            continue
        k = TrialKey(name, "execution", r["case"], r["repeat"], arm)
        check(k not in evidence and type(k.repeat) is int, "duplicate or invalid job")
        ev = agent_evidence(r, info, available=arm == "D", extract=extract)
        job = f"{bundle.name}-opencode-{'with' if arm == 'D' else 'without'}-{k.case}-attempt{k.repeat:03}"
        local = calls.pop((name + "-B", job), [])
        check(
            local
            and len(local) == r["calls"]
            and all(sum(c[field] for c in local) == r[field] for field in ("input", "output"))
            and sum(c["cost"] for c in local) == r["micro_cny"],
            "agent ledger mismatch",
        )
        ev.call_numbers = [c["n"] for c in local]
        if history:
            check(
                type(r["seconds"]) in (int, float)
                and math.isfinite(r["seconds"])
                and r["seconds"] >= 0,
                "agent latency",
            )
            ev.usage = {k: r[k] for k in ("calls", "input", "output", "seconds", "micro_cny")}
        evidence[k] = ev
    check(not any(label == name + "-B" for label, _ in calls), "unmatched agent usage")
    official = data["official"][name + "-B"]
    check(
        official["execution_status"] == "succeeded"
        and official["expected_attempts"]
        == official["scored_attempts"]
        == len(evidence)
        == 2 * len(bundle.items) * bundle.config.repeats,
        "official coverage",
    )
    return evidence


def archive(bundle, folder):
    plan = bundle.plan("replay")
    plan = replace(plan, context={**plan.context, "evidence_sha": hashed(folder / "sha256.json")})
    grades = list(cli.archived(bundle, plan, folder, {}))
    data = load(folder / "agent.json")
    old = load(folder / "plan.json")["context"]
    label = bundle.config.business + "-B"
    check(
        old["datasets"][label] == data["official"][label]["dataset_digest"]
        and old["framework"] == data["framework"],
        "framework or dataset mismatch",
    )
    answers = load(folder / "answers.json")
    budget = history_cost(folder, old, answers, data)
    extract = json_claims
    # Opt in to the archived Chinese prose parser only when the plan pins its exact bytes.
    key = "examples/benchmark/skill-execution/reply.py"
    if key in old["manifest"]:
        check(
            old["manifest"][key] == hashed(runtime.VERIFIER / "reply.py"), "reply adapter changed"
        )
        from scripts import skill_delivery

        def extract(text, keys):
            return skill_delivery.extract(text, keys, include_extra=True)

    evidence = deliveries(
        bundle,
        data,
        load(folder / "replies.json"),
        history=True,
        turns=load(folder / "tool_turns.json"),
        extract=extract,
    )
    for a in answers:
        k = TrialKey(**a["key"])
        if k.business != bundle.config.business:
            continue
        c = a["call"]
        evidence[k] = Evidence(
            a["answer"],
            usage={
                "calls": 1,
                "input": c["input"],
                "output": c["output"],
                "micro_cny": c["cost"],
                "seconds": c["elapsed_ms"] / 1000,
            },
            call_numbers=[c["n"]],
        )
    return plan, grades, evidence, budget


def simulation(bundle, folder, fixture):
    """Replay the saved sandbox. No subprocess, socket or mock answer generator."""
    from scripts.skill_sandbox import Fixture

    plan = bundle.plan("simulation")
    plan = replace(plan, context={**plan.context, "evidence_sha": hashed(fixture)})
    check(
        fingerprint(asdict(plan)) == fingerprint(load(folder / "plan.json")),
        "simulation plan mismatch",
    )
    entries = [Fixture.model_validate(row) for row in lines(fixture)]
    fixtures = {e.case: e for e in entries}
    check(len(entries) == len(fixtures) and fixtures.keys() == bundle.items.keys(), "fixture IDs")
    data = load(folder / "agent.json")
    replies = load(folder / "replies.json")
    check(data["mode"] == "simulated" and not data["failures"], "incomplete simulation")
    evidence = deliveries(bundle, data, replies)
    grades = list(cli.agent_rows(bundle, plan, data, replies, {}))
    for key, contract in plan.expected():
        f = fixtures[key.case]
        if key.candidate in ("C", "D"):
            ev = evidence[key]
            check(
                ev.answer == f.answer
                and (key.candidate == "C" or bool(ev.route["loads"]) == f.load_skill),
                "fixture action mismatch",
            )
        else:
            evidence[key] = Evidence(f.answer)
            grades.append(bundle.score(key, contract, f.answer, source="text"))
    check(
        sorted(map(fingerprint, map(asdict, grades)))
        == sorted(map(fingerprint, load(folder / "trials.json"))),
        "simulation trial drift",
    )
    return plan, grades, evidence, None


def submitted(bundle, path):
    plan = bundle.plan("imported")
    responses = list(lines(path))
    grades = list(imported(bundle, plan, responses))
    return (
        plan,
        grades,
        {g.key: Evidence(r["answer"]) for g, r in zip(grades, responses, strict=True)},
        None,
    )


def file_issues(bundle, folder):
    """Inventory all failed jobs before the strict P0 reader checks their receipts."""
    records = load(folder / "agent.json")["records"]
    expected = {
        (arm, uid, i)
        for arm in "AB"
        for uid in bundle.items
        for i in range(1, bundle.config.repeats + 1)
    }
    issues = []
    seen = set()
    for row in records:
        if row["business"] != bundle.config.business:
            continue
        key = (row["arm"], row["case"], row["repeat"])
        reasons = set()
        if key in seen:
            reasons.add("duplicate")
        if key not in expected:
            reasons.add("unexpected")
        seen.add(key)
        error = row.get("error")
        if error:
            label = str(error).lower()
            reasons.add(
                "timeout"
                if "timeout" in label
                else "grader_failure"
                if any(v in label for v in ("verif", "grad", "reward"))
                else "execution_error"
            )
        if not row.get("trace_sha") or not row.get("events"):
            reasons.add("missing_trace")
        if row.get("blocked"):
            reasons.add("gateway_block")
        if any(not e["allowed"] for e in row["events"]):
            reasons.add("out_of_scope")
        if any(not e["success"] for e in row["events"]):
            reasons.add("tool_failure")
        if row["reward"].get("input_preserved") == 0:
            reasons.add("input_changed")
        if row["reward"].get("overall") not in (0, 1):
            reasons.add("missing_reward")
        if reasons:
            issues.append(
                {
                    "candidate": {"A": "C", "B": "D"}.get(key[0]),
                    "case": key[1],
                    "repeat": key[2],
                    "reasons": sorted(reasons),
                }
            )
    for arm, uid, i in sorted(expected - seen):
        issues.append(
            {
                "candidate": {"A": "C", "B": "D"}[arm],
                "case": uid,
                "repeat": i,
                "reasons": ["missing"],
            }
        )
    return issues


def sources(history, simulated, responses, fixture):
    if responses:
        return {"responses": hashed(responses)}
    files = ["agent.json", "replies.json", "plan.json"]
    if history:
        files += [
            "sha256.json",
            "direct.jsonl",
            "answers.json",
            "provider.jsonl",
            "tool_turns.json",
        ]
    else:
        files += ["trials.json"]
    digests = {file: hashed((history or simulated) / file) for file in files}
    if simulated:
        digests["fixture.jsonl"] = hashed(fixture)
    return digests


def overview(summary, path):
    """Small side-by-side table. Empty cells are unavailable, never a zero reward."""
    with path.open("w", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow(
            [
                "来源",
                "组别",
                "正确题次",
                "有效题次",
                "正确字段",
                "总字段",
                "误加载",
                "漏加载",
                "工具成功数",
                "工具调用数",
                "回复冲突",
                "一致但错",
                "历史请求数",
                "历史估算人民币",
                "平均秒",
                "P95秒",
            ]
        )
        for arm, report in summary["arms"].items():
            b = report["business"]
            r = report["routing"] or {}
            e = report["execution"] or {}
            delivery = report["delivery"]
            cost = report["historical_cost"] or {}
            writer.writerow(
                [
                    summary["mode"],
                    arm,
                    b["passed"],
                    b["valid"],
                    b["correct_fields"] if b["fields"] else None,
                    b["fields"] or None,
                    r.get("false_trigger"),
                    r.get("missed"),
                    e.get("allowed_successes"),
                    e.get("actions"),
                    delivery["status"].get("conflict", 0) if delivery else None,
                    delivery["consistent_but_incorrect"] if delivery else None,
                    cost.get("calls"),
                    format(cost["micro_cny"] / 1_000_000, ".6f") if cost else None,
                    cost.get("mean_seconds"),
                    cost.get("p95_seconds"),
                ]
            )


def run(
    pack,
    out,
    *,
    history=None,
    simulated=None,
    responses=None,
    assessments=None,
    lock=None,
    trust_evaluator=False,
):
    check(sum(x is not None for x in (history, simulated, responses)) == 1, "one source required")
    bundle = Bundle(pack, trust_evaluator=trust_evaluator)
    if not responses:
        check(bundle.config.grader == "strict_json", "file receipts require strict_json")
    fixture = pack / "fixture.jsonl"
    out.mkdir(parents=True, exist_ok=False)
    try:
        digests = sources(history, simulated, responses, fixture)
        if lock:
            check(load(lock) == digests, "source fingerprint mismatch")
        if not responses:
            problems = file_issues(bundle, history or simulated)
            if problems:
                cli.save(out / "integrity.json", {"complete": False, "issues": problems})
                raise ValueError("incomplete agent receipts")
        if history:
            plan, grades, evidence, budget = archive(bundle, history)
        elif simulated:
            plan, grades, evidence, budget = simulation(bundle, simulated, fixture)
        else:
            plan, grades, evidence, budget = submitted(bundle, responses)
        submitted_marks = list(lines(assessments)) if assessments else []
        summary, items = evaluate(plan, grades, evidence, submitted_marks)
        summary["assessments_sha"] = fingerprint(submitted_marks) if submitted_marks else None
        check(
            digests == sources(history, simulated, responses, fixture),
            "receipts changed during review",
        )
    except (KeyError, TypeError, ValueError, OSError, IndexError) as exc:
        if not (out / "integrity.json").exists():
            cli.save(
                out / "integrity.json",
                {
                    "complete": False,
                    "issues": [{"status": "invalid_evidence", "error": type(exc).__name__}],
                },
            )
        raise
    summary["shared_historical_budget"] = budget
    summary["business"] = bundle.config.business
    summary["source_sha"] = fingerprint(digests)
    cli.save(out / "sources.json", digests)
    cli.save(
        out / "integrity.json",
        {k: summary[k] for k in ("complete", "issues", "valid", "planned", "received")},
    )
    cli.save(out / "dimensions.json", summary)
    (out / "evidence.jsonl").write_text("".join(encode(row) + "\n" for row in items))
    if summary["complete"]:
        overview(summary, out / "overview.tsv")
        # Leave out the arm, official grade and any previous opinions to avoid anchoring.
        with (out / "review_inputs.jsonl").open("w") as f:
            for item in sorted(items, key=lambda i: i["subject_sha"]):
                source = bundle.items[item["grade"]["key"]["case"]]
                f.write(
                    encode(
                        {
                            "subject_sha": item["subject_sha"],
                            "prompt": source.prompt,
                            "input": source.input,
                            "expected": source.expected,
                            "answer": item["answer"],
                            "reply": item["final_reply"],
                        }
                    )
                    + "\n"
                )
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("pack", type=Path)
    p.add_argument("out", type=Path)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--archive", dest="history", type=Path)
    group.add_argument("--simulation", dest="simulated", type=Path)
    group.add_argument("--responses", type=Path)
    p.add_argument("--assessments", type=Path)
    p.add_argument("--lock", type=Path, help="require these original sources.json fingerprints")
    p.add_argument(
        "--trust-evaluator", action="store_true", help="execute reviewed local evaluator.py"
    )
    summary = run(**vars(p.parse_args()))
    print(summary["business"], summary["mode"], summary["valid"], "/", summary["planned"])
    if not summary["complete"]:
        raise SystemExit(1)
