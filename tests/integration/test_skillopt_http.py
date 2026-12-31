"""Run the website against local HTTP responses, including failed provider calls."""

import asyncio
import json

import httpx
import pytest

from apps.api.app.models import Run
from packages.loop_core.llm_client import LLMProviderError, LLMUsageError
from packages.optimizers import skillopt_runtime
from tests.integration.test_web_skillopt import Models
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job, replies

pytestmark = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


@pytest.mark.parametrize("stage", ["target", "optimizer", "locked_test"])
@pytest.mark.parametrize("failure", ["payment", "missing_usage"])
def test_site_stops_at_first_fatal_response(site, monkeypatch, caplog, stage, failure):
    _, factory, models, execute = site
    job = business_job()
    job["max_tokens"] = 1000
    assert sum(t["partition"] == "validation" for t in job["test_cases"]) == 3
    models.respond = replies()
    respond = Models.__call__
    calls = []
    secret = "private-provider-detail"

    def fail(self, request):
        body = json.loads(request.content)
        current = body["model"]
        if body["messages"][-1]["content"].startswith("locked_test-ID"):
            current = "locked_test"
        calls.append(current)
        if current != stage:
            return respond(self, request)
        if failure == "payment":
            return httpx.Response(402, json={"error": secret})
        data = respond(self, request).json()
        del data["usage"]
        return httpx.Response(200, json=data)

    async def reject_retry(_):
        pytest.fail("the provider error must not be retried")

    monkeypatch.setattr(Models, "__call__", fail)
    monkeypatch.setattr(asyncio, "sleep", reject_retry)
    expected = LLMProviderError if failure == "payment" else LLMUsageError
    with pytest.raises(expected) as exc:
        execute(job)
    assert calls.count(stage) == 1 and calls[-1] == stage
    if stage == "target":
        assert calls == ["target"]
    with factory() as db:
        run = db.query(Run).one()
        assert run.phase.value == "failed" and not run.reports
        assert run.stop_reason == str(exc.value)
        assert ("HTTP 402" if failure == "payment" else "usage") in run.stop_reason
        assert secret not in run.stop_reason and secret not in caplog.text
        budget = run.run_config["failed_budget"]
        assert budget["retries_included"] == 0
        assert sum(budget["calls"].values()) == len(calls)
        if failure == "missing_usage":
            assert budget["usage_complete"] is False


@pytest.mark.parametrize(
    ("model", "component"),
    [("target", "target_model_tokens"), ("optimizer", "optimizer_and_judge_tokens")],
)
def test_no_limit_marks_missing_component_and_total_unknown(site, monkeypatch, model, component):
    _, _, models, execute = site
    models.respond = replies()
    respond = Models.__call__

    def omit_usage(self, request):
        data = respond(self, request).json()
        if json.loads(request.content)["model"] == model:
            del data["usage"]
        return httpx.Response(200, json=data)

    monkeypatch.setattr(Models, "__call__", omit_usage)
    _, _, report = execute(business_job())
    usage = report["resource_consumption"]
    assert usage["usage_complete"] is False
    assert usage["total_tokens"] is None and usage[component] is None
    assert usage["known_tokens"] > 0
