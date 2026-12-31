"""Real native SkillOpt worker, local deterministic model transport, no network."""

import json
from functools import partial

import pytest
from pydantic import ValidationError

from packages.evaluation.graders import Grader
from packages.loop_core import runner
from packages.optimizers import OptimizerPlan
from packages.optimizers.skillopt_probes import Question, delta
from tests.integration.test_skillopt_rewrite import MODE
from tests.integration.test_web_skillopt import BAD, NEW, OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414


def model_fixture(models, mode):
    rewrite = mode == MODE
    key = "revise_suggestions" if rewrite else "edits"

    def proposal(text):
        if rewrite:
            return {"type": "clarify", "instruction": text}
        return {"op": "replace", "target": OLD, "content": text}

    def respond(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            ok = NEW in system or (BAD not in system and "-A-" in user)
            return f"{n:03}" if ok else str(n)
        assert "validation-" not in user and "locked_test-" not in user
        if "Generate mixed development" in system:
            assert len(json.loads(user)["examples"]) == 4
            return json.dumps(
                {
                    "cases": [
                        {"sources": [1, 2], "question": question, "expected_answer": answer}
                        for question, answer in [
                            ("mix-B-10", "010"),
                            ("mix-B-11", "bad-label"),
                            ("Mix-B-10 ", "010"),
                            ("train-ID-width-A-1", "001"),
                            ("validation-ID-width-A-5", "005"),
                            ("locked_test-ID-width-A-8", "008"),
                        ]
                    ]
                }
            )
        if "Independently solve" in system:
            assert "bad-label" not in user
            assert len(json.loads(user)["questions"]) == 2
            return json.dumps({"answers": [{"id": 1, "answer": "010"}, {"id": 2, "answer": "011"}]})
        if "Trajectories" in user:
            items = [proposal(NEW)] if "Failed Trajectories" in user else [proposal(BAD)]
            return json.dumps({"patch": {key: items}})
        if "Two pre-merged" in user:
            table = json.loads(user.splitlines()[-1])
            scope = json.loads(user.splitlines()[-2])
            assert scope["scope"] == "all"
            assert scope["development"]["never_fixed"] == {"whole": [], "fields": {}}
            assert set(scope["mixed_provisional"]["examples"]) == {"M1"}
            assert "mix-B" not in str(scope["development"])
            assert len(table) == 2
            assert sorted(r["development"]["net"] for r in table) == [-1, 3]
            chosen = max(table, key=lambda r: r["development"]["net"])
            assert chosen["mixed_provisional"]["fixed"] == 1
            assert chosen["development"]["changes"]["fixed"] == ["D2", "D3", "D4"]
            return json.dumps({key: [chosen["proposal"]]})
        if "## Selected Revise Suggestions" in user:
            draft = user.split("## Current Skill\n", 1)[1].split("\n\n## Selected", 1)[0]
            item = json.JSONDecoder().raw_decode(
                user.split("## Selected Revise Suggestions")[1].split("\n", 1)[1]
            )[0][0]
            return json.dumps({"new_skill": draft.replace(OLD, item["instruction"])})
        raise AssertionError(user[:80])

    models.respond = respond


@pytest.mark.parametrize("mode", ["patch", MODE])
def test_trials_evidence_and_frozen_mix(site, monkeypatch, mode):
    _, _, models, execute = site
    if mode == MODE:
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    model_fixture(models, mode)
    _, summary, report = execute(
        payload("skill", verify_suggestions=True, mixed_case_count=6, skill_update_mode=mode)
    )
    trace = report["candidate_comparison"]["search"]
    assert summary["locked_test_passed"] and NEW in report["recommended_content"]
    source = trace["proposal_verification"]
    assert source["rejections"] == {"duplicate": 4, "disagreement_or_abstention": 1}
    assert [c["id"] for c in source["mixed_cases"]] == ["M1"]
    step = trace["attempts"][0]
    assert step["decision"] == "accepted"
    check = step["verification"]
    assert check["complete"] and len(check["trials"]) == 2
    assert check["merged"]["development"]["fixed"] == ["D2", "D3", "D4"]
    assert check["merged"]["mixed_provisional"]["fixed"] == ["M1"]
    assert sorted(t["development"]["net"] for t in check["trials"]) == [-1, 3]
    assert len(trace["batches"]) == 4
    counts = report["resource_consumption"]["budget"]["calls"]
    assert counts["target"] == 18 + 2 * 4 + 4
    assert counts["skillopt_probe_mix"] == counts["skillopt_probe_check"] == 1
    assert counts.get("skillopt_probe_rewrite", 0) == (2 if mode == MODE else 0)
    assert counts.get("skillopt_rewrite", 0) == (1 if mode == MODE else 0)
    assert sum(r["messages"][1]["content"] == "mix-B-10" for r in models.requests) == 4


def test_probes_exhausted_before_merge(site):
    _, _, models, execute = site
    model_fixture(models, "patch")
    _, _, report = execute(payload("skill", verify_suggestions=True, max_target_calls=12))
    trace = report["candidate_comparison"]["search"]
    assert not trace["training_complete"] and not trace["acceptance_eligible"]
    assert trace["interruption"]["kind"] == "budget_exhausted"
    assert not trace["attempts"][0]["verification"]["complete"]
    assert not any("locked_test-" in str(r) or "Two pre-merged" in str(r) for r in models.requests)


def test_no_assumed_grades_or_unsupported_engines():
    for config in [
        {"engine": "gepa", "verify_suggestions": True},
        {"engine": "skillopt", "mixed_case_count": 4},
    ]:
        with pytest.raises(ValidationError):
            OptimizerPlan(**config)
    changes = delta(
        Grader(kind="json"),
        [Question("D1", "x", '{"a":1,"b":2}')],
        ['{"a":1,"b":0}'],
        ['{"a":0,"b":2}'],
    )
    assert changes["net"] == 0 and changes["lost_checks"] == [["D1", "/a"]]
    assert changes["restored_checks"] == [["D1", "/b"]]


def test_two_steps_share_questions_and_follow_the_accepted_parent(site):
    _, _, models, execute = site
    model_fixture(models, "patch")
    _, _, report = execute(payload("skill", rounds=2, verify_suggestions=True, mixed_case_count=6))
    trace = report["candidate_comparison"]["search"]
    first, second = trace["attempts"]
    assert first["verification"]["sent_to"] == ["merge"]
    assert second["parent_candidate_id"] == first["candidate_id"]
    assert first["verification"]["parent_mixed_answers"] == ["10"]
    assert second["verification"]["parent_mixed_answers"] == ["010"]
    assert second["verification"]["trials"][0]["status"] == "unchanged"
    assert [r["stage"] for r in trace["proposal_verification"]["calls"]] == ["mix", "check"]


def test_single_batch_uses_ranking_without_synthesizing_merge(site):
    _, _, models, execute = site
    model_fixture(models, "patch")
    base = models.respond

    def respond(model, system, user):
        if model == "optimizer":
            if "Failed Trajectories" in user:
                edits = [{"op": "replace", "target": OLD, "content": t} for t in (BAD, NEW)]
                return json.dumps({"patch": {"edits": edits}})
            if "Successful Trajectories" in user:
                return json.dumps({"patch": {"edits": []}})
            if "0-based indices" in user:
                table = json.loads(user.splitlines()[-1])
                assert [r["development"]["net"] for r in table] == [-1, 3]
                assert json.loads(user.splitlines()[-2])["distinct_tested_changes"] == 2
                assert table[0]["development"]["changes"]["regressed"] == ["D1"]
                return json.dumps({"selected_indices": [1]})
        return base(model, system, user)

    models.respond = respond
    _, summary, report = execute(payload("skill", verify_suggestions=True))
    assert summary["locked_test_passed"]
    step = report["candidate_comparison"]["search"]["attempts"][0]
    assert step["verification"]["sent_to"] == ["ranking"]
    assert step["ranking"]["selected_indices"] == [1]
    assert "mixed_provisional" not in step["verification"]["merged"]


def test_merge_can_still_lose_and_official_gate_decides(site):
    _, _, models, execute = site
    model_fixture(models, MODE)
    base = models.respond

    def respond(model, system, user):
        if model == "optimizer" and "Two pre-merged" in user:
            # Ignore the evidence deliberately: a stronger probe must not become a parent.
            return json.dumps({"revise_suggestions": [{"type": "clarify", "instruction": BAD}]})
        return base(model, system, user)

    models.respond = respond
    _, _, report = execute(
        payload("skill", verify_suggestions=True, mixed_case_count=6, skill_update_mode=MODE)
    )
    step = report["candidate_comparison"]["search"]["attempts"][0]
    assert step["verification"]["merged"]["development"]["net"] == -1
    assert step["decision"] != "accepted" and not step["upstream_action"].startswith("accept")
    assert not any("locked_test-" in str(r) for r in models.requests)


def test_same_side_merge_does_not_receive_other_side_suggestions(site, monkeypatch):
    _, _, models, execute = site
    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, minibatch_size=2))
    model_fixture(models, "patch")
    base = models.respond

    def respond(model, system, user):
        if model == "optimizer" and "## Patches to merge" in user:
            table = json.loads(user.splitlines()[-1])
            assert [entry["proposal"]["content"] for entry in table] == [NEW]
            return json.dumps({"edits": [table[0]["proposal"]]})
        return base(model, system, user)

    models.respond = respond
    _, _, report = execute(payload("skill", verify_suggestions=True, mixed_case_count=6))
    step = report["candidate_comparison"]["search"]["attempts"][0]
    check = step["verification"]
    assert check["proposed"] == 2 and check["sent_to"] == ["merge", "merge"]
    assert step["decision"] == "accepted"
    first_merge = next(r for r in models.requests if "## Patches to merge" in str(r))
    assert BAD not in first_merge["messages"][1]["content"]


def test_failed_trial_rewrite_has_no_fake_score(site):
    _, _, models, execute = site
    model_fixture(models, MODE)
    base = models.respond

    def respond(model, system, user):
        if model == "optimizer" and "## Selected Revise Suggestions" in user and BAD in user:
            return json.dumps({"new_skill": 42})
        if model == "optimizer" and "Two pre-merged" in user:
            table = json.loads(user.splitlines()[-1])
            (missing,) = [r for r in table if r["status"] == "no_draft"]
            assert "development" not in missing
            assert json.loads(user.splitlines()[-2])["unmeasured"] == [missing["trial"]]
            return json.dumps({"revise_suggestions": [{"type": "clarify", "instruction": NEW}]})
        return base(model, system, user)

    models.respond = respond
    _, _, report = execute(payload("skill", verify_suggestions=True, skill_update_mode=MODE))
    step = report["candidate_comparison"]["search"]["attempts"][0]
    assert {r["status"] for r in step["verification"]["trials"]} == {"measured", "no_draft"}
    assert step["decision"] == "accepted"
