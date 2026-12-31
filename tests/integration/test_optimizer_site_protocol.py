"""Business runs must not silently acquire the old three-search study protocol."""

import asyncio
import json

import pytest

from apps.api.app.models import Run
from packages.loop_core.runner import LoopRunner
from tests.integration.test_web_gepa import cohort_payload, payload
from tests.integration.test_web_gepa import web as web  # noqa: PLC0414


def single_job(selection="pareto"):
    body = payload(selection=selection, defer_locked=False)
    body["max_rounds"] = 1
    body["test_cases"] = [
        {
            "question": f"Record-{n}!",
            "expected_answer": f"{n:03}",
            "partition": "train" if n <= 3 else "validation" if n <= 7 else "locked_test",
            "family_id": f"source-{n}",
        }
        for n in range(1, 10)
    ]
    return body


@pytest.mark.parametrize("selection", ["pareto", "current_best"])
@pytest.mark.parametrize("regression", [False, True])
def test_single_gepa_separates_official_choice_from_delivery(web, selection, regression):
    pytest.importorskip("gepa")
    client, factory, models, execute = web
    body = single_job(selection)
    if regression:
        # The seed gets one validation case right that the better draft now gets wrong.
        body["test_cases"][3]["expected_answer"] = "4"
    ident, summary, report = execute(body)
    (candidate,) = report["candidate_comparison"]["candidates"]
    search = report["candidate_comparison"]["search"]
    assert search["upstream_best_index"] == 1
    assert search["upstream_best_candidate_id"] == candidate["candidate_id"]
    assert summary["validation_winner_id"] == candidate["candidate_id"]
    assert summary["validation_winner_score"] == (0.75 if regression else 1)
    assert summary["validation_risk_passed"] is (not regression)
    assert summary["locked_partition_role"] == "one_shot_acceptance_gate"
    assert summary["locked_test_passed"] is True
    assert summary["recommendation"] == ("keep_baseline" if regression else "use_candidate")
    assert report["recommended_candidate_id"] == (None if regression else candidate["candidate_id"])
    assert summary["best_score"] == (0.25 if regression else 1)
    with factory() as db:
        config = db.get(Run, ident).run_config
        assert config["dataset_split"]["strategy"] == "explicit_family_v1"
        assert "frozen_search" not in config
    assert client.get(f"/api/runs/{ident}/config").json()["hidden_locked_cases"] == 2
    assert all(
        f"Record-{n}!" not in str(req)
        for req in models.requests
        if req["model"] == "optimizer"
        for n in range(4, 10)
    )
    assert not any(f"Record-{n}!" in str(models.requests[:-4]) for n in (8, 9))
    assert [req["messages"][-1]["content"] for req in models.requests[-4:]] == [
        "Record-8!",
        "Record-9!",
        "Record-8!",
        "Record-9!",
    ]


def test_no_winning_gepa_candidate_keeps_single_run_holdout_closed(web):
    pytest.importorskip("gepa")
    _, _, models, execute = web
    models.proposal = "Return integer as is."
    _, summary, _ = execute(single_job())
    assert summary["validation_winner_id"] is None
    assert summary["validation_risk_passed"] is None
    assert summary["locked_test_passed"] is None
    assert summary["recommendation"] == "keep_baseline"
    assert all(f"Record-{n}!" not in str(models.requests) for n in (8, 9))


def test_gepa_delivery_sees_partial_loss_even_when_both_answers_failed(web):
    pytest.importorskip("gepa")
    _, _, _, execute = web
    body = single_job()
    body["grader"] = {"kind": "rules"}
    for row in body["test_cases"]:
        row["expected_answer"] = json.dumps({"contains": [row["expected_answer"]]})
    # 9 and 009 are both missing X. Only the original passed the length check.
    body["test_cases"][-1]["expected_answer"] = '{"contains":["X"],"max_length":1}'
    _, summary, report = execute(body)
    assert summary["validation_winner_id"] and summary["validation_risk_passed"]
    assert summary["locked_test_candidate_score"] == 0.5
    assert summary["locked_test_baseline_score"] == 0
    assert summary["locked_test_passed"] is False
    assert "1 题丢失" in str(summary["locked_test_regression_violations"])
    assert not report["recommended_candidate_id"]


def test_deferred_study_still_requires_separate_budget(web):
    client, factory, models, _ = web
    body = cohort_payload("B", (4, 2, 2))
    del body["optimizer"]["acceptance_budget"]
    assert "预算" in client.post("/api/optimization/run", json=body).json()["error"]
    with factory() as db:
        assert not db.query(Run).count() and not models.requests


@pytest.mark.parametrize("historical", [False, True])
def test_deferred_manifest_cannot_be_reopened_as_single_run(web, historical):
    client, factory, models, _ = web
    body = cohort_payload("B", (4, 2, 2))
    ident = client.post("/api/optimization/run", json=body).json()["run_id"]
    with factory() as db:
        run = db.get(Run, ident)
        if historical:
            run.task.config_snapshot = {"explicit_partitions": True}
        run.run_config = {**run.run_config, "optimizer": {"engine": "legacy"}}
        db.commit()
    with pytest.raises(ValueError, match="验收方式"):
        asyncio.run(LoopRunner(factory).execute(ident))
    assert models.requests == []


def test_partitioned_legacy_still_runs_by_itself(web):
    _, _, _, execute = web
    body = single_job()
    body["optimizer"] = {"engine": "legacy", "max_target_calls": 180, "max_optimizer_calls": 10}
    _, summary, report = execute(body)
    assert summary["optimizer_engine"] == "legacy"
    assert summary["locked_test_passed"] and report["recommended_candidate_id"]
    assert "validation_risk_passed" not in summary


def test_auto_split_detects_renamed_cross_partition_copy_before_enqueue(web):
    client, factory, models, _ = web
    body = payload(defer_locked=False)
    body["split_seed"] = 0
    body["test_cases"] = [
        {
            "question": json.dumps({"id": n, "prompt": "read", "input": {"x": 1 if n == 5 else n}}),
            "expected_answer": "yes",
        }
        for n in range(1, 7)
    ]
    assert "分区" in client.post("/api/optimization/run", json=body).json()["error"]
    with factory() as db:
        assert not db.query(Run).count() and not models.requests
