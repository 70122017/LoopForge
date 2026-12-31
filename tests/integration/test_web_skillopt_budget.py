"""Reproduce the site's last-response budget bugs with the pinned offline worker."""

import pytest

from apps.api.app.models import Execution, Run
from packages.optimizers import skillopt_runtime
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job, replies

pytestmark = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


@pytest.mark.parametrize(
    "cap,requests,passed",
    [
        (560, 80, None),  # Training fits exactly, no budget to open the holdout.
        (579, 83, None),  # Interrupted while scoring the winner.
        (582, 84, None),  # Final answer alone exceeds the remaining budget.
        (588, 84, True),  # Final answer spends the last token.
    ],
)
def test_charge_before_using_locked_response(site, cap, requests, passed):
    _, factory, models, execute = site
    models.respond = replies()
    job = business_job()
    job["max_tokens"] = cap
    ident, summary, report = execute(job)
    # Each simulated HTTP response reports 5 input + 2 output tokens. It can
    # exceed the requested output cap, just like unknown prompt overhead.
    assert len(models.requests) == requests
    assert all(0 < req["max_tokens"] <= cap - i * 7 for i, req in enumerate(models.requests))
    assert summary["validation_winner_id"]
    assert summary["locked_test_passed"] is passed
    assert summary["locked_test_regression_violations"] == []
    assert report["candidate_comparison"]["search"]["training_complete"]
    usage = report["resource_consumption"]
    assert usage["budget"]["max_tokens"] == cap
    assert usage["budget"]["tokens_used"] == usage["total_tokens"] == requests * 7
    assert usage["budget"]["token_overrun"] == max(0, requests * 7 - cap)
    assert usage["target_model_tokens"] == usage["target_calls"] * 7
    assert usage["optimizer_and_judge_tokens"] == usage["optimizer_calls"] * 7
    with factory() as db:
        assert db.get(Run, ident).tokens_consumed == requests * 7
        assert db.query(Execution).filter_by(run_id=ident).count() == usage["target_calls"]
    if passed:
        assert summary["recommendation"] == "use_candidate"
        assert report["recommended_candidate_id"] == summary["validation_winner_id"]
        assert summary["locked_test_incomplete_reason"] is None
    else:
        assert summary["recommendation"] == "keep_baseline"
        assert report["recommended_content"] is None
        assert report["recommended_candidate_id"] is None
        assert summary["locked_test_candidate_score"] is None
        assert summary["locked_test_incomplete_reason"] == "budget_exhausted:max_tokens"
        assert report["stop_reason_detail"] == summary["locked_test_incomplete_reason"]
        if requests * 7 > cap:
            assert usage["budget"]["exhaustion_reason"] == "max_tokens"


def test_overdrawn_reflection_does_not_reach_official_optimizer(site):
    _, _, models, execute = site
    models.respond = replies()
    job = business_job()
    job["max_tokens"] = 50  # 3 validation + 4 development answers leave just 1 token.
    _, summary, report = execute(job)
    assert len(models.requests) == 8
    assert models.requests[-1]["model"] == "optimizer"
    assert models.requests[-1]["max_tokens"] == 1
    assert report["resource_consumption"]["total_tokens"] == 56
    assert report["stop_reason_detail"] == "budget_exhausted:max_tokens"
    search = report["candidate_comparison"]["search"]
    assert not search["training_complete"] and not search["acceptance_eligible"]
    assert summary["locked_test_passed"] is None
    assert report["recommended_content"] is None
    assert "locked_test-ID" not in str(models.requests)
