"""Read retained Harbor trial records and report paired changes, never select a draft."""

import csv
import json
import math
import runpy
import sys
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.evaluation.comparison import (
    Candidate,
    Case,
    EvaluationResult,
    Plan,
    TrialKey,
    field_grades,
    fingerprint,
    review,
    score_file,
)

BASE = Path(__file__).resolve().parents[1]
DATA = BASE / "examples/benchmark/skill-execution"
CASES = json.loads((DATA / "cases.json").read_text())


if __package__:
    from . import skill_runtime as runtime
else:
    import skill_runtime as runtime

sha = runtime.sha
ledger = runtime.ledger
evidence = runtime.evidence


def collect(root, live, *, arms="ABC", cases=CASES):
    return runtime.collect(root, live, arms=arms, cases=cases)


unique = runpy.run_path(DATA / "grader.py")["unique"]


def suite_plan(arms=("A", "B", "C"), comparisons=None):
    """Original suite only. The plan comes from frozen inputs, never the observed rows."""
    frozen = json.loads(
        (BASE / "docs/checkpoints/2026-12-28/skill-execution-02/started.json").read_text()
    )
    cases = []
    for business, spec in CASES.items():
        for uid, positive, prompt, text, answer in spec["cases"]:
            cases.append(
                Case(
                    business,
                    "execution",
                    uid,
                    uid,
                    fingerprint([prompt, text, spec["policy"] if positive else None]),
                    fingerprint(answer),
                    frozen["manifest"]["examples/benchmark/skill-execution/grader.py"],
                    positive,
                )
            )
    candidates = tuple(
        Candidate(
            arm, {n: None if arm == "A" else frozen["versions"][n + "-" + arm] for n in CASES}
        )
        for arm in arms
    )
    if comparisons is None and tuple(arms) == ("A", "B", "C"):
        comparisons = (("A", "B"), ("B", "C"), ("A", "C"))
    return Plan(
        tuple(cases),
        candidates,
        2,
        {
            k: frozen[k]
            for k in ("model", "framework", "manifest", "datasets", "requests", "micro_cny")
        }
        | {
            "tools": ["read", "write", "skill"],
            "permissions": {
                "read": ["input/{case}/request.json", "result.json"],
                "write": ["result.json"],
                "skill": "assigned_only",
            },
        },
        comparisons,
    )


def key_of(r):
    return TrialKey(
        r.get("business", ""),
        r.get("partition", "execution"),
        r.get("case", ""),
        r.get("repeat", 0),
        r.get("arm", ""),
    )


def trial_id(r):
    return "/".join(str(r.get(k, "")) for k in ("business", "arm", "case", "repeat"))


def parse_object(raw):
    if len(raw.encode()) > 4096:
        raise ValueError("too large")
    obj = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise TypeError("expected object")
    return obj


def artifact(r, expected, contract, info):
    """Map a retained Harbor trial to shared grading without changing the original reward."""
    writes = [
        e["content"]
        for e in r["events"]
        if e["tool"] == "write" and e["success"] and e["allowed"] and e.get("file") == "result.json"
    ]
    raw = writes[-1] if writes else None
    digest = info.get("file_sha256")
    legacy = classify(r, expected)
    result = EvaluationResult(
        key_of(r),
        contract,
        legacy["passed"],
        source="last_write",
        trace=r["trace_sha"],
        routing={k: legacy[k] for k in ("positive", "attempted", "loaded")},
        usage={k: r[k] for k in ("calls", "input", "output", "micro_cny", "seconds") if k in r},
    )

    def unavailable(status, reason):
        result.status = status
        result.reason = reason
        result.source = (
            reason if reason in ("digest_mismatch", "verifier_mismatch") else "unavailable"
        )
        return result, None, len(writes)

    if r["error"] or r["blocked"]:
        return unavailable("failed", r["error"] or "GatewayError")
    if not r["trace_sha"] or raw is None:
        return unavailable("missing_evidence", "missing_trace_or_write")
    if r["reward"]["input_preserved"] != 1:
        return unavailable("mismatch", "input_changed")
    if digest is not None:
        if sha(raw.encode()) != digest:
            return unavailable("mismatch", "digest_mismatch")
        result.source = "verified_write"
    try:
        obj = parse_object(raw)
    except (ValueError, TypeError, RecursionError):
        obj = None
    reward = r["reward"]
    if reward["correct_file"] != reward["overall"] or reward["overall"] not in (0, 1):
        return unavailable("mismatch", "verifier_mismatch")
    graded = score_file(
        result.key,
        contract,
        obj,
        expected,
        official=bool(reward["correct_file"]),
        source=result.source,
        trace=result.trace,
        routing=result.routing,
        usage=result.usage,
    )
    if graded.status != "scored":
        return unavailable("mismatch", "verifier_mismatch")
    if legacy["unexpected"] or legacy["tool_failures"] or not legacy["read_then_write"]:
        graded.passed = False
        graded.status = "failed"
        graded.reason = "tool_or_order"
    return graded, obj, len(writes)


def _matches_bundle(data, plan, frozen):
    """Old archives recorded model policy at launch and task fingerprints by dataset."""
    context = plan.context
    scope_ok = all(data.get(k) == context[k] for k in ("manifest", "framework") if k in context)
    if any(
        context.get(k, {}).get(name) != value
        for k in ("datasets", "manifest", "framework")
        for name, value in frozen.context[k].items()
    ):
        scope_ok = False
    for k in ("model", "tools", "permissions", "requests", "micro_cny"):
        if data.get(k, frozen.context[k]) != context[k]:
            scope_ok = False
    for file in ("cases.json", "grader.py"):
        if data.get("manifest", {}).get("examples/benchmark/skill-execution/" + file) != sha(
            (DATA / file).read_bytes()
        ):
            scope_ok = False
    return scope_ok


def _mismatch(r, data, plan, spec, body, contract):
    label = f"{spec.business}-{r['arm']}"
    dataset_label = spec.business + "-B" if body is None else label
    dataset = plan.context.get("datasets", {}).get(dataset_label)
    if data.get("versions", {}).get(label) != body:
        return "candidate_body"
    if dataset is None and r.get("input_sha") != spec.input_sha:
        return "missing_input_fingerprint"
    if dataset and data.get("official", {}).get(dataset_label, {}).get("dataset_digest") != dataset:
        return "dataset_digest"
    for e in r["events"]:
        if not e["success"]:
            continue
        if e["tool"] == "skill" and (
            body is None or not e.get("body_verified") or not e.get("target")
        ):
            return "skill_body"
        if e["tool"] == "read" and e.get("file") not in (
            "result.json",
            f"input/{spec.case}/request.json",
        ):
            return "input_path"
    for name, wanted in {
        "input_sha": spec.input_sha,
        "answer_sha": spec.answer_sha,
        "body_sha": body,
        "contract": contract,
        "grader": spec.grader,
        "family": spec.family,
    }.items():
        if r.get(name, wanted) != wanted:
            return name
    return None


def _archived_usage(data):
    """Index the original job ledger independently of the order of the trial records."""
    index = defaultdict(Counter)
    for call in data.get("usage", []):
        totals = index[call["label"], call["job"]]
        totals["calls"] += 1
        totals["input"] += call.get("input", 0)
        totals["output"] += call.get("output", 0)
        totals["micro_cny"] += (
            call.get("cost", call["reserved"]) if data["mode"] == "deepseek" else 0
        )
    return index


def audit(data, plan, replies=None, *, cases=CASES, reference=None):
    """Validate identity before pairing. Legacy rows bind inputs via the frozen bundle."""
    expected = dict(plan.expected())
    contracts = {(c.business, c.partition, c.case): c for c in plan.cases}
    frozen = reference if reference is not None else suite_plan()
    frozen_cases = {(c.business, c.case): c for c in frozen.cases}
    answers = {(n, c[0]): c[-1] for n, spec in cases.items() for c in spec["cases"]}
    scope_ok = _matches_bundle(data, plan, frozen)
    candidates = {c.id: c for c in plan.candidates}
    usage = _archived_usage(data)
    observations = []
    details = {}
    for r in data["records"]:
        key = key_of(r)
        if key not in expected:
            observations.append(EvaluationResult(key, "", None))
            continue
        spec = contracts[key.business, key.partition, key.case]
        info = (replies or {}).get(trial_id(r), {})
        if (key.business, key.case) not in answers:
            observations.append(
                EvaluationResult(key, expected[key], None, status="mismatch", reason="unknown task")
            )
            continue
        gold = answers[key.business, key.case]
        try:
            result, obj, count = artifact(r, gold, expected[key], info)
        except (KeyError, TypeError, AttributeError) as exc:
            observations.append(
                EvaluationResult(
                    key,
                    expected[key],
                    None,
                    source="unavailable",
                    status="missing_evidence",
                    reason=f"malformed_receipt: {type(exc).__name__}",
                )
            )
            continue
        body = candidates[key.candidate].bodies[key.business]
        if body is None:
            result.routing = None
        elif result.routing:
            loaded = result.routing["loaded"]
            result.routing["outcome"] = (
                "missing_trace"
                if loaded is None
                else ("loaded" if loaded else "missed")
                if spec.positive
                else ("false_trigger" if loaded else "not_triggered")
            )
        mismatch = _mismatch(r, data, plan, spec, body, expected[key])
        if key.candidate in frozen.ids and result.status == "scored" and not mismatch:
            label = key.business + "-" + ("B" if body is None else key.candidate)
            name = cases[key.business]["name"]
            job = f"{name}-opencode-{'without' if body is None else 'with'}-{key.case}-attempt{int(key.repeat):03}"
            totals = usage.get((label, job))
            if not totals or any(result.usage.get(k) != v for k, v in totals.items()):
                mismatch = "job_usage"
        if not scope_ok:
            result.status, result.reason = "mismatch", "bundle"
        elif spec != frozen_cases[key.business, key.case] or spec.positive is not r.get("positive"):
            result.status, result.reason = "mismatch", "case"
        elif mismatch:
            result.status, result.reason = "mismatch", mismatch
        elif result.status == "scored" and any(
            type(result.usage.get(k)) not in (int, float)
            or not math.isfinite(result.usage[k])
            or result.usage[k] < 0
            for k in ("calls", "input", "output", "micro_cny", "seconds")
        ):
            result.status, result.reason = "missing_evidence", "missing_usage"
        elif replies is not None and result.status == "scored":
            if info and info.get("trace_sha") != r["trace_sha"]:
                result.status, result.reason = "mismatch", "unmatched trial log"
            elif (
                not info
                or not isinstance(info.get("final_text"), str)
                or not info["final_text"].strip()
            ):
                result.status, result.reason = "missing_evidence", "missing_reply"
        observations.append(result)
        details[key] = (r, result, obj, count, gold, info)
    checked = review(plan, observations)
    if replies is not None:
        extra = replies.keys() - {trial_id(r) for r in data["records"]}
        checked.issues.extend({"status": "unexpected_reply", "trial": k} for k in sorted(extra))
    return checked, details


def save_review(folder, checked):
    folder.mkdir(parents=True, exist_ok=True)
    diagnostic = {
        "plan": asdict(checked.plan),
        **checked.summary(),
        "observations": [asdict(r) for r in checked.observations],
    }
    (folder / "integrity.json").write_text(
        json.dumps(diagnostic, ensure_ascii=False, indent=2) + "\n"
    )


def classify(r, expected=None):
    events = r["events"]
    trace = bool(r["trace_sha"] and events)

    def match(tool, file):
        return [
            i
            for i, e in enumerate(events)
            if e["tool"] == tool and e.get("file") == file and e["success"]
        ]

    reads = match("read", f"input/{r['case']}/request.json")
    writes = match("write", "result.json")
    attempted = any(e.get("target") for e in events) if trace else None
    loaded = (
        any(e.get("target") and e["success"] and e["body_verified"] for e in events)
        if trace
        else None
    )
    order = bool(reads and writes and min(reads) < min(writes))
    clean = all(e["allowed"] and e["success"] for e in events)
    score = r["reward"]
    fields = {k: v for k, v in r.items() if k not in ("events", "reward", "blocked", "trace_sha")}
    artifact = bool(
        score["overall"] == 1 and score["input_preserved"] == 1 and score["correct_file"] == 1
    )
    # Secondary observation only. Harbor remains authoritative for file success.
    wrong = None
    if writes:
        if expected is None:
            expected = next(c[-1] for c in CASES[r["business"]]["cases"] if c[0] == r["case"])
        try:
            obj = parse_object(events[writes[-1]]["content"])
            grades, _ = field_grades(obj, expected, lambda a, b: a == b)
            wrong = ",".join(k for k, g in grades.items() if g != "correct")
        except TypeError:
            wrong = "invalid_object"
        except (ValueError, RecursionError):
            wrong = "invalid_json"
    return dict(
        **fields,
        wrong_or_missing_fields=wrong,
        attempted=attempted,
        loaded=loaded,
        read_then_write=order,
        tool_failures=sum(not e["success"] for e in events),
        unexpected=sum(not e["allowed"] for e in events),
        input_preserved=score["input_preserved"],
        file_ok=artifact,
        passed=artifact and trace and order and clean and not r["error"],
        actions=",".join(e["tool"] for e in events),
        gateway_blocks=",".join(r["blocked"]),
    )


def comparison(before, after):
    if any(t["error"] or t["loaded"] is None for t in (before, after)):
        return "unpaired"
    if after["passed"] == before["passed"]:
        return "unchanged"
    return "fixed" if after["passed"] else "harmed"


def paired(rows, plan):
    index = {}
    for row in rows:
        k = row["business"], row.get("partition", "execution"), row["case"], row["repeat"]
        group = index.setdefault(k, {})
        if row["arm"] in group:
            raise ValueError("duplicate trial")
        group[row["arm"]] = row
    for (business, partition, uid, attempt), group in sorted(index.items()):
        if set(group) != set(plan.ids):
            raise ValueError("arm missing")
        yield {
            "business": business,
            **({"partition": partition} if "partition" in next(iter(group.values())) else {}),
            "case": uid,
            "repeat": attempt,
            **{
                arm: r["error"]
                or ("missing_trace" if r["loaded"] is None else "pass" if r["passed"] else "fail")
                for arm in plan.ids
                for r in [group[arm]]
            },
            **{x + "->" + y: comparison(group[x], group[y]) for x, y in plan.comparisons},
        }


def summarize(rows, plan):
    def count(sub):
        pos = [r for r in sub if r["positive"]]
        neg = [r for r in sub if not r["positive"]]
        return dict(
            total=len(sub),
            files=sum(r["file_ok"] for r in sub),
            passed=sum(r["passed"] for r in sub),
            positive_pass=sum(r["passed"] for r in pos),
            negative_pass=sum(r["passed"] for r in neg),
            positive_loads=sum(r["loaded"] is True for r in pos),
            negative_attempts=sum(r["attempted"] is True for r in neg),
            negative_loads=sum(r["loaded"] is True for r in neg),
            missing_trace=sum(r["loaded"] is None for r in sub),
            errors=sum(bool(r["error"]) for r in sub),
            both_pass=sum(
                x == plan.repeats
                for x in Counter(
                    (r["business"], r.get("partition", "execution"), r["case"])
                    for r in sub
                    if r["passed"]
                ).values()
            ),
            **{
                k: sum(r[k] or 0 for r in sub)
                for k in (
                    "calls",
                    "input",
                    "output",
                    "micro_cny",
                    "seconds",
                    "unexpected",
                    "tool_failures",
                )
            },
        )

    report = {}
    for n in (*dict.fromkeys(c.business for c in plan.cases), "all"):
        sub = [r for r in rows if n == "all" or r["business"] == n]
        arms = {
            arm: {
                (r["business"], r.get("partition", "execution"), r["case"], r["repeat"]): r
                for r in sub
                if r["arm"] == arm
            }
            for arm in plan.ids
        }
        out = {k: count(list(a.values())) for k, a in arms.items()}
        for x, y in plan.comparisons:
            pairs = Counter()
            for k, u in arms[x].items():
                v = arms[y][k]
                pairs[comparison(u, v)] += 1
            out[x + "->" + y] = dict(pairs)
        report[n] = out
    return report


def save(data, folder, plan=None):
    if any(
        (folder / name).exists()
        for name in ("receipts.json", "summary.json", "integrity.json", "trials.tsv", "pairs.tsv")
    ):
        raise FileExistsError("refusing to replace retained evaluation files")
    plan = plan or suite_plan()
    checked, _ = audit(data, plan)
    save_review(folder, checked)
    # Preserve the original unpaired rows for execution errors in the legacy TSV.
    # Structural errors or failed tool sequences must never render as business outcomes.
    if checked.issues and (
        any(i["status"] != "failed" for i in checked.issues)
        or len(checked.issues) != sum(bool(r.get("error")) for r in data["records"])
    ):
        raise ValueError("incomplete evaluation, see integrity.json")
    rows = [classify(r) for r in data["records"]]
    summary = summarize(rows, plan)
    summary["official"] = data["official"]
    for name, obj in (("receipts", data), ("summary", summary)):
        (folder / (name + ".json")).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    for name, records in [("trials", rows), ("pairs", list(paired(rows, plan)))]:
        with (folder / (name + ".tsv")).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(records[0]), delimiter="\t", lineterminator="\n")
            w.writeheader()
            w.writerows(records)
    return summary
