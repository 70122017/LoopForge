"""Project offline SpreadsheetBench rollouts onto LoopForge's existing diagnostics.

Only seed trials and the separate post-training regression belong here. Validation
is never copied into the regression, and no score flows back into SkillOpt.
"""

from collections import Counter, defaultdict
from dataclasses import replace
from statistics import fmean

from .comparison import Candidate, Case, EvaluationResult, Plan, TrialKey, review
from .iteration_baseline import _families, baseline
from .iteration_report import assess_trajectory
from .splits import validate_partition_inputs

_BUSINESS = "spreadsheetbench"
_PARTITIONS = {"development", "validation", "regression"}


def plans(cases, seed, bodies, repeats):
    """Preflight a split workbook manifest before a single rollout is dispatched."""
    manifest = []
    sources = []
    for uid, spec in cases.items():
        split = spec["partition"]
        if split not in _PARTITIONS:
            raise ValueError("unexpected spreadsheet partition")
        files = spec["files"]
        if (
            not files
            or len(files) != spec["n_cases"]
            or not all(file.get("input_sha") and file.get("answer_sha") for file in files.values())
        ):
            raise ValueError("incomplete workbook manifest")
        sources.extend((file["input_sha"], split) for file in files.values())
        manifest.append(
            Case(
                _BUSINESS,
                split,
                uid,
                spec["family"].strip().casefold(),
                spec["input_sha"],
                spec["answer_sha"],
                spec["grader_sha"],
            )
        )
    # Check both task and workbook identity before splitting the two views.
    validate_partition_inputs(sources + [(c.input_sha, c.partition) for c in manifest])
    plan = Plan(
        tuple(manifest),
        (Candidate(seed, {_BUSINESS: seed}),),
        1,
        {
            "model": "offline-script",
            "tools": ["xlsx"],
            "permissions": [],
            "requests": 0,
            "micro_cny": 0,
        },
        comparisons=(),
    )
    return (
        replace(plan, cases=tuple(c for c in manifest if c.partition != "regression")),
        replace(
            plan,
            cases=tuple(c for c in manifest if c.partition == "regression"),
            candidates=tuple(Candidate(b, {_BUSINESS: b}) for b in sorted(bodies)),
            repeats=repeats,
        ),
    )


def workbook_fields(cases, reviews):
    """Map observed target and protected regions independently. Unknown stays absent."""
    fields = {}
    for group, records, key in (("target", cases, "ok"), ("protected", reviews, "protected_ok")):
        for record in records:
            if group == "target" and record.get("stage") != "eval":
                continue
            if type(record.get(key)) is bool:
                fields[f"{group}:{record['no']}"] = "correct" if record[key] else "wrong_value"
    return fields


def _check_trial(row, spec):
    """Check provenance and consistency of the recorded verdict, never grade cells here."""
    if not spec or any(row.get(k) != spec[k] for k in ("input_sha", "answer_sha", "grader_sha")):
        return "mismatch", "task_contract"
    if row.get("exec_ok") is not True or any(
        row.get(k, True) is not True for k in ("llm_ok", "code_ok")
    ):
        return "failed", "execution"
    n = spec["n_cases"]
    if not row.get("trace") or len(row.get("file_reviews") or ()) != n:
        return "missing_evidence", "workbook_trace"
    if (
        row.get("n_cases") != n
        or row.get("n_exec_pass", n) != n
        or len(row.get("cases") or ()) != n
    ):
        return "mismatch", "rollout_size"
    outcomes = {str(o.get("no")): o for o in row["cases"] if isinstance(o, dict)}
    reviews = {str(r.get("no")): r for r in row["file_reviews"] if isinstance(r, dict)}
    if outcomes.keys() != spec["files"].keys() or reviews.keys() != outcomes.keys():
        return "mismatch", "workbook_ids"
    for no, digests in spec["files"].items():
        result, file = outcomes[no], reviews[no]
        if any(file.get(k) != digests[k] for k in ("input_sha", "answer_sha")):
            return "mismatch", "workbook_contract"
        if file.get("status") != "ok" or not file.get("output_sha"):
            return "failed", "output_file"
        if result.get("stage") != "eval" or str(result.get("reason", "")).startswith(
            ("eval-exception", "load error:", "file not exist")
        ):
            return "failed", "evaluation"
    fields = workbook_fields(row["cases"], row["file_reviews"])
    if len(fields) != 2 * n:
        return "missing_evidence", "workbook_fields"
    hits = sum(o["ok"] for o in outcomes.values())
    if (
        type(row.get("hard")) is not int
        or row.get("n_pass") != hits
        or row.get("soft") != hits / n
        or row.get("hard") != int(hits == n)
        or row.get("ok", hits == n) is not (hits == n)
        or row.get("fields") != fields
    ):
        return "mismatch", "rollout_score"
    return "scored", None


def _observations(plan, rows, cases, traces):
    expected = dict(plan.expected())
    for row in rows:
        key = TrialKey(_BUSINESS, row["partition"], row["id"], row["repeat"], row["body_sha"])
        status, reason = _check_trial(row, cases.get(key.case))
        trace = row.get("trace")
        if trace and traces[trace] > 1:
            status, reason = "mismatch", "reused_execution"
        yield EvaluationResult(
            key,
            expected.get(key, ""),
            bool(row["hard"]) if status == "scored" else None,
            row.get("fields", {}),
            status=status,
            reason=reason,
            source="file",
            trace=trace,
            answer_sha=row.get("answer_sha"),
            grader_sha=row.get("grader_sha"),
        )


def _workbooks(rows):
    """Keep the average of per-task soft scores distinct from pooled workbook accuracy."""
    return {
        "valid_trials": len(rows),
        "workbook_count": sum(r["n_cases"] for r in rows),
        "hard_mean": fmean(r["hard"] for r in rows) if rows else None,
        "soft_mean": fmean(r["soft"] for r in rows) if rows else None,
        "protected_changes": sum(
            not file["protected_ok"] for r in rows for file in r["file_reviews"]
        )
        if rows
        else None,
    }


def report(
    *,
    cases,
    seed,
    tracks,
    rows,
    training_cost=None,
    budget_preview=None,
    repeats=1,
    interrupted=False,
    first=None,
    first_round=None,
):
    """Report task-level official hard scores and separate workbook field losses."""
    bodies = {seed}
    parent = seed
    admitted = None
    for step in tracks:
        if step["parent"] != parent:
            raise ValueError("wrong working parent in spreadsheet trajectory")
        accepted = step["decision"] in {"accept", "accept_new_best"}
        if step["ordinary"] != (step["proposal"] if accepted else parent):
            raise ValueError("ordinary spreadsheet version disagrees with decision")
        if accepted and admitted is None:
            admitted = step["ordinary"], step["round"]
        bodies.update(step[k] for k in ("proposal", "working", "ordinary") if step[k])
        if step["best"] not in bodies:
            raise ValueError("unrecorded best spreadsheet version")
        parent = step["working"]
    final = tracks[-1]["best"] if tracks else seed
    # The official final verification can promote a working document at the end.
    expected = admitted or ((final, len(tracks)) if final != seed else (None, None))
    if (first, first_round) == (None, None):
        first, first_round = expected
    elif (first, first_round) != expected:
        raise ValueError("wrong first spreadsheet version")

    initial, regression = plans(cases, seed, bodies, repeats)
    rows = list(rows)
    if any(r["partition"] not in _PARTITIONS for r in rows):
        raise ValueError("unexpected spreadsheet receipt partition")
    traces = Counter(row.get("trace") for row in rows)
    seed_rows = (r for r in rows if r["partition"] != "regression")
    post_rows = [r for r in rows if r["partition"] == "regression"]
    original = baseline(
        initial, _observations(initial, seed_rows, cases, traces), budget_preview=budget_preview
    )
    checked = review(regression, _observations(regression, post_rows, cases, traces))
    groups = defaultdict(dict)
    workbooks = defaultdict(list)
    for trial, raw in zip(checked.observations, post_rows, strict=True):
        k = trial.key
        if k in checked.valid:
            groups[k.candidate][k.case, k.repeat] = trial
            workbooks[k.candidate].append(raw)
    # Partial candidates cannot prove even a single matched gain. Other complete
    # bodies remain usable, including a rejected proposal when it was replayed.
    size = len(regression.cases)
    panels = {b: p for b, p in groups.items() if len(p) == size * repeats}
    unavailable = None
    if interrupted:
        unavailable = "interrupted"
    elif seed not in panels or final not in panels:
        unavailable = "incomplete_regression"
    result = assess_trajectory(
        panels if not unavailable else {},
        original=seed,
        final=final,
        first=first,
        first_round=first_round,
        tracks=tracks,
        critical=None,
        questions=size,
        repeats=repeats,
        training_cost=training_cost,
        unavailable=unavailable,
        partition="regression",
    )
    result["issues"] = checked.issues
    result["workbooks"] = {b: _workbooks(workbooks[b]) for b in regression.ids}
    if checked.issues and result["coverage"]["status"] == "measured":
        result["coverage"].update(status="partial", reason="incomplete_regression")
    result["coverage"].update(
        families=_families(regression.cases),
        planned_trials=len(bodies) * size * repeats,
        valid_trials=len(checked.valid),
    )
    return {"baseline": original, "regression": result}
