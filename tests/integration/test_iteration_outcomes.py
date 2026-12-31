"""No provider. Verify frozen reports separately from the training and delivery gates."""

import csv
import socket
from copy import deepcopy

import pytest

from packages.evaluation.iteration_report import assess, assess_runs, observations
from scripts import iteration_outcomes as archive


def panel(outcomes, loss=False):
    rows = []
    for name, hits in outcomes.items():
        for i, ok in enumerate(hits, 1):
            rows.append(
                {
                    "key": {
                        "case": f"q{i}",
                        "partition": "locked_test",
                        "business": "demo",
                        "repeat": 1,
                        "candidate": name,
                    },
                    "contract": "demo",
                    "passed": ok,
                    "answer_sha": f"gold{i}",
                    "grader_sha": "grader",
                    "fields": {
                        "action": "wrong_value"
                        if loss and name == "final" and i == 2
                        else "correct",
                        "other": "correct" if ok else "wrong_value",
                    },
                }
            )
    return observations(rows)


def view(scores, **overrides):
    opts = {"questions": 2, "repeats": 1, "first_round": 1, "rounds": 4, "training_cost": {}}
    opts.update(overrides)
    return assess(scores, {k: k for k in scores}, ["action"], **opts)


def test_critical_loss_can_block_a_net_gain_without_a_whole_question_loss():
    scores = {"original": [False, False], "first": [False, False], "final": [True, False]}
    clean = view(panel(scores))
    blocked = view(panel(scores, True))
    assert clean["research"]["direction"] == blocked["research"]["direction"] == "improved"
    assert clean["delivery_risk"]["decision"] == "eligible_for_review"
    assert clean["delivery_risk"]["approval"] == "not_reviewed"
    assert blocked["delivery_risk"]["blockers"] == ["no_critical_loss"]
    assert blocked["research"]["after_second"] is None
    assert blocked["research"]["first_repairs"]["relapse_rate"] is None
    assert blocked["research"]["final_minus"]["original"]["harm_rate"] is None
    assert blocked["research"]["trials"][1]["critical_losses"] == ["action"]


def test_recovery_and_no_fabricated_retention():
    rows = panel(
        {
            "original": [False, True],
            "first": [True, True],
            "second": [False, False],
            "final": [True, True],
        }
    )
    r = view(rows)["research"]
    assert r["recovered_after_relapse"] == r["recovered_after_harm"] == 1
    assert r["first_repairs"]["relapsed"] == 0 and r["after_second"] == 2
    snapshots = {k: k for k in rows}
    snapshots["final"] = "first"
    cached = assess(
        rows,
        snapshots,
        ["action"],
        questions=2,
        repeats=1,
        first_round=1,
        rounds=4,
        training_cost={},
    )
    assert cached["research"]["first_repairs"] is None
    assert cached["research"]["trials"][0]["relapsed"] is None


@pytest.mark.parametrize(
    "fault", ["missing", "candidate", "duplicate", "grade", "key", "answer", "wrong_split"]
)
def test_refuse_mixed_or_unpaired_data(fault):
    root = archive.ARCHIVE / "2026-12-29/iteration-offline-01"
    runs = archive.load(root / "training.json")["skill"]
    result = archive.load(root / "report.json")["targets"]["skill"]
    grade = result["trials"][0]["grade"]
    if fault == "missing":
        result["trials"].pop()
    elif fault == "candidate":
        runs["skillopt"]["milestones"]["final"] = 2
    elif fault == "duplicate":
        result["trials"].append(deepcopy(result["trials"][0]))
    elif fault == "grade":
        grade["grader_sha"] = "other"
    elif fault == "key":
        grade["key"]["repeat"] = 3
    elif fault == "answer":
        grade["answer_sha"] = "other"
    else:
        grade["key"]["partition"] = "validation"
    with pytest.raises(ValueError):
        assess_runs(runs, result, ["通知"])


def test_regrade_real_and_simulated_receipts(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected connection")

    monkeypatch.setattr(socket.socket, "connect", deny)
    dest = tmp_path / "audit"
    archive.main(dest)
    report = archive.load(dest / "outcomes.json")
    assert report["external_calls"] == report["micro_cny"] == 0
    assert (
        report["interrupted"]["research"] is None and report["interrupted"]["delivery_risk"] is None
    )
    assert sum(sim["acceptance_calls"] for sim in report["simulations"].values()) == 192
    real = report["v3"]
    assert sum(v["requests"] for v in real["acceptance_usage"].values()) == 448
    arms = real["assessments"]
    rental = arms["rental"]
    assert [
        rental[a]["research"]["final_minus"]["original"]["net"]
        for a in ("direct", "official", "single", "double")
    ] == [10, 3, 7, -3]
    for group in arms.values():
        for row in group.values():
            assert row["research"]["after_second"] == 0
            assert row["delivery_risk"]["decision"] == "keep_original"
            assert len(row["research"]["trials"]) == 64
    official = rental["official"]["research"]
    assert official["first_repairs"]["retained"] == 4
    assert official["first_repairs"]["relapse_rate"] == 2 / 6
    assert [(r["case"], r["repeat"]) for r in official["trials"] if r["relapsed"]] == [
        ("T24", 1),
        ("T24", 2),
    ]
    assert rental["direct"]["research"]["first_repairs"] is None
    assert arms["airing"]["single"]["selection"]["outcome"] == "original_body"
    assert arms["airing"]["official"]["selection"]["outcome"] == "no_admission"
    for key, unit in (("requests", "requests"), ("micro_cny", "micro")):
        charged = sum(
            v["research"]["training_cost"]["charged"][key]
            for group in arms.values()
            for v in group.values()
        )
        acceptance = sum(v[unit] for v in real["acceptance_usage"].values())
        assert charged + acceptance == real["historical_usage"][unit]
    for filename, n in (("summary.tsv", 8), ("trials.tsv", 512)):
        with (dest / filename).open() as stream:
            head, *rows = csv.reader(stream, delimiter="\t")
        assert len(rows) == n and all(len(r) == len(head) for r in rows)
