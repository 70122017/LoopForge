"""Check the production adapter without calling a provider or scoring a held-out task."""

import asyncio
import gzip
import json

import httpx
import pytest

from packages.benchmark import epoch_review, rewrite_review, rewrite_study, sar_review, sar_study
from packages.benchmark.materials import digest
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers import skillopt_appendix as sar
from packages.optimizers.skillopt_review import UnsafeEdit
from tests.integration.test_web_skillopt import NEW, OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("provider disabled")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)


@pytest.mark.parametrize("name", ["course", "print"])
@pytest.mark.parametrize("arm", ["patch", "rewrite"])
@pytest.mark.parametrize("source", ["rewrite-02", "rewrite-03"])
def test_native_replay_stops_before_changed_request(tmp_path, monkeypatch, name, arm, source):
    with gzip.open(rewrite_study.EVIDENCE.with_name(source) / "receipts.json.gz") as f:
        record = json.load(f)
    old = record["results"][name]["search"][arm]
    task = sar_study.training_task(record["plan"]["tasks"][name])
    meter = sar_review.replay_meter(tmp_path, name, arm, task, old)
    meter.archive_adapter = False
    if source == "rewrite-03":
        meter.replay_native_v1 = False
        task["protected"] = []
    send = epoch_review.Replay.send
    divergences = []

    async def checked(self, arm, role, allowed, request, transport):
        data = json.loads(request.content)
        if digest(data) != self.source[len(self.rows)]["request_sha256"]:
            assert role == "optimizer"
            self.scope(data, role, allowed)
            divergences.append(data["messages"][-1]["content"])
            raise ResourceBudgetExhausted("different_request")
        return await send(self, arm, role, allowed, request, transport)

    monkeypatch.setattr(epoch_review.Replay, "send", checked)
    result = asyncio.run(rewrite_study.train(meter, "offline"))
    assert result["stop"] == "budget_exhausted:different_request"
    assert len(meter.rows) == 40
    for actual, recorded in zip(meter.rows, old["receipts"][:40], strict=True):
        for key in ("request_sha256", "content", "role", "cost"):
            assert actual[key] == recorded[key]
    assert not sar_study.eligible(result)
    assert result["trace"]["adapter_protocol"] == sar.NATIVE_PROTOCOL
    (user,) = divergences
    assert "Development pair " not in user and "Trajectories" in user
    context = {"goal": task["goal"]}
    if source == "rewrite-02":
        context["protected_fragments"] = task["protected"]
    assert json.loads(user.split("\n\n", 1)[0]) == context


def test_native_reminders_and_explicit_body_lock():
    from skillopt.optimizer.appendix import inject_empty_appendix_field

    seed = "末两项为布尔值。\n锁定原文"
    old = inject_empty_appendix_field(seed)
    new = old.replace("为布尔", "是布尔").replace(
        "<!-- APPENDIX_END -->", "* 写入正文，核对 JSON 键名和工具权限。\n<!-- APPENDIX_END -->"
    )
    from skillopt.optimizer.appendix import APPENDIX_HEADING

    new = new.replace(APPENDIX_HEADING, "## 提醒")
    audit = {}
    sar.verify_native(seed, old, new, ["锁定原文"], "rewrite", audit)
    assert any("写入正文" in note for note in audit["added"])
    moved = new.replace("锁定原文", "").replace("写入正文", "锁定原文")
    with pytest.raises(UnsafeEdit, match="保护片段"):
        sar.verify_native(seed, old, moved, ["锁定原文"], "rewrite", {})


@pytest.mark.parametrize("fallback", [False, True])
def test_model_metadata_and_noop_are_not_site_decisions(site, monkeypatch, fallback):
    _, _, models, execute = site
    models.proposals = [NEW if fallback else OLD]
    send = type(models).__call__

    def respond(self, request):
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if "0-based indices" in user:
            assert fallback and "budget=0" in user
            self.requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": '{"selected_indices":[0]}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            )
        response = send(self, request)
        body = response.json()
        msg = body["choices"][0]["message"]
        if "Trajectories" in user:
            msg["content"] = json.dumps({**json.loads(msg["content"]), "batch_size": "4"})
        elif "update-size controller" in system and fallback:
            msg["content"] = "{}"
        return httpx.Response(200, json=body)

    monkeypatch.setattr(type(models), "__call__", respond)
    _, _, report = execute(payload("skill"))
    trace = report["candidate_comparison"]["search"]
    (step,) = trace["attempts"]
    assert trace["training_complete"] and trace["upstream"]["steps"] == 1
    assert step["calls"][0]["reported_batch_size"] == "4"
    assert step["lr_decision"]["fallback"] == fallback
    if fallback:
        assert step["lr_decision"]["learning_rate"] == 0
        assert step["ranking"]["selected_indices"] == [0]
        assert step["decision"] == "accepted"
    else:
        assert step["merged_edits"][0]["content"] == OLD and "ignored_noops" not in step


@pytest.mark.parametrize("name", ["course", "print"])
def test_native_six_steps_and_exact_mock_replay(name, tmp_path):
    """Only the old D/V tasks. New synthetic responses, no acceptance partition."""
    with gzip.open(rewrite_study.EVIDENCE.with_name("rewrite-02") / "receipts.json.gz") as f:
        task = json.load(f)["plan"]["tasks"][name]
    task["protected"] = []
    assert len(task["cases"]) == 40
    assert all(k.startswith(("D", "V")) for k in task["cases"])
    runs = {}
    for arm in rewrite_study.ARMS:
        meter = rewrite_study.Trial(
            tmp_path / arm, sar_study.training_task(task), arm, "mock", asyncio.Semaphore(1)
        )
        runs[arm] = asyncio.run(rewrite_study.train(meter, "offline"))
        trace = runs[arm]["trace"]
        assert trace["adapter_protocol"] == trace["appendix_protocol"] == sar.NATIVE_PROTOCOL
        assert trace["training_complete"] and trace["upstream"]["steps"] == 6
        assert trace["upstream"]["accepted"] == 2
        assert all("pairs" not in step for step in trace["attempts"])
    assert rewrite_study.freeze(task, runs)["screen"]["open_test"]
    record = {"plan": {"tasks": {name: task}}, "results": {name: {"search": runs}}}
    asyncio.run(rewrite_review.replay(record))


@pytest.mark.parametrize("name", ["course", "print"])
@pytest.mark.parametrize("arm", ["patch", "rewrite"])
def test_v2_on_frozen_v1_inputs(tmp_path, monkeypatch, name, arm):
    """Replay the entire observed prefix through the production path, including both stops."""
    with gzip.open(rewrite_study.EVIDENCE.with_name("rewrite-03") / "receipts.json.gz") as f:
        record = json.load(f)
    old = record["results"][name]["search"][arm]
    task = sar_study.training_task(record["plan"]["tasks"][name])
    meter = sar_review.replay_meter(tmp_path, name, arm, task, old)
    assert meter.replay_native_v1
    meter.replay_native_v1 = False
    original_batch = epoch_review.Replay.target_batch
    boundary = []

    async def stop_at_new_batch(self, jobs, payload, execute, width):
        if len(self.rows) < len(self.source):
            return await original_batch(self, jobs, payload, execute, width)
        assert arm == "rewrite"
        boundary.extend(payload(job)["messages"] for job in jobs)
        raise ResourceBudgetExhausted("end_of_receipts")

    monkeypatch.setattr(epoch_review.Replay, "target_batch", stop_at_new_batch)
    got = asyncio.run(rewrite_study.train(meter, "offline"))
    assert len(meter.rows) == len(old["receipts"])
    for actual, recorded in zip(meter.rows, old["receipts"], strict=True):
        for key in ("request_sha256", "content", "role", "cost"):
            assert actual[key] == recorded[key]
    trace = got["trace"]
    assert trace["adapter_protocol"] == trace["appendix_protocol"] == sar.NATIVE_PROTOCOL
    assert trace["batches"] == old["trace"]["batches"]
    for key in ("retained", "tokens", "peak_uncached_micro_cny"):
        assert got[key] == old[key]
    for step, previous in zip(trace["attempts"], old["trace"]["attempts"], strict=True):
        assert step.get("upstream_action") == previous.get("upstream_action")
        assert step["parent_version_id"] == previous["parent_version_id"]
    if arm == "patch":
        assert not boundary and trace["training_complete"]
        assert got["versions"] == old["versions"] and got["stop"] == old["stop"]
        assert trace["upstream"] == old["trace"]["upstream"]
        return
    candidate = json.loads(old["receipts"][-1]["content"])["new_skill"].rstrip() + "\n"
    assert len(boundary) == 24
    assert all(messages[0]["content"] == candidate for messages in boundary)
    assert {meter.qid[messages[1]["content"]] for messages in boundary} == {
        f"D{i:02d}" for i in range(1, 25)
    }
    assert got["stop"] == "budget_exhausted:end_of_receipts"
    assert not trace["training_complete"] and not trace["acceptance_eligible"]
    check = trace["attempts"][-1]["appendix_checks"][-1]
    assert check["stage"] == "rewrite" and check["appendix_change"] == "removed"
    assert check["before"] and not check["after"]
