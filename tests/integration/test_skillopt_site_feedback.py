"""Compare the complete model messages from the two SkillOpt business adapters."""

import asyncio
import socket
from collections import defaultdict, deque
from types import SimpleNamespace

import pytest

from apps.api.app import iteration_model
from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.iteration_offline import request_body
from apps.api.app.models import Project
from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.iteration_grading import load_grader
from packages.evaluation.iteration_grading import observation as score_observation
from packages.evaluation.metrics import ScoredExecution
from packages.loop_core.llm_client import LLMConfig
from packages.loop_core.runner import LoopRunner
from packages.optimizers import skillopt_runtime
from packages.optimizers.iteration_search import failure_reason
from packages.optimizers.site_feedback import SiteFeedback
from tests.integration.test_iteration_batch_history import lane_for
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job


@pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)
def test_same_business_target_and_editor_messages(site, tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("unexpected network connection")

    def model_config(factory, snapshot, *, target=False, on_dispatch=None):
        if target:
            assert callable(on_dispatch)
        return LLMConfig(
            model_name="target" if target else "optimizer", api_base="https://offline.invalid"
        )

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(iteration_model, "workbench_model", model_config)
    client, factory, models, _ = site
    lane = lane_for(tmp_path)
    bundle = lane.bundle
    target_messages = []
    editor_replies = defaultdict(deque)
    answer, edit = lane.model.answer, lane.model.edit

    def record_target(request):
        target_messages.append(request["messages"])
        return answer(request)

    def record_editor(step, stage, messages, parent):
        response = edit(step, stage, messages, parent)
        editor_replies[tuple(messages)].append(response)
        return response

    lane.model.answer = record_target
    lane.model.edit = record_editor
    research = asyncio.run(lane.search())
    cases, hidden, locked = [], set(), set()
    for binding in lane.bindings:
        uid = binding.case.case
        item = bundle.items[uid]
        user = request_body(bundle, "skill", lane.versions[0], uid)["messages"][-1]["content"]
        cases.append(
            {
                "partition": binding.partition,
                "family_id": item.family,
                "question": user,
                "expected_answer": bundle.reference(item),
            }
        )
        if binding.partition != "train":
            hidden.add(item.prompt)
        if binding.partition == "locked_test":
            locked.add(user)

    def respond(model, system, user):
        if model == "target":
            return answer({"messages": [{"content": system}, {"content": user}]})
        assert all(text not in system + user for text in hidden)
        # Multiple analyst workers may issue independent requests in either order.
        assert editor_replies[system, user], user
        return editor_replies[system, user].popleft()

    models.respond = respond
    header = bundle.skill[: bundle.skill.index("\n---\n") + 5]
    body = business_job()
    body.update(
        prompt_content=header + lane.versions[0],
        optimization_goal=lane.goal,
        grader={"kind": bundle.config.grader},
        test_cases=cases,
    )
    with factory() as db:
        project = Project(name="offline")
        db.add(project)
        db.commit()
        business = {
            "project_id": project.id,
            "api": {"model": "offline", "endpoint": "https://offline.invalid/chat/completions"},
            "target": "skill",
            "grader": bundle.config.grader,
            "critical_fields": list(lane.critical),
            "case_ids": [binding.case.case for binding in lane.bindings],
        }
    queued = []
    created = create_search_run(
        RunRequest.model_validate(body), queued.append, isolated_sessions=factory, business=business
    )
    assert queued == [created["run_id"]]
    asyncio.run(LoopRunner(factory).execute(queued[0]))
    report = client.get(f"/api/runs/{queued[0]}/report").json()
    search = report["candidate_comparison"]["search"]
    assert search["training_complete"] and not any(editor_replies.values())
    assert [
        req["messages"]
        for req in models.requests
        if req["model"] == "target" and req["messages"][-1]["content"] not in locked
    ] == target_messages
    assert any(
        "Successful Trajectories" in user and '"fixed": true' in user for _, user in editor_replies
    )
    assert any(
        "Failure reason: json_mismatch" in user and "consecutive_failures" in user
        for _, user in editor_replies
    )
    assert search["upstream"]["best_origin"] == research["native"]["best_origin"]
    assert sorted(
        call["request_sha"] for attempt in search["attempts"] for call in attempt["calls"]
    ) == sorted(
        item["request_sha"]
        for item in [*research["edits"], *research["native"]["cross"]]
        if "messages" in item
    )
    for actual, expected in zip(search["attempts"], research["steps"], strict=True):
        for name in ("feedback_sha", "development_progress", "progress_sha", "development_ids"):
            assert actual[name] == expected[name]
        assert actual["development_batch"] == expected["development_batch"]
        assert actual.get("upstream_action", "skip") == expected["decision"]


@pytest.mark.parametrize(
    ("kind", "reference", "answer", "error"),
    [
        (
            "rules",
            '{"contains":["A","B"]}',
            "A",
            {"field": "contains[1]", "status": "wrong_value", "condition": "B"},
        ),
        ("strict_json", '{"k":1}', '{"k":1.0}', {"field": "k", "status": "wrong_type"}),
        ("strict_json", '{"k":1}', '{"k":1,"k":1}', {"field": "k", "status": "invalid_object"}),
        (
            "strict_json",
            '{"k":1}',
            '{"k":1}' + " " * 4096,
            {"field": "k", "status": "invalid_object"},
        ),
        ("exact", "  X ", "X", {"field": "$", "status": "wrong_answer"}),
    ],
)
def test_only_scored_ordinary_executions_enter_history(kind, reference, answer, error):
    run = SimpleNamespace(
        id=1,
        task=SimpleNamespace(optimization_goal="goal"),
        run_config={
            "business_iteration": {"grader": kind, "critical_fields": [], "case_ids": {"2": "q"}},
            "grader": {"kind": kind},
        },
    )
    grader = load_grader(run.run_config["grader"])
    case = SimpleNamespace(id=2, question="input", expected_answer=reference)
    feedback = SiteFeedback(run, [case], "seed", skillopt=True)

    def record(partition, batch, *, missing=False):
        execution = SimpleNamespace(
            id=10 + (batch if batch is not None else 2),
            run_id=1,
            test_case_id=2,
            is_error=False,
            answer=answer,
        )
        key = TrialKey("1", partition, "2", 1, "0")
        grade = score_observation(
            key, fingerprint([1, execution.id, 2, 0]), grader, answer, reference
        )
        assert not grade.passed
        score = ScoredExecution(
            execution.id,
            0,
            2,
            scores={"accuracy": 0.0},
            accuracy_observation=None if missing else grade,
        )
        return feedback.rows("seed", [case], [execution], [score], batch=batch)[2]

    for part in ("validation", "locked_test"):
        with pytest.raises(ValueError, match="开发反馈"):
            record(part, 0)
    with pytest.raises(ValueError, match="开发反馈"):
        record("development", 0, missing=True)
    with pytest.raises(ValueError, match="开发反馈"):
        case.expected_answer = "changed"
        record("development", 0)
    case.expected_answer = reference
    first = record("development", 1)
    assert first["errors"] == [error]
    if kind == "strict_json":
        assert first["reason"] is None and failure_reason(first).startswith("field_mismatch[")
    assert "development_progress" not in record("development", None)
    repeat = record("development", 4)["development_progress"]
    assert repeat == {"same_body_repeat": {"before_passed": False, "now_passed": False}}
    assert feedback.evidence[4]["development_progress"]["sources"]["q"] == {
        "original": 1,
        "repeat": 1,
        "current": 4,
    }
