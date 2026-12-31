"""Run the native worker over the website's mocked HTTP transport."""

import json
from functools import partial

import pytest

from packages.evaluation.graders import Grader
from packages.loop_core import runner
from packages.optimizers.skillopt_decisions import CURRENT, REFLECT, field_score
from tests.integration.test_skillopt_rewrite import MODE
from tests.integration.test_web_skillopt import OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414


def test_soft_diagnostic_counts_only_terminal_values():
    for kind, expected, actual, score in [
        ("json", '{"a":[true,2],"x/#":3}', '{"a":[1,2],"x/#":3}', 2 / 3),
        ("json", '{"a":1}', "oops", 0),
        ("rules", '{"contains":["A","B"],"excludes":["C"]}', "AC", 1 / 3),
        ("exact", "yes", "no", 0),
        ("numeric", "3", "3.0", 1),
    ]:
        grader = Grader(kind=kind)
        passed = grader.passed_checks(actual, expected)
        hard = grader.grade(actual, expected)[0]
        assert field_score(grader, expected, passed, hard) == pytest.approx(score)


def simulate(site, monkeypatch, mode, limit=None, missing=False):
    _, _, models, execute = site
    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    key = "revise_suggestions" if mode == MODE else "edits"

    def item(text):
        if mode == MODE:
            return {"type": "clarify", "instruction": text}
        return {"op": "replace", "target": OLD, "content": text}

    def respond(model, system, user):
        if model == "target":
            assert CURRENT not in system
            n = int(user.split("-")[-1])
            # Alpha fixes B, beta hurts A, merged gamma fixes B but hurts A.
            ok = "alpha-rule" in system or (
                ("gamma-rule" in system) == ("-B-" in user) and "beta-rule" not in system
            )
            return json.dumps({"id": n, "check": ok})
        assert "validation-" not in user and "locked_test-" not in user
        if "Trajectories" in user:
            assert CURRENT in user and REFLECT in user and "SKILL_DEFECT" in user
            text = "alpha-rule" if "Failed Trajectories" in user else "beta-rule"
            return json.dumps({"patch": {key: [item(text)]}})
        if "Two pre-merged" in user:
            # Two identical new entries should require one actual extra trial.
            return json.dumps({key: [item("alpha-rule"), item("gamma-rule"), item("gamma-rule")]})
        if "0-based indices" in user:
            return json.dumps({"selected_indices": [1]})
        if "## Selected Revise Suggestions" in user:
            change = json.JSONDecoder().raw_decode(
                user.split("## Selected Revise Suggestions")[1].split("\n", 1)[1]
            )[0][0]["instruction"]
            if missing and "gamma-rule" in change and CURRENT not in user:
                return "{}"
            return json.dumps({"new_skill": change})
        raise AssertionError(user[:120])

    models.respond = respond
    opts = {} if limit is None else {"max_target_calls": limit}
    body = payload("skill", verify_suggestions=True, skill_update_mode=mode, **opts)
    body["grader"] = {"kind": "json"}
    for i, case in enumerate(body["test_cases"], 1):
        case["expected_answer"] = json.dumps({"id": i, "check": True})
    _, _, report = execute(body)
    return report["candidate_comparison"]["search"], models.requests


@pytest.mark.parametrize("mode", ["patch", MODE])
def test_current_evidence_reaches_actual_decisions(site, monkeypatch, mode):
    trace, requests = simulate(site, monkeypatch, mode)
    assert trace["selection"] == "skillopt.evaluate_gate:hard"
    step = trace["attempts"][0]
    assert step["decision"] == "accepted" and step["upstream_action"] == "accept_new_best"
    # Gate still allows the net gain despite one lost validation item.
    assert len(step["validation"]["regressed"]) == 1
    dev = next(b for b in trace["batches"] if b["partition"] == "train")
    assert dev["soft_scores"] == [1, 0.5, 0.5, 0.5] and dev["scores"] == [1, 0, 0, 0]
    check = step["verification"]
    assert check["pool_complete"] and len(check["pool_trials"]) == 1
    assert check["pool_trials"][0]["status"] == "measured"
    stages = [e["stage"] for e in step["decision_inputs"]]
    assert "lr_autonomous" in stages and "ranking" in stages
    assert ("rewrite" in stages) == (mode == MODE)
    decisions = []
    for req in requests:
        system, user = [m["content"] for m in req["messages"]]
        if CURRENT not in user or "Trajectories" in user or "Two pre-merged" in user:
            continue
        facts = json.loads(user.splitlines()[-1])
        assert "validation-" not in user and "locked_test-" not in user
        assert facts["current"]["failed"] == 3
        assert facts["current"]["examples"]["D2"]["failed_checks"] == ["/check"]
        assert set(facts["at_risk"]) == {"D1"}
        rows = facts["pool"]
        assert rows[-1]["source"] == "pool_trials"
        assert rows[-1]["development"]["fields"]["/check"] == {
            "fixed": ["D2", "D3", "D4"],
            "regressed": ["D1"],
        }
        if "## Selected Revise Suggestions" in user:
            assert [r["index"] for r in rows] == [1]
            [tested] = facts["tested_edits"]["items"]
            assert tested["index"] == 1 and tested["net"] == 2
            assert "+gamma-rule" in tested["diff"]
            assert "alpha-rule" not in tested["diff"]
            [effect] = step["combination_review"]["selected_trials"]["items"]
            assert effect["same_text"] and effect["draft_sha256"] == tested["draft_sha256"]
        else:
            assert "tested_edits" not in facts
            assert [r["index"] for r in rows] == [0, 1, 2]
            assert rows[0]["source"] == "trials" and rows[0]["development"]["regressed"] == []
        if "update-size controller" in system:
            assert "rollout_soft=0.625000" in user
        decisions.append(facts)
    assert len(decisions) == (3 if mode == MODE else 2)


def test_unmeasured_pool_entry_has_no_inherited_grade(site, monkeypatch):
    trace, _ = simulate(site, monkeypatch, MODE, missing=True)
    step = trace["attempts"][0]
    entry = step["verification"]["pool_evidence"][1]
    assert entry["status"] == "no_draft" and "development" not in entry
    outcome = step["combination_review"]["selected_trials"]
    assert outcome["new_losses"] is None
    assert outcome["items"][0]["status"] == "no_draft" and "preserved" not in outcome["items"][0]
    assert step["decision"] == "accepted"


def test_pool_budget_interruption_before_selection(site, monkeypatch):
    trace, requests = simulate(site, monkeypatch, "patch", limit=15)
    assert trace["interruption"]["kind"] == "budget_exhausted"
    assert not trace["training_complete"] and not trace["acceptance_eligible"]
    assert not trace["attempts"][0]["verification"]["pool_complete"]
    assert not any("update-size controller" in str(r) or "locked_test-" in str(r) for r in requests)


def test_historical_replay_and_unmeasured_branch():
    pytest.importorskip("skillopt")
    from packages.benchmark import skillopt_decision_review as review

    report = review.audit()
    assert report == json.loads((review.ARCHIVE / "summary.json").read_text())
    assert report["archived_matches"] == 847 and report["new_requests"] == 0
    assert report["archived_gate"] == "reject" and report["archived_retained"] == 1
    first, second = report["previews"]
    assert (first["current_failed"], second["current_failed"]) == (19, 12)
    assert second["counterexamples"] == ["D3", "D4", "D9", "D12", "D21", "D23"]
    assert second["raw_unresolved"]["fields"]["/复核"] == ["D3", "D17", "D21", "D23"]
    assert [len(r["needs_independent_tests"]) for r in (first, second)] == [6, 5]
    assert sum(r["raw_trials"] for r in (first, second)) == 27
    assert sum(r["accepted"] for r in report["historical_gates"].values()) == 45
    assert sum(r["with_field_loss"] for r in report["historical_gates"].values()) == 35
    assert report["diagnostics"]["first"]["V"]["fields_correct"] == 67
    assert report["diagnostics"]["candidate"]["V"]["fields_correct"] == 64


def test_next_decision_has_current_rollout_not_historical_count(site):
    from tests.integration.test_skillopt_probes import model_fixture

    _, _, models, execute = site
    model_fixture(models, "patch")
    _, _, report = execute(payload("skill", rounds=2, verify_suggestions=True, mixed_case_count=6))
    first, second = report["candidate_comparison"]["search"]["attempts"]
    assert first["working_development"]["failed"] == 3
    assert second["working_development"]["failed"] == 0
    controllers = [
        r["messages"][1]["content"]
        for r in models.requests
        if "update-size controller" in r["messages"][0]["content"]
    ]
    assert len(controllers) == 2
    assert "Historical rollouts only" in controllers[1] and "3/4 failed" in controllers[1]
    current = json.loads(controllers[1].splitlines()[-1])["current"]
    assert current["failed"] == 0 and current["step"] == 2 and current["total"] == 4
    assert current["rechecked_previous_changes"]["still_regressed"] == []
