"""Exercise the workbench worker, real GEPA adapter and offline target transport."""

import asyncio
import shutil
import subprocess

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.api.app.iteration_offline import ScriptedModel
from apps.worker import evaluations as worker
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse
from packages.loop_core.runner import LoopRunner
from scripts.iteration_offline import EXAMPLE, simulate
from tests.integration.test_evaluation_auto import APIS, AUTO, LIVE, RUN
from tests.integration.test_evaluation_auto import fake as fake_fixture
from tests.integration.test_evaluation_auto import site as site_fixture
from tests.integration.test_evaluation_iteration import URL, isolated, library, reply
from tests.integration.test_iteration_offline import change

site, fake = site_fixture, fake_fixture


def rows(start):
    return "\n".join(
        encode(
            {
                "id": f"q{i}",
                "family": f"f{i}",
                "prompt": f"case {i}",
                "input": {},
                "expected": "X",
                "should_trigger": True,
            }
        )
        for i in range(start, start + 2)
    )


def enqueue(client):
    task = {
        "project_id": 1,
        "name": "exact",
        "original": "seed",
        "target": "prompt",
        "grader": "exact",
        "dataset": rows(1),
        "repeats": 1,
        "apis": ["one"],
    }
    result = client.post(AUTO + "preview", json=task)
    assert result.status_code == 200, result.text
    plan = result.json()
    result = client.post(
        AUTO + "runs",
        json={
            "plan_ids": plan["plan_ids"],
            "seals": plan["seals"],
            "approve_budget": plan["budget"],
            "access_token": LIVE,
        },
    )
    assert result.status_code == 202, result.text
    return result.json()["run_ids"][0]


@pytest.mark.parametrize(
    "reason,content,error",
    [
        ("length", "X", "output_truncated"),
        ("max_tokens", "X", "output_truncated"),
        ("content_filter", "X", "output_filtered"),
        ("content_filter", None, "output_filtered"),
        ("tool_calls", "X", "provider_failed"),
        ("error", "X", "provider_failed"),
        (None, "X", "provider_failed"),
        ("stop", None, "provider_failed"),
        ("stop", "", "provider_failed"),
        ("stop", "secret-one", "provider_failed"),
    ],
)
def test_incomplete_answer_is_billed_without_feedback(
    site, fake, monkeypatch, reason, content, error
):
    client, factory = site
    # Only the completed evaluation can be used to start an iteration.
    monkeypatch.setattr(text, "send", lambda *_: reply("wrong"))
    assert enqueue(client) == 1
    assert worker.work_once(factory) == "completed"
    assert client.get(RUN + "/models").json()[0]["passed"] == [0]

    data = {
        "variant": "V1",
        "goal": "answer exactly",
        "validation": rows(3),
        "locked_test": rows(5),
        "rounds": 1,
        "max_target_calls": 20,
        "max_optimizer_calls": 2,
    }
    preview = client.post(URL + "/preview", json=data)
    assert preview.status_code == 200, preview.text
    submitted = []
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    result = client.post(
        URL + "/start",
        json=dict(data, approved=True, access_token=LIVE, seal=preview.json()["seal"]),
    )
    assert result.status_code == 202, result.text
    [run_id] = submitted
    audit_id = enqueue(client)
    calls = []

    def respond(api, payload):
        calls.append(payload)
        if payload["messages"][-1]["content"].startswith("case 1\n"):
            raw = reply(content)
            raw["choices"][0]["finish_reason"] = reason
            return raw
        return reply("wrong")

    monkeypatch.setattr(text, "send", respond)
    status = worker.work_once(factory)
    automatic = calls.pop(0)
    calls.clear()
    with pytest.raises(ValueError, match="批次作答不完整"):
        asyncio.run(LoopRunner(factory).execute(run_id))
    assert automatic in calls
    assert all(p["messages"][0]["content"] == "seed" for p in calls)
    with factory() as db:
        run = db.get(m.Run, run_id)
        assert run.phase == m.RunPhase.FAILED
        assert run.tokens_consumed == 7 * len(calls)
        failed = db.query(m.Execution).filter_by(run_id=run_id, is_error=True).one()
        assert failed.error_message == error
        assert (failed.input_tokens, failed.output_tokens) == (5, 2)
        assert "secret-one" not in str(failed.answer)
        assert not db.query(m.Candidate).filter_by(run_id=run_id).count()

    endpoint = f"/api/runs/{audit_id}/evaluation"
    progress = client.get(endpoint + "/progress").json()
    assert status == "failed" and progress["reason"] == error
    assert progress["billing"] == {
        "requests": 1,
        "pending": 0,
        "input": 5,
        "output": 2,
        "micro_cny": 9,
    }
    assert client.get(endpoint + "/export").status_code == 409
    assert "passed" not in client.get(endpoint + "/models").json()[0]


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {"prompt_tokens": 0, "completion_tokens": 0},
        {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 6},
    ],
)
def test_invalid_usage_keeps_the_reservation(site, fake, monkeypatch, usage):
    client, factory = site
    enqueue(client)
    monkeypatch.setattr(text, "send", lambda *_: dict(reply("X"), usage=usage))
    assert worker.work_once(factory) == "failed"
    progress = client.get(RUN + "/progress").json()
    assert progress["reason"] == "provider_failed"
    assert progress["billing"]["pending"] == progress["billing"]["requests"] == 1
    assert client.get(RUN + "/export").status_code == 409


@pytest.mark.parametrize("stage", ["development", "acceptance"])
def test_research_empty_reply_never_reaches_feedback_or_report(site, monkeypatch, tmp_path, stage):
    output = tmp_path / "audit"
    preview = asyncio.run(simulate(EXAMPLE))
    answer = ScriptedModel.answer
    edit = ScriptedModel.edit
    failed = False

    def respond(self, request):
        nonlocal failed
        if (
            "逾期自动释放" in encode(request)
            if stage == "development"
            else (output / "opened.json").exists()
        ):
            failed = True
            return ""
        return answer(self, request)

    def record_edit(self, *params):
        assert not failed, "optimizer invoked after an empty answer"
        return edit(self, *params)

    monkeypatch.setattr(subprocess, "Popen", isolated)
    monkeypatch.setattr(ScriptedModel, "answer", respond)
    monkeypatch.setattr(ScriptedModel, "edit", record_edit)
    with pytest.raises((TypeError, ValueError), match="incomplete training|missing acceptance"):
        asyncio.run(simulate(EXAMPLE, output, preview["seal"]))
    assert failed and not parse((output / "interrupted.json").read_text())["published"]
    assert not (output / "report.json").exists()


@pytest.mark.parametrize("param", ["max_tokens", "max_completion_tokens"])
def test_research_uses_same_options_through_acceptance(site, fake, monkeypatch, tmp_path, param):
    client, factory = site
    settings = {"max_tokens": 2300, "token_param": param}
    provider = dict(APIS[0], model="offline-script", **settings)
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([provider]))
    _, _, _, automatic = library(client, factory, monkeypatch)
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    change(root, **settings)
    preview = asyncio.run(simulate(root))
    output = tmp_path / "audit"
    calls = []
    answer = ScriptedModel.answer

    def record(self, request):
        calls.append(request)
        return answer(self, request)

    monkeypatch.setattr(subprocess, "Popen", isolated)
    monkeypatch.setattr(ScriptedModel, "answer", record)
    result = asyncio.run(simulate(root, output, preview["seal"]))
    assert all(request in calls for request in automatic)
    assert preview["max_tokens"] == 2300 and preview["token_param"] == param
    for payload in calls:
        assert payload[param] == 2300 and payload["stream"] is False
        assert ("max_tokens" in payload) == ("temperature" in payload) == (param == "max_tokens")
        assert ("max_completion_tokens" in payload) == (param == "max_completion_tokens")
    training = parse((output / "training.json").read_text())
    fingerprints = [
        t["request_sha"]
        for lanes in training.values()
        for lane in lanes.values()
        for batch in lane["batches"]
        for t in batch["trials"]
        if not t["reused"]
    ]
    fingerprints.extend(t["request_sha"] for r in result["targets"].values() for t in r["trials"])
    assert fingerprints == [fingerprint(p) for p in calls]


@pytest.mark.parametrize("transport", ["batch", "subscription"])
def test_research_prefetch_uses_the_consumers_request_keys(tmp_path, transport):
    from scripts.codex_skillopt import CodexLane
    from scripts.observatory_study import BatchedLane
    from tests.integration.test_iteration_batch_history import lane_for

    class Prefetch:
        def prefetch(self, requests, partition):
            self.pending = {fingerprint(p): "{}" for p in requests}

        def dispatch(self, partition, messages):
            return ["{}"] * len(messages)

        def answer(self, payload):
            assert payload["max_tokens"] == 2300
            return self.pending.pop(fingerprint(payload))

    sample = lane_for(tmp_path)
    lane_cls = BatchedLane if transport == "batch" else CodexLane
    lane = lane_cls(
        sample.bundle,
        sample.bindings,
        "skill",
        "skillopt",
        {
            "seed": 0,
            "rounds": 4,
            "target_limit": 50,
            "edit_limit": 8,
            "max_tokens": 2300,
            "goal": sample.goal,
            "critical": [],
        },
        Prefetch(),
    )
    lane.batch(lane.versions[0], "validation")
    assert not lane.model.pending
