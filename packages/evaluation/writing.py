"""Read-only writing task evaluation. Objective checks and opinions stay separate."""

from dataclasses import asdict
from typing import Annotated

from pydantic import Field, TypeAdapter

from .comparison import TrialKey, fingerprint, score_text
from .dimensions import Assessment, assess, subject_id
from .graders import Grader
from .openevals_bridge import ENGINE, Rating, judge
from .skill_bundle import Strict, encode

Text = Annotated[str, Field(pattern=r"\S")]


class Criteria(Strict):
    source: Text
    threshold: Rating
    rubrics: dict[Text, Text] = Field(min_length=1)
    rules: dict[Text, dict] = Field(default_factory=dict)


class Task(Strict):
    id: Text
    input: Text
    responses: dict[Text, str] = Field(min_length=1)


def prepare(tasks, criteria):
    grader = Grader(kind="rules")
    subjects, index = {}, {}
    seen = set()
    for item in tasks:
        task = Task.model_validate(item)
        if task.id in seen:
            raise ValueError("duplicate writing task")
        seen.add(task.id)
        rule = criteria.rules.get(task.id)
        expected = encode(rule)
        if rule is not None:
            grader.reference(expected)
        for name, answer in task.responses.items():
            key = TrialKey("writing", "diagnostic", task.id, 1, name)
            contract = fingerprint(
                [
                    asdict(key),
                    task.input,
                    rule,
                    grader.model_dump(),
                    criteria.rubrics,
                    criteria.threshold,
                ]
            )
            sha = subject_id(contract, None, answer, None)
            if rule is None:
                grade = {
                    "key": asdict(key),
                    "contract": contract,
                    "status": "not_assessed",
                    "passed": None,
                    "fields": {},
                }
            else:
                grade = asdict(score_text(key, contract, grader, answer, expected))
            subjects[sha] = {
                "subject_sha": sha,
                "input": task.input,
                "answer": answer,
                "grade": grade,
                "assessments": [],
                "individual": {},
                "comparisons": {},
            }
            index[task.id, name] = sha
    if not subjects or criteria.rules.keys() - seen:
        raise ValueError("empty writing tasks or unmatched rule")
    return subjects, index


def _ratings(records, subjects, index, criteria, *, individual):
    """Map published ordinal ratings using both record identity and exact text."""
    validator = TypeAdapter(list[Rating] if individual else Rating)
    seen = set()
    for row in records:
        if not isinstance(row, dict) or set(row) != {
            "id",
            "candidate",
            "input_output_sha",
            "row",
            *criteria.rubrics,
        }:
            raise ValueError("wrong human rating columns")
        sha = index.get((row["id"], row["candidate"]))
        if sha is None or sha in seen or type(row["row"]) is not int or row["row"] < 1:
            raise ValueError("duplicate or unmatched human rating")
        seen.add(sha)
        subject = subjects[sha]
        if row["input_output_sha"] != fingerprint([subject["input"], subject["answer"]]):
            raise ValueError("human rating text mismatch")
        for rubric in criteria.rubrics:
            value = validator.validate_python(row[rubric], strict=True)
            if individual:
                if not value:
                    raise ValueError("empty individual ratings")
                subject["individual"][rubric] = {"row": row["row"], "scores": value}
            else:
                subject.setdefault("published", {})[rubric] = {"row": row["row"], "score": value}
                yield _vote(
                    sha,
                    rubric,
                    value,
                    criteria.threshold,
                    "human",
                    criteria.source,
                    f"Published score {value}/4, row {row['row']}. No written comment supplied.",
                )


def _vote(sha, rubric, score, threshold, kind, reviewer, reasoning):
    return Assessment(
        subject_sha=sha,
        rubric=rubric,
        kind=kind,
        reviewer=reviewer,
        score=score / 4,
        is_correct=score >= threshold,
        reasoning=reasoning,
    )


def _compare(subjects, criteria):
    """One comparison per subject and rubric. Raw votes describe spread only."""
    summary = {}
    for rubric in criteria.rubrics:
        matched, disagreements, exact = 0, 0, 0
        panels = []
        for subject in subjects.values():
            ratings = [v for v in subject["assessments"] if v["rubric"] == rubric]
            (model,) = [v for v in ratings if v["kind"] == "model"]
            humans = [v for v in ratings if v["kind"] == "human"]
            pairs = [
                {
                    "reviewer": v["reviewer"],
                    "same_decision": model["is_correct"] == v["is_correct"],
                    "same_score": model["score"] == v["score"],
                }
                for v in humans
            ]
            subject["comparisons"][rubric] = pairs
            if pairs:
                matched += 1
                disagreements += any(not v["same_decision"] for v in pairs)
                exact += all(v["same_score"] for v in pairs)
            panel = subject["individual"].get(rubric)
            if panel:
                values = panel["scores"]
                panel["different_scores"] = len(set(values)) > 1
                panel["split"] = min(values) < criteria.threshold <= max(values)
                panels.append(panel)
        summary[rubric] = {
            "matched": matched,
            "unmatched": len(subjects) - matched,
            "agree": matched - disagreements,
            "disagree": disagreements,
            "exact": exact,
            "individual": {
                "covered": len(panels),
                "ratings": sum(len(v["scores"]) for v in panels),
                "different_scores": sum(v["different_scores"] for v in panels),
                "split": sum(v["split"] for v in panels),
            },
        }
    return summary


def evaluate(tasks, criteria, *, human=(), individual=(), assessments=(), replies=None):
    criteria = Criteria.model_validate(criteria)
    subjects, index = prepare(tasks, criteria)
    votes = list(_ratings(human, subjects, index, criteria, individual=False))
    votes.extend(_ratings(individual, subjects, index, criteria, individual=True))
    for item in assessments:
        vote = Assessment.model_validate(item)
        if vote.kind != "human" or vote.rubric not in criteria.rubrics:
            raise ValueError("expected independent human assessment of a configured rubric")
        votes.append(vote)
    requests, receipts = judge(subjects, criteria.rubrics, replies)
    votes.extend(
        _vote(
            r["subject_sha"],
            r["rubric"],
            r["score"],
            criteria.threshold,
            "model",
            ENGINE + " offline fixture",
            r["reasoning"],
        )
        for r in receipts
    )
    opinions = assess(subjects, votes, separate_rules=True)
    outcomes = [s["grade"]["passed"] for s in subjects.values()]
    report = {
        "version": "writing.v1",
        "criteria": criteria.model_dump(),
        "cases": len({k[0] for k in index}),
        "responses": len(subjects),
        "objective": {
            "passed": outcomes.count(True),
            "failed": outcomes.count(False),
            "not_assessed": outcomes.count(None),
        },
        "judge": {"engine": ENGINE, "simulated": True, "local_calls": len(receipts)},
        "opinions": opinions,
        "comparison": _compare(subjects, criteria),
        "cost": {
            "external_requests": 0,
            "model_tokens": 0,
            "model_cost_cny": 0,
            "historical": None,
        },
    }
    artifacts = {
        "requests": requests,
        "replies": receipts,
        "review_inputs": [
            {k: subjects[sha][k] for k in ("subject_sha", "input", "answer")}
            for sha in sorted(subjects)
        ],
        "assessments": [v.model_dump() for v in votes],
        "subjects": list(subjects.values()),
    }
    report["fingerprints"] = {k: fingerprint(v) for k, v in artifacts.items()}
    return report, artifacts
