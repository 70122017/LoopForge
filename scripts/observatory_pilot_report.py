"""Paired diagnostics on the frozen pilot. Nothing here selects or rejects a draft."""

from packages.evaluation.iteration_report import assess_runs, observations, paired_delta
from packages.evaluation.skill_bundle import encode


def feedback_rounds(run):
    observed = []
    for step in run["steps"]:
        n = step["round"]
        text = "\n".join(
            e["messages"][1] for e in run["edits"] if e["stage"] == "analyst" and e["round"] == n
        )
        if any(
            prefix + encode(row) in text
            for row in step["development_progress"]["by_case"].values()
            for prefix in ('"development_progress": ', "development_progress ")
        ):
            observed.append(n)
    return observed


def retention(fixed, correct):
    saved = fixed & correct
    return {
        "fixed": [list(k) for k in sorted(fixed)],
        "lost": [list(k) for k in sorted(fixed - correct)],
        "kept": len(saved),
        "total": len(fixed),
        "rate": len(saved) / len(fixed) if fixed else None,
    }


def compare(runs, result, critical):
    panels = observations(t["grade"] for t in result["trials"])
    keys = {(f"p{n:02}", r) for n in range(1, 17) for r in (1, 2)}
    if not panels or any(p.keys() != keys for p in panels.values()):
        raise ValueError("unpaired pilot answers")
    correct = {sha: {k for k, r in panel.items() if r.passed} for sha, panel in panels.items()}

    assessments = assess_runs(runs, result, critical, panels=panels)

    def delta(a, b):
        return paired_delta(panels, a, b, critical)

    base = result["scores"]["direct"]["snapshots"]["original"]
    outcomes = {}
    repaired = {}
    ends = {}
    for arm, run in runs.items():
        scores = result["scores"][arm]
        snap = scores["snapshots"]
        first, second, last = (snap[i] for i in ("first", "second", "final"))
        ends[arm] = last
        start = run.get("first_round", run["milestones"]["first"])
        first_set = correct[first] - correct[base] if first else set()
        later = start is not None and start < 4 and first != last
        repaired[arm] = first_set if later else set()
        best = assessments[arm]["trajectory"]["best"]
        initial = best["final_vs_original"]
        outcomes[arm] = {
            "scope": "best",
            "correct": {k: len(correct[sha]) if sha else None for k, sha in snap.items()},
            "both_repeats": scores["all_repeats_correct"],
            "final_vs_original": initial,
            "critical_field_losses": sum(len(v["fields"]) for v in initial["critical_losses"]),
            "first_retention": retention(first_set, correct[last]) if later else None,
            "second_retention": best["second_retention"]
            if "round_versions" in run
            else retention(correct[second] - correct[base], correct[last]),
            "recovered_after_relapse": best["recovered_after_relapse"],
            "recovered_after_harm": best["recovered_after_harm"],
            "first_to_second": delta(first, second) if start is not None and start <= 2 else None,
            "second_to_third": best["steps"][2],
            "third_to_final": best["steps"][3],
            "second_to_final": best["second_to_final"],
            "continuous": best["continuous"],
            "decision": scores["decision"],
            "training_meter": run["meter"],
        }
    exposure = {arm: feedback_rounds(runs[arm]) for arm in ("off", "on")}
    if exposure["off"] or 1 in exposure["on"]:
        raise ValueError("feedback reached the wrong arm or round")
    common = repaired["on"] & repaired["off"]
    shared = {arm: retention(common, correct[ends[arm]]) for arm in exposure}

    # Only compare relapse on paired repairs. No common fixes means no denominator.
    def risks(arm):
        outcome = outcomes[arm]
        return (
            outcome["final_vs_original"]["harmed"],
            len(shared[arm]["lost"]),
            outcome["critical_field_losses"],
            -outcome["correct"]["final"],
            -outcome["second_to_final"]["net"],
        )

    b, c = risks("off"), risks("on")
    signal = None
    if exposure["on"] and common:
        signal = all(x <= y for x, y in zip(c, b, strict=True)) and (c[0] < b[0] or c[1] < b[1])
    return {
        "arms": outcomes,
        "assessments": assessments,
        "signal_scope": "best",
        "feedback_rounds": exposure,
        "feedback_observed": bool(exposure["on"]),
        "common_first_repairs": shared,
        "favorable_signal": signal,
        "on_vs_off": delta(ends["off"], ends["on"]),
        "on_vs_direct": delta(ends["direct"], ends["on"]),
    }
