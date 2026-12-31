"""Read-only reports for audited checkpoints. Never start a runner or open a user path."""

import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import dimensions as dm
from .comparison import EvaluationResult, TrialKey, fingerprint, pair_metrics, usage_totals
from .reliability import MODES

ROOT = Path(__file__).resolve().parents[2]
BASE = Path("docs/checkpoints/2026-12-28")
P2 = BASE / "skill-reliability-02"
ARMS = {"A": "direct", "B": "fixed_skill", "C": "agent", "D": "agent_auto_skill"}


class Entry(BaseModel):
    run_id: str
    source: Literal["historical", "simulation", "imported", "deepseek"]
    stages: tuple[str, ...]
    businesses: tuple[str, ...]
    variants: tuple[str, ...]
    skill_arms: tuple[str, ...] = ()
    repeats: int
    planned: int
    # Pins the audited manifest, not just the copy of a digest next to each receipt.
    seal: str


CATALOG = {
    entry.run_id: entry
    for entry in (
        Entry(
            run_id="p2-reliability-02",
            source="historical",
            stages=("P2",),
            businesses=("rental", "airing", "fund-election"),
            variants=MODES,
            skill_arms=("C", "D"),
            repeats=2,
            planned=216,
            seal="9d4701bb4727ec946c3027162ddfd99658f2ace5016bac46f7938a88d16a9512",
        ),
        Entry(
            run_id="p1-matrix-02",
            source="historical",
            stages=("P0", "P1"),
            businesses=("rental", "airing"),
            variants=tuple(ARMS),
            repeats=2,
            planned=128,
            seal="abe373d61571ce52852a607abbd8b0a909f618e9e0b162061c2040c2e3ad99df",
        ),
        Entry(
            run_id="p1-fund-simulation",
            source="simulation",
            stages=("P0", "P1"),
            businesses=("fund-election",),
            variants=tuple(ARMS),
            repeats=1,
            planned=16,
            seal="224a84ad392f78e8d141b8f855baf266b674fe8bde127b8265e4624aa07bf09e",
        ),
        Entry(
            run_id="p3-agent-execution-01",
            source="simulation",
            stages=("P3",),
            businesses=("store-roster",),
            variants=("C", "D"),
            repeats=2,
            planned=44,
            seal="93f290a438aa84e57acc9f31db6eeb41f298e158bb7fcace669fc96eb4f3042c",
        ),
    )
}


class Dimensions(BaseModel):
    # Preserve the reliability study's additional readback and correction counters.
    model_config = ConfigDict(extra="allow")
    business: dict
    routing: dict | None
    execution: dict | None
    delivery: dict | None
    cost: dict | None


class Usage(BaseModel):
    calls: int
    input: int
    output: int
    micro_cny: int
    seconds: float


class Report(Entry):
    schema_version: Literal["evaluation.v1"] = "evaluation.v1"
    complete: bool
    valid: int
    cases: int
    model: str | None
    limits: dict | None
    plan_sha: dict[str, str]
    skill_sha: dict[str, str]
    framework: dict | None
    permissions: dict | str | None
    price_micro: dict | None
    totals: Usage | None
    offline: dict[str, int]
    overall: dict[str, Dimensions]
    by_business: dict[str, dict[str, Dimensions]]
    by_skill: dict[str, dict[str, Dimensions]]
    by_scope: dict[str, dict[str, Dimensions]]
    assessments: dict
    arm_labels: dict[str, str]
    offline_file_checks: dict[str, dict] = Field(default_factory=dict)


class Trial(BaseModel):
    trial_id: str
    variant: str
    key: TrialKey
    family: str
    positive: bool
    passed: bool
    fields: dict[str, str]
    extra: list[str]
    trace: str | None
    usage: dict | None
    route: dict | None
    delivery: dict | None
    execution: dict | None


class Detail(Trial):
    prompt: str
    input: dict
    answer: str
    final_reply: str | None
    events: list[dict]
    call_numbers: list[int]
    ledger: str
    correction: dict | None
    offline_file_check: dict | None = None
    file_sha256: str | None
    input_sha: str
    grader_sha: str
    assessments: list[dict]

    def grade(self):
        # Stability is per business and Skill condition, not per short case name.
        key = replace(
            self.key,
            case=fingerprint(
                [self.key.business, self.key.partition, self.key.case, self.key.candidate]
            ),
        )
        return EvaluationResult(
            key, self.trial_id, self.passed, self.fields, tuple(self.extra), usage=self.usage or {}
        )


class Comparison(BaseModel):
    before: str
    after: str
    business: str | None
    skill_arm: str | None
    policy: str | None
    metrics: dict[str, int | None]
    net_questions: dict[str, int]
    changes: list[dict]


class InvalidArchive(ValueError):
    """Only controlled diagnostics may be shown to API clients."""


def require(condition, issue):
    if not condition:
        raise InvalidArchive(issue)


def data(path):
    if path.is_absolute() or ".." in path.parts:
        raise InvalidArchive("unexpected_path")
    target = ROOT / path
    try:
        require(target.resolve() == target, "unexpected_link")
        return target.read_bytes()
    except OSError:
        raise InvalidArchive(f"missing_receipt:{path.name}") from None


def digest(raw):
    return sha256(raw).hexdigest()


def snapshot(entry):
    """Validate the bytes we actually parse, including the underlying billing ledgers."""
    if entry.stages == ("P3",):
        from .agent_archive import snapshot as agent_snapshot

        return agent_snapshot(entry)
    files = {}
    if entry.skill_arms:
        manifest = data(P2 / "sha256.txt")
        require(digest(manifest) == entry.seal, "manifest_mismatch")
        for line in manifest.decode().splitlines():
            expected, rel = line.split("  ", 1)
            path = Path(rel)
            # The server reads receipts only. Re-execution of frozen code is a test concern.
            if path.is_relative_to(P2):
                raw = data(path)
                require(digest(raw) == expected, f"receipt_mismatch:{path.name}")
                files[path] = raw
    else:
        for name in entry.businesses:
            for stage, names in (
                ("skill-reliability-01", ("integrity.json", "summary.json", "trials.jsonl")),
                ("skill-packs-01", ("plan.json", "summary.json", "trials.json")),
                (
                    "skill-dimensions-01",
                    ("sources.json", "integrity.json", "dimensions.json", "evidence.jsonl"),
                ),
            ):
                for filename in names:
                    path = BASE / stage / name / filename
                    files[path] = data(path)
        require(
            fingerprint({str(p.relative_to(BASE)): digest(v) for p, v in files.items()})
            == entry.seal,
            "report_mismatch",
        )
        for name in entry.businesses:
            sources = json.loads(files[BASE / "skill-dimensions-01" / name / "sources.json"])
            raw_dir = origin(entry, name)
            for filename, expected in sources.items():
                path = (
                    Path("examples/skill-packs") / name if filename == "fixture.jsonl" else raw_dir
                ) / filename
                if path not in files:
                    files[path] = data(path)
                require(digest(files[path]) == expected, f"receipt_mismatch:{filename}")
    return files


def origin(entry, name):
    return (
        BASE / "skill-packs-01" / name
        if entry.source == "simulation"
        else BASE / "harness-matrix-02"
    )


def records(files, folder):
    turns = {
        x["trace_sha"]: x["actions"]
        for x in json.loads(files.get(folder / "tool_turns.json", b"[]"))
    }
    replies = json.loads(files[folder / "replies.json"])
    result = {}
    for r in json.loads(files[folder / "agent.json"])["records"]:
        key = TrialKey(
            r["business"], "execution", r["case"], r["repeat"], {"A": "C", "B": "D"}[r["arm"]]
        )
        info = replies.pop("/".join(str(r[k]) for k in ("business", "arm", "case", "repeat")))
        if turns:
            info["actions"] = turns.pop(r["trace_sha"])
        require(key not in result, "duplicate_trace")
        result[key] = (r, info)
    require(not turns and not replies, "unmatched_reply")
    return result


def detail(entry, case, key, row, variant, traces):
    grade = row.get("grade", row)
    events = []
    if key.candidate in ("C", "D") and entry.source != "imported":
        record, info = traces.pop(key)
        require(
            record["trace_sha"] == grade["trace"] and record["positive"] == case["positive"],
            "trace_mismatch",
        )
        ev = dm.agent_evidence(record, info, available=key.candidate == "D")
        require(
            ev.route == row["route"]
            and ev.delivery.get("file_sha256") == row["delivery"].get("file_sha256"),
            "file_mismatch",
        )
        if row["usage"]:
            require(all(record[k] == v for k, v in row["usage"].items()), "agent_usage_mismatch")
        for event, (tool, turn) in zip(record["events"], info["actions"], strict=True):
            require(event["tool"] == tool, "tool_order_mismatch")
            if entry.stages == ("P3",):
                # Intermediate writes are represented by field changes, not raw tool payloads.
                public = ("tool", "file", "success", "allowed", "target", "body_verified")
                event = {k: event[k] for k in public if k in event}
            events.append({**event, "turn": turn})
        answer, reply, execution = ev.answer, ev.final_reply, ev.execution
        if "grade" in row:
            require(
                (answer, reply, execution) == (row["answer"], row["final_reply"], row["execution"]),
                "delivery_mismatch",
            )
        if answer is None and ev.delivery["status"] == "missing_file":
            # Detail.answer is a string in evaluation.v1. Never substitute the final reply.
            answer = ""
    else:
        answer, reply, execution = row["answer"], None, None
    correction = None
    if entry.skill_arms:
        correction = {
            k: row[k]
            for k in (
                "first_pass",
                "write_pass",
                "feedback",
                "feedback_requests",
                "read_scores",
                "initial_to_final",
                "changed",
                "reads",
                "errors",
            )
        }
    ledger = (
        f"{key.business}/{variant}"
        if entry.skill_arms
        else ("direct" if key.candidate in ("A", "B") else "agent")
    )
    return Detail(
        trial_id=fingerprint([entry.run_id, variant, asdict(key)]),
        key=key,
        file_sha256=info["file_sha256"] if events else None,
        input_sha=case["input_sha"],
        grader_sha=case["grader"],
        prompt=case["prompt"],
        input=case["input"],
        family=case["family"],
        positive=case["positive"],
        variant=variant,
        passed=grade["passed"],
        fields=grade["fields"],
        extra=grade["extra"],
        trace=grade["trace"],
        usage=row["usage"],
        call_numbers=row["call_numbers"],
        ledger=ledger,
        route=row["route"],
        delivery=row["delivery"],
        execution=execution,
        answer=answer,
        final_reply=reply,
        events=events,
        correction=correction,
        assessments=row.get("assessments", []),
    )


def dimensions(rows, repeats):
    grades = [r.grade() for r in rows]
    routing = [(r.route, r.passed) for r in rows if r.route is not None]
    return {
        "business": dm.quality(grades, repeats),
        "cost": dm.cost(grades, True, rows[0].key.candidate),
        "routing": dm.routing(routing) if routing else None,
        "execution": dm.execution([r.execution for r in rows]) if rows[0].execution else None,
        "delivery": dm.consistency([(r.delivery, r.passed) for r in rows])
        if rows[0].delivery
        else None,
    }


@dataclass
class Archive:
    report: Report
    trials: dict[str, Detail]

    def compare(self, before, after, business=None, skill_arm=None, policy=None):
        def by_variant(v):
            return {
                (
                    t.key.business,
                    t.key.partition,
                    t.key.case,
                    t.key.repeat,
                    t.key.candidate if self.report.skill_arms and not policy else None,
                ): t
                for t in self.trials.values()
                if (
                    t.variant == v if not policy else (t.variant == policy and t.key.candidate == v)
                )
                and (business is None or t.key.business == business)
                and (skill_arm is None or t.key.candidate == skill_arm)
            }

        left, right = by_variant(before), by_variant(after)
        require(left and left.keys() == right.keys(), "unpaired_trials")
        deltas = Counter()
        pairs = []
        changes = []
        for key, first in left.items():
            last = right[key]
            a, b = first.grade(), last.grade()
            pairs.append((a, b))
            deltas[key[:3]] += int(b.passed) - int(a.passed)
            gained, lost = a.changes_to(b)
            if first.passed != last.passed or gained or lost or first.extra != last.extra:
                changes.append(
                    {
                        "before_id": first.trial_id,
                        "after_id": last.trial_id,
                        "key": asdict(first.key),
                        "before": a.passed,
                        "after": b.passed,
                        "gained": gained,
                        "lost": lost,
                        "extra_before": first.extra,
                        "extra_after": last.extra,
                    }
                )
        return Comparison(
            before=before,
            after=after,
            business=business,
            skill_arm=skill_arm,
            policy=policy,
            metrics=pair_metrics(pairs),
            net_questions={
                "better": sum(v > 0 for v in deltas.values()),
                "same": sum(v == 0 for v in deltas.values()),
                "worse": sum(v < 0 for v in deltas.values()),
            },
            changes=changes,
        )


def planned(entry, plans):
    """Bind public task inputs to the frozen case contracts, never export answer keys."""
    bound = []
    for name, plan in plans.items():
        if entry.skill_arms:
            path = Path("examples/benchmark/reliability-02") / f"{name}.jsonl"
            manifest = plan["manifest"]
        else:
            path = Path("examples/skill-packs") / name / "dataset.jsonl"
            manifest = plan["context"]["manifest"]
        raw = data(path)
        require(digest(raw) == manifest["dataset.jsonl"], "dataset_mismatch")
        questions = {item["id"]: item for item in map(json.loads, raw.splitlines())}
        for case in plan["cases"]:
            item = questions.pop(case["case"])
            source = json.dumps(item["input"], ensure_ascii=False, indent=2)
            require(
                fingerprint([item["prompt"], source]) == case["input_sha"]
                and fingerprint(item["expected"]) == case["answer_sha"]
                and item["should_trigger"] == case["positive"],
                "case_mismatch",
            )
            bound.append((name, {**case, "prompt": item["prompt"], "input": item["input"]}))
        require(not questions, "unexpected_case")
    return {
        (variant, TrialKey(name, c["partition"], c["case"], i, arm)): c
        for name, c in bound
        for variant in entry.variants
        for arm in entry.skill_arms or (variant,)
        for i in range(1, entry.repeats + 1)
    }


def reliability(entry, files):
    plan = json.loads(files[P2 / "plan.json"])
    report = P2 / "report"
    integrity = json.loads(files[report / "integrity.json"])
    summary = json.loads(files[report / "summary.json"])
    require(
        integrity["complete"]
        and summary["complete"]
        and summary["live"]
        and plan["expected_trials"] == integrity["files"] == entry.planned
        and fingerprint(plan) == summary["plan_sha"] == integrity["plan_sha"],
        "invalid_plan",
    )
    expected = planned(entry, plan["tasks"])
    traces = {
        (name, v): records(files, P2 / name / v)
        for name in entry.businesses
        for v in entry.variants
    }
    rows = []
    for line in files[report / "trials.jsonl"].splitlines():
        row = json.loads(line)
        key, variant = TrialKey(**row["key"]), row["mode"]
        case = expected.pop((variant, key), None)
        require(case is not None, "duplicate_or_unknown_trial")
        rows.append(detail(entry, case, key, row, variant, traces[key.business, variant]))
    require(not expected and not any(traces.values()), "missing_trial")
    groups = {k: v["arms"] for k, v in summary["by_business"].items()}
    return rows, {
        "model": plan["model"],
        "framework": plan["framework"],
        "permissions": plan["permission"],
        "price_micro": plan["price"],
        "limits": plan["limits"],
        "plan_sha": {"shared": summary["plan_sha"]},
        "skill_sha": {n: t["manifest"]["SKILL.md"] for n, t in plan["tasks"].items()},
        "totals": summary["totals"],
        "overall": summary["overall"],
        "by_business": groups,
        "by_skill": {k: v["arms"] for k, v in summary["by_skill"].items()},
        "by_scope": {k: v["arms"] for k, v in summary["by_scope"].items()},
        "assessments": {k: {"status": "not_assessed"} for k in ("model", "human")},
    }


def matrix(entry, files):
    plans = {
        n: json.loads(files[BASE / "skill-packs-01" / n / "plan.json"]) for n in entry.businesses
    }
    plan_sha = {n: fingerprint(plan) for n, plan in plans.items()}
    expected = planned(entry, plans)
    traces = records(files, origin(entry, entry.businesses[0]))
    rows = []
    groups = {}
    checks = {}
    shared = None
    for name in plans:
        p0 = BASE / "skill-packs-01" / name
        p1 = BASE / "skill-dimensions-01" / name
        scores = json.loads(files[p0 / "trials.json"])
        prior = {g["contract"]: {k: v for k, v in g.items() if k != "usage"} for g in scores}
        old = json.loads(files[p0 / "summary.json"])
        summary = json.loads(files[p1 / "dimensions.json"])
        require(
            len(prior) == len(scores)
            and json.loads(files[p1 / "integrity.json"])["complete"]
            and summary["complete"]
            and old["complete"]
            and plan_sha[name] == old["plan_sha"] == summary["plan_sha"],
            "invalid_plan",
        )
        # Both businesses reference the same provider ledger and absent reviews.
        common = (summary["shared_historical_budget"], summary["model"], summary["assessments"])
        require(shared is None or shared == common, "inconsistent_shared_metadata")
        shared = common
        shadow = BASE / "skill-reliability-01" / name
        integrity = json.loads(files[shadow / "integrity.json"])
        checks[name] = json.loads(files[shadow / "summary.json"])
        hints = {
            r["subject_sha"]: r
            for r in map(json.loads, files[shadow / "trials.jsonl"].splitlines())
        }
        require(
            integrity["complete"]
            and len(hints) == integrity["files"]
            and integrity["plan"]["p1"]["evidence.jsonl"] == digest(files[p1 / "evidence.jsonl"])
            and checks[name]["observed_effect"] is None,
            "offline_check_mismatch",
        )
        for line in files[p1 / "evidence.jsonl"].splitlines():
            row = json.loads(line)
            grade = row["grade"]
            key = TrialKey(**grade["key"])
            case = expected.pop((key.candidate, key), None)
            require(
                case and key.business == name and grade == prior.pop(grade["contract"], None),
                "grade_mismatch",
            )
            trial = detail(entry, case, key, row, key.candidate, traces)
            if trial.execution:
                hint = hints.pop(row["subject_sha"])
                require(
                    all(hint[k] == grade[k] for k in ("key", "passed", "fields", "extra"))
                    and hint["check"]["file_sha256"] == trial.file_sha256,
                    "offline_check_mismatch",
                )
                trial.offline_file_check = {"check": hint["check"], "outcome": hint["outcome"]}
            rows.append(trial)
        require(not prior and not hints, "missing_grade")
        groups[name] = summary["arms"]
        for arm in groups[name].values():
            arm["cost"] = arm.pop("historical_cost")
    require(not traces and not expected, "missing_trial")
    budget, model, assessments = shared
    context = json.loads(files[BASE / "harness-matrix-02/plan.json"])["context"] if budget else {}
    totals = usage_totals([t.grade() for t in rows]) if budget else None
    if budget:
        require(
            totals["calls"] == budget["requests"] and totals["micro_cny"] == budget["micro_cny"],
            "shared_ledger_mismatch",
        )
    return rows, {
        "model": model if budget else None,
        "framework": context.get("framework"),
        "permissions": context.get("permissions"),
        "price_micro": context.get("price_micro"),
        "limits": {"requests": budget["request_limit"], "micro_cny": budget["micro_cny_limit"]}
        if budget
        else None,
        "plan_sha": plan_sha,
        "skill_sha": {n: p["context"]["manifest"]["SKILL.md"] for n, p in plans.items()},
        "totals": totals,
        "overall": {
            v: dimensions([t for t in rows if t.variant == v], entry.repeats)
            for v in entry.variants
        },
        "by_business": groups,
        "by_skill": {},
        "by_scope": {},
        "assessments": assessments,
        "offline_file_checks": checks,
    }


def build(entry, files):
    if entry.stages == ("P3",):
        from .agent_archive import historical

        return historical(entry, files)
    rows, metadata = (reliability if entry.skill_arms else matrix)(entry, files)
    trials = {r.trial_id: r for r in rows}
    require(len(trials) == len(rows) == entry.planned, "invalid_coverage")
    if entry.source == "historical":
        calls = [(t.ledger, n) for t in rows for n in t.call_numbers]
        require(
            len(set(calls)) == len(calls) == metadata["totals"]["calls"]
            and all(len(t.call_numbers) == t.usage["calls"] for t in rows)
            and usage_totals([r.grade() for r in rows]) == metadata["totals"],
            "usage_mismatch",
        )
    for variant, group in metadata["overall"].items():
        actual = dimensions([t for t in rows if t.variant == variant], entry.repeats)
        require(all(group[k] == v for k, v in actual.items()), "overall_mismatch")
    for business, groups in metadata["by_business"].items():
        for variant, group in groups.items():
            selected = [r for r in rows if r.key.business == business and r.variant == variant]
            actual = dimensions(selected, entry.repeats)
            require(all(group[k] == v for k, v in actual.items()), "dimension_mismatch")
    report = Report(
        **entry.model_dump(),
        **metadata,
        complete=True,
        valid=len(rows),
        cases=len({(r.key.business, r.key.partition, r.key.case) for r in rows}),
        arm_labels={k: ARMS[k] for k in entry.skill_arms or entry.variants},
        offline={"external_calls": 0, "micro_cny": 0},
    )
    return Archive(report, trials)


def load(entry):
    return build(entry, snapshot(entry))
