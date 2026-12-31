"""Read-only, independent evaluation dimensions for one four-arm plan.

A grade belongs to an artifact. A statement about the artifact, its cost and
a second opinion are different observations. None may replace that grade.
"""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from math import ceil
from typing import Literal

from pydantic import Field, StrictBool

from .agent_delivery import inspect_actions, inspect_file, routing_label
from .comparison import fingerprint, metrics, review, usage_totals
from .harness import classify_tools, ratio
from .skill_bundle import Strict, parse


class Assessment(Strict):
    """An independently supplied assessment; keep judge verdict fields intact."""

    subject_sha: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["model", "human"]
    reviewer: str = Field(pattern=r"\S")
    rubric: str = Field(pattern=r"\S")
    score: float = Field(ge=0, le=1)
    is_correct: StrictBool
    reasoning: str = Field(pattern=r"\S")
    errors: list[str] = Field(default_factory=list)


@dataclass
class Evidence:
    answer: str | None
    usage: dict = field(default_factory=dict)
    execution: dict | None = None
    route: dict | None = None
    delivery: dict | None = None
    final_reply: str | None = None
    call_numbers: list[int] = field(default_factory=list)


def json_claims(text, keys):
    """Only whole JSON objects are unambiguous without a prose adapter."""
    try:
        obj = parse(text)
    except (ValueError, RecursionError):
        obj = None
    return (obj if isinstance(obj, dict) else {}), set()


def agent_evidence(record, info, *, available, extract=json_claims):
    if not record["trace_sha"] or record["trace_sha"] != info["trace_sha"]:
        raise ValueError("unmatched trace")
    events = record["events"]
    uid = record["case"]
    actions, raw = inspect_actions(
        events,
        info.get("actions"),
        uid,
        skill_available=available,
        observed_reads=info.get("read_digests"),
    )
    delivery = inspect_file(raw, info.get("file_sha256"), info.get("final_text"), extract)
    workspace = info.get("workspace") or {}
    if (
        not actions["writes"]
        and workspace.get("complete") is True
        and workspace.get("result_present") is False
        and workspace.get("result_sha256") is None
        and info.get("file_sha256") is None
        and record["reward"]["correct_file"] == 0
    ):
        delivery = {"status": "missing_file"}
    if delivery["status"] in ("unverified", "digest_mismatch"):
        raise ValueError("unverified delivery")
    delivery.pop("file", None)
    route = actions.pop("route")
    if route is not None:
        route["outcome"] = routing_label(route, record["positive"])
    execution = {
        **classify_tools(events, uid),
        **actions,
        "input_preserved": record["reward"]["input_preserved"] == 1,
        "failed_actions": sum(not e["success"] for e in events),
        "out_of_scope": sum(not e["allowed"] for e in events),
        "blocked": len(record["blocked"]),
        "error": record["error"],
    }
    return Evidence(
        raw, execution=execution, route=route, delivery=delivery, final_reply=info.get("final_text")
    )


def routing(rows):
    counts = Counter(r["outcome"] for r, _ in rows)
    hit, miss = counts["loaded"], counts["missed"]
    fp, tn = counts["false_trigger"], counts["not_triggered"]
    return {
        "observed": len(rows),
        "loaded": hit,
        "missed": miss,
        "false_trigger": fp,
        "not_triggered": tn,
        "attempted_trials": sum(r["attempts"] > 0 for r, _ in rows),
        "attempts": sum(r["attempts"] for r, _ in rows),
        "verified_loads": sum(r["loads"] for r, _ in rows),
        "precision": ratio(hit, hit + fp),
        "recall": ratio(hit, hit + miss),
        "miss_rate": ratio(miss, hit + miss),
        "false_trigger_rate": ratio(fp, fp + tn),
        "first_attempt": dict(Counter(r["timing"] for r, _ in rows)),
        "false_trigger_timing": dict(
            Counter(r["timing"] for r, _ in rows if r["outcome"] == "false_trigger")
        ),
        "positive_loaded_before_write": sum(
            r["outcome"] == "loaded" and r["loaded_before_write"] for r, _ in rows
        ),
        "positive_pass_after_load": sum(
            r["outcome"] == "loaded" and r["loaded_before_write"] and passed for r, passed in rows
        ),
        "passed_despite_false_trigger": sum(
            r["outcome"] == "false_trigger" and passed for r, passed in rows
        ),
    }


def execution(rows):
    total = Counter()
    for row in rows:
        total.update({k: v for k, v in row.items() if type(v) in (int, bool)})
    return {
        "observed": len(rows),
        **total,
        "action_accuracy": ratio(total["allowed_successes"], total["actions"]),
        "recovery_rate": ratio(total["recovered"], total["recovery_opportunities"]),
        "readback": dict(Counter(r["readback"] for r in rows)),
        "errors": dict(Counter(r["error"] for r in rows if r["error"])),
        # Traces cannot prove absence of out-of-band filesystem mutations.
        "workspace_diff": None,
    }


def consistency(rows):
    counts = Counter(d["status"] for d, _ in rows)
    return {
        "observed": len(rows),
        "status": dict(counts),
        "conflict_rate": ratio(counts["conflict"], len(rows)),
        "conflicting_fields": sum(len(d.get("conflicts", {})) for d, _ in rows),
        "consistent_but_incorrect": sum(
            d["status"] == "full_match" and not passed for d, passed in rows
        ),
        "conflict_but_correct": sum(d["status"] == "conflict" and passed for d, passed in rows),
    }


def quality(rows, repeats):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.key.case].append(row.passed)
    complete = [wins for wins in grouped.values() if len(wins) == repeats]
    fields = Counter(outcome for row in rows for outcome in row.fields.values())
    return {
        **metrics(rows),
        "accuracy": ratio(sum(r.passed for r in rows), len(rows)),
        "field_outcomes": dict(fields),
        "missing_rate": ratio(fields["missing"], fields.total()),
        "extra_fields": sum(len(row.extra) for row in rows),
        "all_repeats_correct": sum(all(w) for w in complete),
        "all_repeats_wrong": sum(not any(w) for w in complete),
        "mixed": sum(any(w) and not all(w) for w in complete) if repeats > 1 else None,
        "complete_cases": len(complete),
    }


def cost(rows, complete, arm):
    if not rows or not complete:
        return None
    totals = usage_totals(rows)
    if None in totals.values():
        return None
    times = sorted(r.usage["seconds"] for r in rows)
    return {
        **totals,
        "latency_scope": "model_request" if arm in ("A", "B") else "sandbox_task",
        "mean_seconds": totals["seconds"] / len(rows),
        "p95_seconds": times[ceil(0.95 * len(rows)) - 1],
        "micro_cny_per_success": ratio(totals["micro_cny"], sum(r.passed for r in rows)),
    }


def subject_id(contract, trace, answer, final_reply):
    return fingerprint([contract, trace, answer, final_reply])


def assess(subjects, submissions, *, separate_rules=False):
    seen = set()
    for item in submissions:
        rating = Assessment.model_validate(item)
        key = (rating.subject_sha, rating.kind, rating.reviewer, rating.rubric)
        if key in seen or rating.subject_sha not in subjects:
            raise ValueError("duplicate or unmatched assessment")
        seen.add(key)
        subjects[rating.subject_sha]["assessments"].append(rating.model_dump())
    summary = {}
    for kind in ("human", "model"):
        votes = [(s, v) for s in subjects.values() for v in s["assessments"] if v["kind"] == kind]
        covered = len({v["subject_sha"] for _, v in votes})
        comparable = [(s, v) for s, v in votes if s["grade"]["passed"] is not None]
        groups = defaultdict(list)
        for subject, vote in votes:
            groups[vote["reviewer"], vote["rubric"], subject["grade"]["key"]["candidate"]].append(
                vote
            )
        summary[kind] = {
            "by_reviewer": [
                {
                    "reviewer": person,
                    "rubric": rubric,
                    "candidate": arm,
                    "count": len(group),
                    "mean_score": sum(v["score"] for v in group) / len(group),
                    "passed": sum(v["is_correct"] for v in group),
                }
                for (person, rubric, arm), group in sorted(groups.items())
            ],
            "status": "submitted" if votes else "not_assessed",
            "covered": covered,
            "reviews": len(votes),
            "coverage": ratio(covered, len(subjects)),
            "disagreements": sum(s["grade"]["passed"] != v["is_correct"] for s, v in comparable)
            if comparable
            else None,
        }
        if separate_rules:
            summary[kind]["versus_rules"] = {
                "compared": len(comparable),
                "disagreements": summary[kind].pop("disagreements"),
            }
    overlaps = 0
    disputed = 0
    for subject in subjects.values():
        rubrics = defaultdict(lambda: defaultdict(set))
        for v in subject["assessments"]:
            rubrics[v["rubric"]][v["kind"]].add(v["is_correct"])
        for kinds in rubrics.values():
            if "model" in kinds and "human" in kinds:
                overlaps += 1
                disputed += len(kinds["model"] | kinds["human"]) > 1
    summary["matched_rubrics"] = {
        "subjects_and_rubrics": overlaps,
        "disputed": disputed if overlaps else None,
    }
    return summary


def evaluate(plan, grades, evidence, submissions=()):
    """Keep historical usage separate from the zero budget for local replay."""
    checked = review(plan, grades)
    base = checked.summary()
    mode = plan.context["mode"]
    subjects = {}
    arms = {}
    for key, grade in sorted(checked.valid.items()):
        source = evidence[key]
        record = {"grade": asdict(grade), **asdict(source)}
        if not record["grade"]["usage"]:
            record["grade"].pop("usage")
        if not record["usage"]:
            record["usage"] = None
        subject = subject_id(grade.contract, grade.trace, source.answer, source.final_reply)
        subjects[subject] = {"subject_sha": subject, **record, "assessments": []}
    ratings = assess(subjects, submissions)
    for arm in plan.ids:
        rows = [r for k, r in checked.valid.items() if k.candidate == arm]
        quality_rows = quality(rows, plan.repeats)
        items = [(evidence[r.key], r.passed) for r in rows]
        observed = [(e, p) for e, p in items if e.execution is not None]
        agents = arm in ("C", "D") and mode != "imported"
        if agents and len(observed) != len(items):
            raise ValueError("missing agent evidence")
        if mode == "replay":
            # Preserve the original observations so that no costs enter review(plan).
            billed = [replace(r, usage=evidence[r.key].usage) for r in rows]
        else:
            billed = []
        arms[arm] = {
            "business": quality_rows,
            "routing": routing([(e.route, p) for e, p in observed])
            if agents and arm == "D"
            else None,
            "execution": execution([e.execution for e, _ in observed]) if agents else None,
            "delivery": consistency([(e.delivery, p) for e, p in observed]) if agents else None,
            "historical_cost": cost(billed, base["complete"], arm),
        }
    changes = []
    for a, b in checked.pairs():
        fixed, harmed = a.changes_to(b)
        if a.passed != b.passed or fixed or harmed:
            changes.append(
                {
                    "key": asdict(a.key),
                    "after": b.key.candidate,
                    "before_pass": a.passed,
                    "after_pass": b.passed,
                    "fixed_fields": fixed,
                    "harmed_fields": harmed,
                }
            )
    report = {
        "version": 1,
        "mode": mode,
        "model": plan.context["model"],
        "plan_sha": fingerprint(asdict(plan)),
        "repeats": plan.repeats,
        "offline": {"external_calls": 0, "micro_cny": 0},
        **{
            k: base[k]
            for k in ("complete", "issues", "planned", "received", "valid", "strata", "comparisons")
        },
        "arms": arms,
        "assessments": ratings,
        "changes": changes,
    }
    report["business_failures"] = sum(not r.passed for r in checked.valid.values())
    return report, list(subjects.values())
