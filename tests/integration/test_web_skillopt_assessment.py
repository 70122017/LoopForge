"""Site reports use only the responses paid for by the existing one-shot gate."""

import json

import pytest

from apps.api.app.models import ArtifactVersion
from packages.evaluation.comparison import fingerprint
from packages.optimizers import skillopt_runtime
from packages.optimizers.skillopt_site_report import site_assessment
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job, replies

pytestmark = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


def test_report_pairs_only_frozen_winner_and_original(site):
    _, factory, models, execute = site
    job = business_job()
    models.respond = replies()
    _, summary, report = execute(job)
    comparison = report["candidate_comparison"]
    search, assessment = comparison["search"], comparison["assessment"]
    assert len(models.requests) == 84
    assert assessment["research"]["training_cost"]["total_tokens"] == 80 * 7
    assert assessment["coverage"]["status"] == "partial"
    assert assessment["coverage"]["stability_measured"] is False
    assert assessment["coverage"]["questions"] == 2
    assert assessment["coverage"]["repeats"] == 1
    differences = assessment["research"]["final_minus"]
    assert differences["original"]["net"] == differences["original"]["fixed"] == 2
    assert differences["original"]["harmed"] == 0
    assert differences["first"] is None and differences["second"] is None
    tracks = assessment["trajectory"]
    assert tracks["best"]["after_second"] is None
    assert tracks["working"]["continuous"] is None
    first, second, third, last = tracks["rounds"]
    assert first["update_kind"] == "placeholder"
    assert first["attribution"]["status"] == "unmeasured"
    assert first["parent_origin"] == "initial_skill"
    assert first["proposal_version_id"] == search["attempts"][0]["version_id"]
    assert first["slow_attribution"] is None
    assert last["slow_attribution"]["status"] == "unmeasured"
    assert second["update_kind"] == third["update_kind"] == last["update_kind"] == "slow_update"
    assert first["ordinary"] == first["best"] == second["best"] == third["best"]
    assert first["best_score"] is None and second["working_score"] is None
    assert last["working"] == last["best"] == fingerprint(report["recommended_content"])
    assert last["ordinary"] == third["working"] != last["best"]
    assert assessment["selection"]["first_origin"] == "step_0001"
    assert assessment["delivery"]["candidate_id"] == summary["validation_winner_id"]
    assert assessment["delivery"]["decision"] == "use_candidate"
    assert assessment["delivery"]["version_id"] == search["upstream"]["best_version_id"]
    with factory() as db:
        for index, row in enumerate(tracks["rounds"]):
            if index < 3:
                assert (
                    row["working_version_id"] == search["attempts"][index + 1]["parent_version_id"]
                )
            for role in ("ordinary", "best", "working"):
                version = db.get(ArtifactVersion, row[role + "_version_id"])
                assert row[role] == fingerprint(version.content)


def test_unchanged_working_placeholder_does_not_inherit_winner_score(site):
    _, _, models, execute = site
    models.respond = replies(empty_slow=True)
    _, _, report = execute(business_job())
    assessment = report["candidate_comparison"]["assessment"]
    tracks = assessment["trajectory"]
    assert "update_kind" not in tracks["rounds"][-1]
    for step in tracks["rounds"]:
        assert step["slow_update"] is None
        assert step["best_origin"] == "step_0001"
        assert step["working_origin"] == "slow_update_placeholder_epoch_01"
        assert step["working_score"] is None
        assert step["best_score"] is not None
    assert tracks["best"]["after_second"] == 0
    assert tracks["best"]["continuous"] is False
    assert tracks["working"]["after_second"] is None
    assert assessment["delivery"]["version_id"] == tracks["rounds"][-1]["best_version_id"]


def test_same_body_reuses_evidence_without_losing_distinct_versions(site):
    _, _, models, execute = site
    respond = replies()

    def same_guidance(model, system, user):
        if model == "target" and "persistent-guidance" in system:
            return f"{int(user.split('-')[-1]):03}"
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": "persistent-guidance"})
        if "Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = same_guidance
    _, _, report = execute(business_job())
    search = report["candidate_comparison"]["search"]
    assessment = report["candidate_comparison"]["assessment"]
    assert "cached_validation_batch" in search["slow_updates"][2]
    assert assessment["selection"]["first_origin"] == search["upstream"]["best_origin"]
    assert assessment["selection"]["first_round"] == search["upstream"]["best"]
    _, *slow = assessment["trajectory"]["rounds"]
    assert len({s["working_version_id"] for s in slow}) == 3
    assert len({s["working"] for s in slow}) == 1
    # The placeholder changed the bytes. Its missing answer cannot be filled
    # by the seed, even though the slow document is the eventual winner.
    assert slow[0]["ordinary_origin"] == "slow_update_placeholder_epoch_01"
    assert slow[0]["ordinary"] != assessment["selection"]["snapshots"]["original"]
    assert slow[0]["slow_attribution"] == {"status": "unmeasured", "missing": ["parent"]}
    assert slow[1]["slow_attribution"] == slow[2]["slow_attribution"] == {"status": "same_body"}
    assert slow[0]["working_score"] is not None
    assert slow[0]["working_score"] == slow[-1]["best_score"]
    assert slow[-1]["best"] == slow[-1]["working"]
    assert assessment["trajectory"]["working"]["after_second"] == 0
    assert sum("locked_test-ID" in str(r) for r in models.requests) == 4
    # A same-body sibling must not be mistaken for the actual parent.
    search["attempts"][3]["parent_origin"] = slow[0]["working_origin"]
    with pytest.raises(ValueError, match="来源不匹配"):
        site_assessment(search, None, 2, {}, None, "keep_baseline")


@pytest.mark.parametrize("reason", ["interrupted", "no_admission", "incomplete_acceptance"])
def test_unavailable_acceptance_is_not_a_zero_or_regression(site, reason):
    _, _, models, execute = site
    job = business_job()
    models.respond = replies()
    if reason == "interrupted":
        job["optimizer"].update(max_target_calls=10)
    elif reason == "no_admission":
        respond = replies(empty_slow=True)

        def no_edits(model, system, user):
            if "Trajectories" in user:
                return json.dumps({"patch": {"edits": []}})
            return respond(model, system, user)

        models.respond = no_edits
    else:
        job["max_tokens"] = 579  # Interrupted after two original answers and one candidate answer.

    _, summary, report = execute(job)
    assessment = report["candidate_comparison"]["assessment"]
    assert assessment["coverage"]["status"] == "unmeasured"
    assert assessment["coverage"]["reason"] == reason
    assert assessment["research"]["final_minus"]["original"] is None
    assert assessment["trajectory"]["best"]["after_second"] is None
    assert all(s["best_score"] is None for s in assessment["trajectory"]["rounds"])
    assert assessment["delivery"]["locked_test_passed"] is None
    assert assessment["delivery"]["body_sha"] == fingerprint(job["prompt_content"])
    assert assessment["delivery"]["decision"] == summary["recommendation"] == "keep_baseline"
    assert sum("locked_test-ID" in str(r) for r in models.requests) == (
        3 if reason == "incomplete_acceptance" else 0
    )


def test_nested_field_loss_blocks_delivery_even_with_a_positive_net(site):
    _, _, models, execute = site
    job = business_job()
    job["grader"] = {"kind": "json"}
    for case in job["test_cases"]:
        value = case["expected_answer"]
        case["expected_answer"] = json.dumps(
            {"other": value} if value == "009" else {"ticket": {"id": value}, "ready": True}
        )
    respond = replies()

    def answer(model, system, user):
        value = respond(model, system, user)
        if model != "target":
            return value
        if user.startswith("locked_test-"):
            new = "slow-rule-3" in system
            if user.endswith("-9"):
                return json.dumps({"other": value})
            return json.dumps({"ticket": {"id": "wrong" if new else "008"}, "ready": new})
        return json.dumps({"ticket": {"id": value}, "ready": True})

    models.respond = answer
    _, summary, report = execute(job)
    comparison = report["candidate_comparison"]
    assessment = comparison["assessment"]
    delta = assessment["research"]["final_minus"]["original"]
    assert delta["net"] == 1 and delta["harmed"] == 0
    assert len(delta["critical_losses"]) == 1
    assert "/ticket/id" in delta["critical_losses"][0]["fields"]
    assert "no_critical_loss" in assessment["delivery_risk"]["blockers"]
    assert summary["validation_winner_id"] == assessment["selection"]["validation_winner_id"]
    assert (
        assessment["selection"]["final_origin"] == comparison["search"]["upstream"]["best_origin"]
    )
    assert assessment["delivery"]["locked_test_passed"] is False
    assert assessment["delivery"]["candidate_id"] is None
    assert assessment["delivery"]["decision"] == "keep_baseline"
    assert assessment["delivery"]["body_sha"] == fingerprint(job["prompt_content"])
    assert report["recommended_content"] is None


def test_missing_answer_is_not_an_ordinary_incorrect_answer(site):
    _, _, models, execute = site
    respond = replies()

    def fail_last(model, system, user):
        if user.startswith("locked_test-") and user.endswith("-9") and "slow-rule-3" in system:
            raise RuntimeError("simulated unavailable answer")
        return respond(model, system, user)

    models.respond = fail_last
    _, summary, report = execute(business_job())
    assessment = report["candidate_comparison"]["assessment"]
    assert summary["locked_test_passed"] is False  # Existing gate rejects failed delivery.
    assert summary["locked_test_incomplete_reason"] == "incomplete_acceptance"
    assert assessment["delivery"]["decision"] == "keep_baseline"
    assert assessment["coverage"]["reason"] == "incomplete_acceptance"
    assert assessment["coverage"]["paired_trials"] is None
    assert assessment["research"]["final_minus"]["original"] is None
    assert assessment["research"]["trials"] == []


def test_accepted_working_repair_without_new_best_is_not_no_admission(site):
    _, _, models, execute = site
    respond = replies()

    def improve_only_against_slow(model, system, user):
        if model == "target":
            good = "-A-" in user and ("slow-rule-" not in system or "edit-" in system)
            return f"{int(user.split('-')[-1]):03}" if good else "wrong"
        if "Trajectories" in user and "slow-rule-1" not in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = improve_only_against_slow
    _, summary, report = execute(business_job())
    assessment = report["candidate_comparison"]["assessment"]
    third = assessment["trajectory"]["rounds"][2]
    assert third["ordinary_origin"] == assessment["selection"]["first_origin"] == "step_0003"
    assert third["best_origin"] == assessment["selection"]["final_origin"] == "initial_skill"
    assert assessment["coverage"]["reason"] == "original_retained"
    assert assessment["research"]["final_minus"]["original"] is None
    assert summary["validation_winner_id"] is None
    assert "locked_test-ID" not in str(models.requests)
