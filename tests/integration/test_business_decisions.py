"""Offline reviews use the deployed routes and a real evaluation worker."""

import asyncio
import json

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from packages.loop_core.runner import LoopRunner
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_access import team as team_fixture
from tests.integration.test_evaluation_auto import RUN
from tests.integration.test_iteration_partitions import URL, confirm
from tests.integration.test_iteration_partitions import example as example_fixture
from tests.integration.test_iteration_partitions import fake as fake_fixture
from tests.integration.test_iteration_partitions import site as site_fixture

site, fake, example, team = site_fixture, fake_fixture, example_fixture, team_fixture
FIXED = "/api/evaluations/reviews/1"
ITERATION = "/api/runs/2/iteration/reviews"
REPORT = "/api/runs/2/report"


def vote(data, choice="adopt", reason="验收意见"):
    return {
        "binding": data["binding"],
        "revision": len(data["history"]),
        "decision": choice,
        "reason": reason,
    }


def test_three_versions_only_text_has_approval(example):
    client, _, *_ = example
    original = client.get(RUN + "/export").content
    response = client.post(FIXED, json={})
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data["versions"]) == 2
    assert data["before"] == "V1" and data["after"] == "V2"
    assert data["versions"][0] == "不应进入优化器" and "预约办理" in data["versions"][1]
    assert data["metrics"]["comparable"] == 3
    for before, after in [("V0", "V1"), ("V1", "V0"), ("V1", "V1"), ("V2", "V1")]:
        assert (
            client.post(FIXED, json=dict(vote(data), before=before, after=after)).status_code == 422
        )
    decision = dict(vote(data, "hold"), before="V1", after="V2")
    assert client.post(FIXED, json=decision).status_code == 200
    assert client.post(FIXED, json=decision).status_code == 409
    snapshot = client.post(FIXED + "/export", json={}).json()
    assert snapshot["approval"] == {
        "revision": 1,
        "decision": "hold",
        "before": "V1",
        "after": "V2",
    }
    assert snapshot["decisions"][0]["binding"] == data["binding"]
    assert client.get(RUN + "/export").content == original
    assert (
        client.get(RUN).json()["assessments"]["review_snapshot"]["approval"] == snapshot["approval"]
    )


def complete(example):
    client, factory, data, _, submitted, _ = example
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    assert client.post(ITERATION, json={}).status_code == 409
    asyncio.run(LoopRunner(factory).execute(submitted[0]))
    response = client.post(ITERATION, json={})
    assert response.status_code == 200, response.text
    return response.json()


def test_iteration_after_freeze(example, team, monkeypatch):
    client, factory, _, _, _, questions = example
    _, reviewer, _ = team
    data = complete(example)
    requests = list(questions)
    report = client.get(REPORT).json()
    evidence = data["evidence"]
    assert evidence["source_run_id"] == 1 and evidence["source_variant"] == "V2"
    assert evidence["acceptance_complete"] and evidence["acceptance_passed"]
    assert evidence["candidate_id"] == json.loads(report["summary"])["validation_winner_id"]
    assert evidence["risk"] == report["candidate_comparison"]["business_risk"]
    assert data["versions"][1] == report["recommended_content"]
    assert data["seal"] == report["candidate_comparison"]["review_seal"]
    assert client.post(ITERATION, json=vote(client.post(FIXED, json={}).json())).status_code == 409
    assert client.post(ITERATION, json=dict(vote(data), candidate_id=42)).status_code == 422
    assert reviewer.post(ITERATION, json={}).status_code == 404
    for role in ("editor", "viewer"):
        assert grant(client, role).status_code == 200
        assert not reviewer.get(REPORT).json()["can_review_iteration"]
        assert reviewer.post(ITERATION, json=vote(data)).status_code == 403
    assert grant(client, "reviewer").status_code == 200
    assert reviewer.get(REPORT).json()["can_review_iteration"]
    token = "approval-test-token"
    monkeypatch.setenv(
        "LOOPFORGE_EVAL_REVIEWERS", json.dumps({"member": {"token": token, "projects": [1]}})
    )
    assert reviewer.post(ITERATION, json={}).status_code == 403
    assert client.post(ITERATION, json={"token": token}).status_code == 403
    decision = dict(vote(data), token=token)
    for reason in [" ", token]:
        assert reviewer.post(ITERATION, json=dict(decision, reason=reason)).status_code == 422
    saved = reviewer.post(ITERATION, json=decision)
    assert saved.status_code == 200 and token not in saved.text
    assert saved.json()["history"][0]["reviewer"] == "member"
    assert reviewer.post(ITERATION, json=decision).status_code == 409
    read = reviewer.post(ITERATION, json={"token": token})
    assert read.json() == saved.json()
    assert client.get(REPORT).json() == report
    for rid in (1, 2):
        assert client.delete(f"/api/runs/{rid}").status_code == 409
    assert requests == questions
    with factory() as db:
        current = db.query(m.IterationDecision).one()
        assert (
            current.evidence == evidence and current.plan_id == db.query(m.EvaluationPlan).one().id
        )
        current.evidence = {**current.evidence, "candidate_id": -1}
        db.commit()
    assert reviewer.post(ITERATION, json={"token": token}).status_code == 409


@pytest.mark.parametrize(
    "damage", ["text", "winner", "source", "risk", "execution", "seal", "legacy"]
)
def test_iteration_changed_evidence(example, damage):
    client, factory, *_ = example
    data = complete(example)
    with factory() as db:
        report = db.query(m.Report).filter_by(run_id=2).one()
        run = db.get(m.Run, 2)
        if damage == "text":
            db.get(m.ArtifactVersion, data["evidence"]["candidate_version_id"]).content += "改"
        elif damage == "winner":
            report.summary = json.dumps(
                dict(json.loads(report.summary), validation_winner_id=99999)
            )
        elif damage == "source":
            db.query(m.EvaluationPlan).one().result_sha = "1" * 64
        elif damage == "risk":
            report.candidate_comparison = {
                **report.candidate_comparison,
                "business_risk": {"status": "unmeasured"},
            }
        elif damage == "execution":
            case_id = run.run_config["dataset_split"]["locked_test_ids"][0]
            db.query(m.Execution).filter_by(run_id=2, test_case_id=case_id).first().answer = "改"
        else:
            remove = {"review_seal", "business_risk"} if damage == "legacy" else {"review_seal"}
            report.candidate_comparison = {
                k: v for k, v in report.candidate_comparison.items() if k not in remove
            }
        db.commit()
    if damage == "legacy":
        assert client.get(REPORT).status_code == 200
        assert "can_review_iteration" not in client.get(REPORT).json()
    else:
        assert client.get(REPORT).status_code == 409
    assert client.post(ITERATION, json={}).status_code == 409
    assert client.post(ITERATION, json=vote(data)).status_code == 409
    with factory() as db:
        assert not db.query(m.IterationDecision).all()


def test_incomplete_acceptance_only_allows_hold_or_keep(example, monkeypatch):
    client, _, _, locked, *_ = example
    original = text.send

    def fail_one(api, payload):
        response = original(api, payload)
        if payload["messages"][-1]["content"].startswith(locked[0]["prompt"]):
            response["choices"][0]["finish_reason"] = "length"
        return response

    monkeypatch.setattr(text, "send", fail_one)
    data = complete(example)
    assert not data["evidence"]["acceptance_complete"]
    assert data["evidence"]["acceptance_passed"] is None
    assert client.post(ITERATION, json=vote(data)).status_code == 409
    assert client.post(ITERATION, json=vote(data, "hold")).status_code == 200


def test_original_retained_still_has_a_report(example, monkeypatch):
    client, factory, data, _, submitted, _ = example
    original = text.send
    version = client.post(FIXED, json={}).json()["versions"][1]

    def do_not_change(api, payload):
        response = original(api, payload)
        message = response["choices"][0]["message"]
        if message["content"].startswith("```"):
            message["content"] = "```\n" + version + "\n```"
        return response

    monkeypatch.setattr(text, "send", do_not_change)
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    asyncio.run(LoopRunner(factory).execute(submitted[0]))
    report = client.get(REPORT)
    assert report.status_code == 200, report.text
    assert not report.json()["can_review_iteration"]
    assert report.json()["candidate_comparison"]["business_risk"]["status"] == "unmeasured"
    assert client.post(ITERATION, json={}).status_code == 409
