"""Local audit of the two frozen observatory texts. Never launch a CLI or select a new draft."""

from collections import Counter
from pathlib import Path

from packages.evaluation.comparison import TrialKey, fingerprint, metrics, review, score_text
from packages.evaluation.iteration_report import delivery_risk, paired_delta
from packages.evaluation.skill_bundle import encode
from scripts import codex_acceptance as study

CONFIRMED_PLAN = "ea30e7269f088bffc24e5aefa56caed4e835cdcfcb243a8253d703e886bd4ae7"


def collect(folder: Path):
    """Refuse partial runs instead of grading only the completed sessions."""
    stamp = study.load(folder / "completed.json")
    spec = study.load(folder / "plan.json")
    if (
        fingerprint(spec) != stamp["plan_sha"]
        or stamp["plan_sha"] != CONFIRMED_PLAN
        or stamp["sessions"] != 64
    ):
        raise ValueError("unsealed run")
    if {p.name for p in folder.glob("[0-9]*.json")} != {f"{i:02}.json" for i in range(1, 65)}:
        raise ValueError("missing or extra sessions")
    return {
        **stamp,
        "runtime": spec["runtime"],
        "turns": [study.load(folder / f"{i:02}.json") for i in range(1, 65)],
    }


def assess(receipts):
    plan, inputs, jobs = study.prepare()
    spec = study.manifest(plan, jobs)
    # Check the archived execution hash as part of its original commitment.
    spec["runtime"] = receipts["runtime"]
    turns = receipts["turns"]
    if (
        fingerprint(spec) != receipts["plan_sha"]
        or len(turns) != len(jobs)
        or receipts["sessions"] != len(jobs)
    ):
        raise ValueError("changed plan or incomplete execution")
    critical = study.load(study.ARCHIVE / "frozen.json")["critical"]
    past = {r["thread_sha256"] for r in study.load(study.SOURCE / "report.json")["turns"]}
    past.update(r["thread_sha256"] for r in study.load(study.probe.OUTPUT / "report.json"))
    grades = []
    totals = {role: Counter() for role in study.ROLES}
    for (identity, _), row in zip(jobs, turns, strict=True):
        if (
            any(identity[k] != row.get(k) for k in identity)
            or row["status"] != "completed"
            or not row["thread_sha256"]
            or row["thread_sha256"] in past
            or not isinstance(row["answer"], str)
            or not row["answer"].strip()
        ):
            raise ValueError("invalid or mispaired receipt")
        usage = row["usage"]
        if (
            any(
                type(usage[k]) is not int or usage[k] < 0
                for k in ("input_tokens", "cached_input_tokens", "output_tokens")
            )
            or usage["cached_input_tokens"] > usage["input_tokens"]
        ):
            raise ValueError("invalid subscription usage")
        key = TrialKey(**row["key"])
        totals[key.candidate].update(usage)
        reference = encode(study.expected(inputs[key.case][1]))
        grades.append(
            score_text(
                key,
                row["contract"],
                study.GRADER,
                row["answer"],
                reference,
                trace=row["thread_sha256"],
                usage={"calls": 1, **usage},
            )
        )
    checked = review(plan, grades)
    if checked.issues or len(checked.valid) != len(jobs):
        raise ValueError("invalid grade, contract or duplicated session")
    panels = {role: {} for role in plan.ids}
    for k, grade in checked.valid.items():
        panels[k.candidate][k.case, k.repeat] = grade
    before, after = study.ROLES
    pairs = paired_delta(panels, before, after, critical)
    by_case = {}
    for uid, (family, params) in inputs.items():
        by_case[uid] = {
            "family": family,
            "expected": study.expected(params),
            **{name: [panel[uid, r].passed for r in (1, 2)] for name, panel in panels.items()},
            "gained_fields": [
                sorted(panels[after][uid, r].correct - panels[before][uid, r].correct)
                for r in (1, 2)
            ],
            "lost_fields": [
                sorted(panels[before][uid, r].correct - panels[after][uid, r].correct)
                for r in (1, 2)
            ],
        }
    scores = {}
    for name, panel in panels.items():
        scores[name] = {
            **metrics(panel.values()),
            "correct_by_repeat": [
                sum(v.passed for (_, r), v in panel.items() if r == i) for i in (1, 2)
            ],
            "passed_both": [uid for uid, d in by_case.items() if all(d[name])],
            "passed_once": [uid for uid, d in by_case.items() if sum(d[name]) == 1],
            "failed_both": [uid for uid, d in by_case.items() if not any(d[name])],
            "usage": dict(totals[name]),
        }
    return {
        "scope": "independent_text_acceptance",
        "plan_sha": receipts["plan_sha"],
        "receipts_sha": fingerprint(receipts),
        "questions": len(inputs),
        "repeats": plan.repeats,
        "sessions": len(turns),
        "elapsed_seconds": receipts["seconds"],
        "usage": dict(totals[before] + totals[after]),
        "scores": scores,
        "change": pairs,
        "delivery_risk": delivery_risk(pairs),
        "by_case": by_case,
    }


def replay():
    receipts = study.load(study.ARCHIVE / "receipts.json")
    if receipts["plan_sha"] != CONFIRMED_PLAN:
        raise ValueError("different execution plan")
    report = assess(receipts)
    if report != study.load(study.ARCHIVE / "report.json"):
        raise ValueError("saved report does not match the receipts")
    return report


if __name__ == "__main__":
    report = replay()
    print(
        {name: score["passed"] for name, score in report["scores"].items()}, report["delivery_risk"]
    )
