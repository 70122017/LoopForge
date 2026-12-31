"""Project a verified matched/V3 training archive onto its pre-edit seed receipts."""

from packages.benchmark.materials import digest
from packages.benchmark.paired_review import usage
from packages.benchmark.skillopt_matched import site
from packages.evaluation.comparison import (
    Candidate,
    Case,
    Plan,
    TrialKey,
    fingerprint,
    score_text,
)
from packages.evaluation.iteration_baseline import baseline


def _prefix(plan, task, run):
    business, seed = plan.cases[0].business, task["seed"]
    contracts = dict(plan.expected())
    rows, grades = [], []
    for row in run["receipts"]:
        if row["role"] != "target":
            break
        rows.append(row)
        case = task["cases"][row["case"]]
        part = "development" if case["partition"] == "train" else case["partition"]
        key = TrialKey(business, part, row["case"], 1, plan.ids[0])
        if key not in contracts:
            raise ValueError("unplanned original receipt")
        request = site.post(seed, case["question"])
        # The common seed was dispatched by the official lane as a float.
        request["temperature"] = float(request["temperature"])
        matches = (
            not row["probe"]
            and row["model"] == plan.context["model"] == request["model"]
            and [request["temperature"], request["max_tokens"]] == plan.context["target"]
            and row["system_sha"] == digest(seed)
            and row["request_sha256"] == digest(request)
        )
        grades.append(
            score_text(
                key,
                contracts[key] if matches else "",
                site.GRADER,
                row["content"],
                case["expected_answer"],
                trace=str(row["n"]),
            )
        )
    cutoff = rows[-1]["n"] if rows else 0
    actual = usage(rows, [t for t in run["retries"] if t["before"] <= cutoff])
    return baseline(
        plan,
        grades,
        budget_preview={k: plan.context[k] for k in ("requests", "micro_cny")},
        actual_usage=actual,
    )


def archive_baselines(record, arms):
    """Per-arm training caps and actual pre-edit spend. Shared prefixes are billed once."""
    spec = record["plan"]
    calls, micro = spec.get("training_cap") or spec["train_cap"]
    budget = {"requests": calls, "micro_cny": micro}
    result = {}
    for business, task in spec["tasks"].items():
        cases = tuple(
            Case(
                business,
                "development" if c["partition"] == "train" else c["partition"],
                q,
                c["family_id"],
                fingerprint(c["question"]),
                fingerprint(c["expected_answer"]),
                fingerprint(spec.get("grader", site.GRADER.model_dump())),
            )
            for q, c in task["cases"].items()
            if c["partition"] in {"train", "validation"}
        )
        plan = Plan(
            cases,
            (Candidate("original", {business: digest(task["seed"])}),),
            1,
            {
                **budget,
                "model": spec["model"],
                "tools": [],
                "permissions": [],
                "target": task["settings"]["target"],
            },
        )
        result[business] = {
            arm: _prefix(plan, task, record["results"][business][arm]) for arm in arms
        }
    return result
