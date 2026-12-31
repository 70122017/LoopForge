"""Factorial text/file comparison, independent of the business, sandbox and model provider."""

from collections import Counter
from dataclasses import asdict, dataclass, replace

from .comparison import Candidate, Plan, Review, fingerprint, review, usage_totals

MODES = {
    "A": {"transport": "text", "skill": "absent", "tools": []},
    "B": {"transport": "text", "skill": "fixed", "tools": []},
    "C": {"transport": "agent", "skill": "absent", "tools": ["read", "write"]},
    "D": {"transport": "agent", "skill": "auto", "tools": ["read", "write", "skill"]},
}
EDGES = (("A", "B"), ("C", "D"), ("A", "C"), ("B", "D"))


@dataclass(frozen=True)
class Task:
    """No oracle, routing label, or local path may be passed to the text transport."""

    prompt: str
    input_json: str
    skill: str

    def payload(self, arm, model, max_tokens):
        if arm not in ("A", "B"):
            raise ValueError("not a direct response")
        messages = []
        if arm == "B":
            messages.append({"role": "system", "content": self.skill})
        messages.append(
            {
                "role": "user",
                "content": self.prompt
                + "\n以下是 request.json 的完整内容。直接回复一个 JSON 对象，不要写文件或解释。\n"
                + self.input_json,
            }
        )
        return {
            "model": model,
            "messages": messages,
            "temperature": 0,
            "thinking": {"type": "disabled"},
            "max_tokens": max_tokens,
            "stream": False,
        }


def matrix(source: Plan, tasks, *, mode, max_tokens, limits):
    """Bind both text payloads before dispatch and retain the original file-task contract."""
    if source.ids != ("A", "B") or mode not in ("archive", "simulation", "live"):
        raise ValueError("invalid task source")
    bare, skill = source.candidates
    if any(bare.bodies.values()) or not all(skill.bodies.values()):
        raise ValueError("need a baseline and one original Skill")
    inputs = {}
    for spec in source.cases:
        task = tasks[spec.business, spec.case]
        inputs.setdefault(spec.business, {})[spec.case] = {
            arm: fingerprint(task.payload(arm, source.context["model"], max_tokens))
            for arm in ("A", "B")
        }
    return replace(
        source,
        candidates=(bare, skill, Candidate("C", bare.bodies), Candidate("D", skill.bodies)),
        comparisons=EDGES,
        context={
            **source.context,
            **asdict(limits),
            "mode": mode,
            "execution_modes": MODES,
            "direct_payloads": inputs,
            "max_tokens": max_tokens,
            "file_plan_sha": fingerprint(asdict(source)),
        },
    )


def classify_tools(events, uid):
    """Count a recovery only for a later success on the same permitted operation."""
    pending = set()
    recovered = 0
    good = 0
    read = False
    order = True
    wrote = False
    for event in events:
        tool = event["tool"]
        path = event.get("file")
        target = tool, path
        if not event["allowed"]:
            continue
        if not event["success"]:
            pending.add(target)
            continue
        if target in pending:
            recovered += 1
            pending.remove(target)
        if tool == "read" and path == f"input/{uid}/request.json":
            read = True
        if tool == "write":
            wrote = True
            order &= read
        good += 1
    return {
        "actions": len(events),
        "allowed_successes": good,
        "read_before_write": read and wrote and order,
        "recovery_opportunities": recovered + len(pending),
        "recovered": recovered,
    }


def ratio(num, den):
    return num / den if den else None


def summarize(checked: Review, tools):
    result = checked.summary()
    result["mode"] = checked.plan.context["mode"]
    result["plan_sha"] = fingerprint(asdict(checked.plan))
    result["complete_live_comparison"] = result["complete"] and result["mode"] == "live"
    for arm, stats in result["candidates"].items():
        rows = [r for key, r in checked.valid.items() if key.candidate == arm]
        trials = [r for r in checked.observations if r.key.candidate == arm]
        costs = usage_totals(trials)
        stats.update(
            planned=len(checked.plan.cases) * checked.plan.repeats,
            success_rate=ratio(stats["passed"], stats["valid"]),
            usage=costs,
            mean_seconds=ratio(costs["seconds"], len(trials))
            if costs["seconds"] is not None
            else None,
            micro_cny_per_success=ratio(costs["micro_cny"], stats["passed"])
            if costs["micro_cny"] is not None
            and result["mode"] != "simulation"
            and len(rows) == len(trials) == len(checked.plan.cases) * checked.plan.repeats
            and not any(i["status"] == "budget_exceeded" for i in checked.issues)
            else None,
            both_or_all_correct=sum(
                s["passed_all_repeats"] for s in result["strata"] if s["candidate"] == arm
            )
            if rows
            else None,
        )
        if arm in ("C", "D") and trials:
            counts = Counter()
            for r in trials:
                counts.update(tools.get(r.key, {}))
            stats["tools"] = dict(
                counts,
                action_accuracy=ratio(counts["allowed_successes"], counts["actions"]),
                recovery_rate=ratio(counts["recovered"], counts["recovery_opportunities"]),
            )
            stats["file"] = dict(Counter(r.source for r in trials))
            stats["reply"] = dict(Counter(r.reply or "unavailable" for r in trials))
            if arm == "D":
                route = Counter((r.routing or {}).get("outcome", "missing_trace") for r in trials)
                observed = len(trials) - route["missing_trace"]
                stats["routing"] = dict(
                    route,
                    attempted=sum((r.routing or {}).get("attempted") is True for r in trials),
                    accuracy=ratio(route["loaded"] + route["not_triggered"], observed),
                )
    return result


def combine(plan, text, files, tools):
    """Never fill in missing text baselines with stored file answers."""
    text = list(text)
    if plan.context["mode"] == "archive" and text:
        raise ValueError("archive only contains Agent evidence")
    if plan.context["file_plan_sha"] != fingerprint(asdict(files.plan)):
        raise ValueError("file plan mismatch")
    if any(row.key.candidate not in ("A", "B") or row.source != "text" for row in text):
        raise ValueError("unexpected text evidence")
    contracts = dict(plan.expected())
    mapped = []
    diagnostics = {}
    for r in files.observations:
        arm = {"A": "C", "B": "D"}[r.key.candidate]
        k = replace(r.key, candidate=arm)
        if k not in contracts:
            raise ValueError("unexpected file trial")
        if r.key not in files.valid and r.status == "scored":
            r = replace(r, status="mismatch", reason="unaudited file result")
        mapped.append(replace(r, key=k, contract=contracts[k]))
        diagnostics[k] = tools.get(r.key, {})
    checked = review(plan, [*text, *mapped])
    checked.issues.extend(i for i in files.issues if "key" not in i)
    result = summarize(checked, diagnostics)
    result["tool_trials"] = [
        {"key": asdict(key), **values} for key, values in sorted(diagnostics.items())
    ]
    result["pairs"] = [
        {
            "key": asdict(a.key),
            "after": b.key.candidate,
            "before_pass": a.passed,
            "after_pass": b.passed,
            "fixed_fields": fixed,
            "harmed_fields": harmed,
        }
        for a, b in checked.pairs()
        for fixed, harmed in [a.changes_to(b)]
    ]
    return checked, result
