"""Exercise final report publication from controlled frozen versions, without a CLI."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models
from apps.api.app.iteration_acceptance import accept, acceptance_budget
from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_report import assess_runs
from packages.evaluation.skill_bundle import encode, parse
from scripts import iteration_offline
from tests.integration.test_codex_business import BODY, LINES, answer, procurement, render


def frozen(name, engine, feedback, final=4):
    # Minimal ordinary-step ledger. No model, gate or selection runs during acceptance.
    versions = {str(i): BODY.replace(LINES[0], text) for i, text in enumerate(LINES)}
    parent = best = 0
    steps = []
    for n in range(1, 5):
        if n <= final:
            best = n
        steps.append(
            {
                "round": n,
                "proposal": n,
                "body_sha": fingerprint(versions[str(n)]),
                "parent": parent,
                "parent_sha": fingerprint(versions[str(parent)]),
                "retained": best,
                "retained_sha": fingerprint(versions[str(best)]),
                "decision": "accept_new_best" if n == best else "reject",
            }
        )
        parent = best
    return {
        "arm": {"target": "skill", "id": name, "engine": engine, "progress_feedback": feedback},
        "engine": engine,
        "native": {},
        "milestones": {
            "original": 0,
            "first": 1 if final else None,
            "second": min(2, final),
            "final": final,
        },
        "steps": steps,
        "versions": versions,
        "calls": {"target": 26, "optimizer": 4},
        "meter": {"source": "fixture", "attempts": 20, "shared_reuses": 10, "completed": 20},
    }


def evaluate(tmp_path, runs, *, repeats=2, respond=answer):
    bundle, spec = procurement(tmp_path / "pack")
    spec["acceptance_repeats"] = repeats
    spec["arms"] = [v["arm"] for v in runs.values()]
    db_engine = create_engine("sqlite://")
    models.Base.metadata.create_all(db_engine)
    try:
        with Session(db_engine) as db:
            project, bindings = iteration_offline.bind(db, bundle, spec)
            source, cases = bindings["skill"]
            locked = [b.case.case for b in cases if b.partition == "locked_test"]
            budget, total = acceptance_budget({"skill": runs}, spec, len(locked))
            model = SimpleNamespace(answer=lambda req: respond(render(req["messages"])))
            report = accept(
                db, project, source.id, "skill", bundle, locked, runs, spec, model, budget
            )
            assert budget.state.calls == {"target": total}
            return parse(encode(report))
    finally:
        db_engine.dispose()


@pytest.mark.parametrize("engine", ["direct", "skillopt"])
@pytest.mark.parametrize("final", [0, 1, 4])
def test_missing_groups_have_no_implied_effect_or_free_cost(tmp_path, engine, final):
    runs = {"solo": frozen("solo", engine, True, final)}
    report = evaluate(tmp_path, runs)
    stats = assess_runs(runs, report, ["签批"])
    comparisons = report["comparisons"]
    assert (
        comparisons["on_vs_direct"]
        is comparisons["off_vs_direct"]
        is comparisons["on_vs_off"]
        is None
    )
    assert comparisons["feedback_intervention"] is None
    assert report["vs_direct"] == ({} if engine == "direct" else None)
    single = comparisons["arms"]["solo"]
    assert single["accuracy"]["first"] == (0.5 if final else None)
    assert single["accuracy"]["final"] == {0: 2 / 6, 1: 3 / 6, 4: 1}[final]
    assert single["stable_net_questions"] == {0: 0, 1: 1, 4: 4}[final]
    assert single["critical_fields_fixed"] == {0: 0, 1: 2, 4: 8}[final]
    assert single["attempts_per_net_correct_question"] == {0: None, 1: 20, 4: 5}[final]
    assert single["inclusive_attempts_per_net_correct_question"] == {0: None, 1: 30, 4: 7.5}[final]
    if final <= 1:
        assert stats["solo"]["research"]["first_repairs"] is None
        assert single["attempts_including_shared"] == 30


def test_arms_paired_by_meaning_not_names_or_order(tmp_path):
    runs = {
        "candidate": frozen("candidate", "skillopt", True),
        "direct": frozen("direct", "skillopt", False, 3),
        "manual": frozen("manual", "direct", True),
    }
    runs["direct"]["meter"]["prefix"] = {"source": "candidate", "observed": True}
    report = evaluate(tmp_path, runs)
    checks = report["comparisons"]
    assert report["unique_bodies"] == 5 and len(report["trials"]) == 60
    assert checks["feedback_intervention"]
    assert checks["on_vs_off"]["before"] == "direct"
    assert checks["on_vs_off"]["after"] == "candidate"
    assert checks["on_vs_off"]["fixed_ids"] == [["ta", 1], ["ta", 2]]
    assert checks["on_vs_direct"]["unchanged_body"]
    assert checks["off_vs_direct"]["net"] == -2
    assert report["vs_direct"]["direct"]["net"] == -2
    assert checks["off_vs_direct"]["different_feedback"]
    assert checks["on_vs_off"]["common_first_repairs"]["direct"]["kept"] == 0
    assert checks["on_vs_off"]["common_first_repairs"]["candidate"]["kept"] == 2
    assert checks["arms"]["candidate"]["critical_fields_lost"] == 0
    stats = assess_runs(runs, report, ["签批"])
    assert stats["direct"]["research"]["first_repairs"]["relapsed"] == 2
    assert stats["candidate"]["research"]["first_repairs"]["retention_rate"] == 1
    assert stats["candidate"]["research"]["after_second"] == 4
    broken = deepcopy(report)
    broken["comparisons"]["on_vs_off"]["net"] = 0
    with pytest.raises(ValueError, match="comparison"):
        assess_runs(runs, broken, ["签批"])


def test_no_intervention_identical_text_and_no_direct(tmp_path):
    runs = {"x": frozen("x", "skillopt", False), "y": frozen("y", "skillopt", True)}
    runs["y"]["meter"].update(
        attempts=0, completed=0, shared_reuses=30, prefix={"source": "x", "observed": False}
    )
    report = evaluate(tmp_path, runs, repeats=1)
    checks = report["comparisons"]
    assert checks["feedback_intervention"] is False
    assert checks["on_vs_off"]["unchanged_body"]
    assert checks["on_vs_direct"] is None
    assert checks["arms"]["y"]["attempts_per_net_correct_question"] is None
    assert checks["arms"]["y"]["inclusive_attempts_per_net_correct_question"] == 7.5
    assert len(report["trials"]) == 24
    assert not assess_runs(runs, report, ["签批"])["x"]["coverage"]["stability_measured"]


@pytest.mark.parametrize("fault", ["original", "id", "engine", "target"])
def test_incompatible_arms_are_rejected_before_opening(fault):
    runs = {"x": frozen("x", "skillopt", False), "y": frozen("y", "skillopt", True)}
    if fault == "original":
        runs["x"]["versions"]["0"] = "other"
    else:
        runs["x"]["arm"][fault] = "other"
    with pytest.raises(ValueError, match="arm"):
        acceptance_budget({"skill": runs}, {"acceptance_limit": 999, "acceptance_repeats": 1}, 6)


def test_ledger_does_not_allow_fabricated_first_repairs(tmp_path):
    runs = {"solo": frozen("solo", "direct", True)}
    report = evaluate(tmp_path, runs)
    report["scores"]["solo"]["first_repairs"]["fixed"] += 1
    with pytest.raises(ValueError):
        assess_runs(runs, report, ["签批"])


def test_regression_cost_is_unavailable_even_with_higher_usage(tmp_path):
    def degraded(prompt):
        return "{}" if LINES[4] in prompt else answer(prompt)

    runs = {"solo": frozen("solo", "direct", True)}
    runs["solo"]["meter"].update(attempts=25)
    stats = evaluate(tmp_path, runs, respond=degraded)["comparisons"]["arms"]["solo"]
    assert stats["stable_net_questions"] == -2
    assert stats["critical_fields_lost"] == 4
    assert stats["attempts_per_net_correct_question"] is None
    assert stats["inclusive_attempts_per_net_correct_question"] is None
