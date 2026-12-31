"""Offline, using the site's real evaluation, re-authorization and runner boundaries."""

import asyncio
import json
import re
import subprocess

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app.api.routes import optimization
from apps.worker import evaluations as worker
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.loop_core.runner import LoopRunner
from tests.integration.test_evaluation_auto import AUTO, LIVE
from tests.integration.test_evaluation_auto import fake as fake_fixture
from tests.integration.test_evaluation_auto import site as site_fixture
from tests.integration.test_evaluation_auto import team as team_fixture
from tests.integration.test_evaluation_iteration import URL, isolated, reply
from tests.integration.test_workbench_reservations import DRAFT, queue, task

site, fake, team = site_fixture, fake_fixture, team_fixture


def evaluated(site, monkeypatch, target="prompt"):
    c, factory = site
    plan = c.post(AUTO + "preview", json=dict(task(), target=target)).json()
    assert queue(c, plan).status_code == 202
    calls, jobs = [], []

    def answer(api, data):
        source = data["messages"][0]["content"]
        question = data["messages"][-1]["content"]
        calls.append(question)
        if len(data["messages"]) != 2 or "演出票规则" not in source:
            return reply("```\n演出票规则新版\n```")
        return reply(
            json.dumps(
                {
                    "批准": "2" not in question,
                    "手续费": 10 if "新版" in source else 50,
                    "短信": True,
                }
            )
        )

    monkeypatch.setattr(text, "send", answer)
    monkeypatch.setattr(optimization, "_run_in_background", jobs.append)
    assert worker.work_once(factory) == "completed"
    assert len(calls) == 3
    calls.clear()
    return calls, jobs


def confirm(c, plan, draft):
    return c.post(
        URL + "/start", json=dict(draft, seal=plan["seal"], approved=True, access_token=LIVE)
    )


@pytest.mark.parametrize(
    "reason",
    [
        "length",
        "max_tokens",
        "content_filter",
        "error",
        "tool_calls",
        "function_call",
        "cancelled",
        None,
    ],
)
def test_gepa_invalid_edit_never_opens_acceptance(site, fake, monkeypatch, reason):
    from apps.api.app import models as m

    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    send = text.send

    def invalid_edit(api, data):
        raw = send(api, data)
        choice = raw["choices"][0]
        if choice["message"]["content"].startswith("```"):
            choice["finish_reason"] = reason  # Same usable-looking draft, different stop.
        return raw

    monkeypatch.setattr(text, "send", invalid_edit)
    draft = {"variant": "V1", "goal": "检查手续费", "max_micro_cny": 1_000_000, "rounds": 1}
    plan = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, plan, draft).status_code == 202
    with pytest.raises(ValueError, match="GEPA"):
        asyncio.run(LoopRunner(factory).execute(jobs[0]))
    status = c.get("/api/runs/2").json()
    assert status["phase"] == "failed"
    assert status["amount"]["sent"] == len(calls) == 6
    assert status["amount"]["spent_micro_cny"] == 6 * 9
    assert status["amount"]["pending_micro_cny"] == 0
    assert not any("HOLD" in q for q in calls)
    assert c.get("/api/runs/2/report").status_code == 404
    with factory() as db:
        assert not db.query(m.Candidate).filter_by(run_id=jobs[0]).count()
    assert c.post(URL + "/preview", json=draft).status_code == 200


@pytest.mark.parametrize(
    "limit,tighten,rounds,targets",
    [(None, False, 2, 25), (28, False, 2, 25), (24, False, 1, 20), (25, True, 1, 20)],
)
def test_gepa_cached_parent_budget(site, fake, monkeypatch, limit, tighten, rounds, targets):
    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    edits = []

    def improve(api, data):
        messages = data["messages"]
        source, question = messages[0]["content"], messages[-1]["content"]
        if len(messages) != 2 or "演出票规则" not in source:
            edits.append(messages)
            return reply(f"```\n演出票规则新版{len(edits)}\n```")
        calls.append(question)
        i = int(re.search(r"(DEV|VAL|HOLD)([0-9])", question)[2])
        ok = "新版2" in source or ("新版1" in source and i == 0)
        fee = (0 if i == 2 else 10) if ok else 50
        return reply(json.dumps({"批准": i != 2, "手续费": fee, "短信": True}))

    monkeypatch.setattr(text, "send", improve)
    draft = {"variant": "V1", "goal": "检查手续费", "max_micro_cny": 1_000_000, "rounds": 2}
    if limit:
        draft["max_target_calls"] = limit
    plan = c.post(URL + "/preview", json=draft).json()
    assert plan["max_target_calls"] == (limit or 25)
    assert confirm(c, plan, draft).status_code == 202
    if tighten:
        from apps.api.app import models as m

        # 10 targets and one edit at 7 tokens each. Just before round two
        # the target token cap changes, invalidating the parent observations.
        with factory() as db:
            run = db.get(m.Run, jobs[0])
            run.run_config = dict(run.run_config, max_tokens=plan["max_tokens"] + 76)
            db.commit()
    asyncio.run(LoopRunner(factory).execute(jobs[0]))
    report = c.get("/api/runs/2/report").json()
    assert len(edits) == rounds
    assert len(calls) == targets
    assert sum("HOLD" in q for q in calls) == 10
    reason = "max_rounds" if rounds == 2 else "max_target_calls"
    assert report["stop_reason_detail"] == f"budget_exhausted:{reason}"
    assert json.loads(report["summary"])["locked_test_candidate_score"] == (
        1.0 if rounds == 2 else 0.2
    )


def test_default_preview_and_frozen_amount(site, fake, monkeypatch):
    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    draft = {"variant": "V1", "goal": "检查手续费", "max_micro_cny": 1_000_000, "rounds": 1}
    fields = c.get(URL + "/baseline?variant=V1").json()
    assert set(fields["common_fields"]) == {"手续费", "短信", "批准"}
    preview = c.post(URL + "/preview", json=draft)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["max_target_calls"] == 20 and plan["max_optimizer_calls"] == 1
    assert plan["max_micro_cny"] == draft["max_micro_cny"]
    assert plan["acceptance_micro_cny"] > 0
    assert confirm(c, plan, dict(draft, max_micro_cny=999_999)).status_code == 409
    assert (
        confirm(c, plan, {k: v for k, v in draft.items() if k != "max_micro_cny"}).status_code
        == 409
    )
    assert not calls and not jobs
    assert confirm(c, plan, draft).status_code == 202
    asyncio.run(LoopRunner(factory).execute(jobs[0]))
    report = c.get("/api/runs/2/report").json()
    costs = report["resource_consumption"]
    assert costs["budget"]["amount"]["max_micro_cny"] == 1_000_000
    assert (
        costs["budget"]["amount"]["spent_micro_cny"]
        == costs["estimated_micro_cny"]
        == 9 * len(calls)
    )
    assert costs["budget"]["amount"]["pending_micro_cny"] == 0
    assert costs["budget"]["amount"]["sent"] == len(calls)
    assert len([q for q in calls if "剧院改签 HOLD" in q]) == 10
    # The amount in the approval view must not silently drift after completion.
    from apps.api.app import models as m

    with factory() as db:
        saved = db.query(m.Report).filter_by(run_id=2).one()
        saved.resource_consumption = dict(saved.resource_consumption, estimated_micro_cny=1)
        db.commit()
    assert c.get("/api/runs/2/report").status_code == 409


def test_amount_preflight_and_training_stop(site, fake, monkeypatch):
    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    preview = c.post(URL + "/preview", json=DRAFT).json()
    minimum = preview["opening_micro_cny"]
    assert minimum > preview["acceptance_micro_cny"] > 0
    response = c.post(URL + "/preview", json=dict(DRAFT, max_micro_cny=minimum - 1))
    assert response.status_code == 422 and "预留" in response.text
    assert not calls and not jobs
    draft = dict(DRAFT, max_micro_cny=minimum)
    plan = c.post(URL + "/preview", json=draft)
    assert plan.status_code == 200, plan.text
    assert confirm(c, plan.json(), draft).status_code == 202
    with pytest.raises(ResourceBudgetExhausted, match="max_micro_cny"):
        asyncio.run(LoopRunner(factory).execute(jobs[0]))
    status = c.get("/api/runs/2").json()
    assert status["phase"] == "failed" and "max_micro_cny" in status["stop_reason"]
    assert 0 < len(calls) == status["amount"]["sent"]
    assert status["amount"]["spent_micro_cny"] == len(calls) * 9
    assert all("HOLD" not in q for q in calls)
    assert c.post(URL + "/preview", json=DRAFT).status_code == 200
    assert confirm(c, plan.json(), draft).status_code == 409
    assert len(jobs) == 1
    refreshed = c.post(URL + "/preview", json=draft).json()
    assert refreshed["seal"] != plan.json()["seal"]
    assert confirm(c, refreshed, draft).status_code == 202


def test_background_keeps_machine_readable_stop_reason(site, fake, monkeypatch):
    import threading

    c, factory = site
    background = optimization._run_in_background
    calls, jobs = evaluated(site, monkeypatch)
    minimum = c.post(URL + "/preview", json=DRAFT).json()["opening_micro_cny"]
    draft = dict(DRAFT, max_micro_cny=minimum)
    preview = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, preview, draft).status_code == 202
    monkeypatch.setattr(optimization, "SessionLocal", factory)
    with monkeypatch.context() as patch:
        # Run the real background wrapper synchronously, still with a new event loop.
        start_thread = threading.Thread.start
        patch.setattr(
            threading.Thread,
            "start",
            lambda self: self.run() if "_sync_run" in self.name else start_thread(self),
        )
        background(jobs[0])
    failure = c.get("/api/runs/2").json()
    assert failure["stop_reason"].startswith("budget_exhausted:max_micro_cny:")
    assert failure["amount"]["sent"] == len(calls) > 0


def test_queued_limit_cannot_be_removed(site, fake, monkeypatch):
    from apps.api.app import models as m

    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    draft = dict(DRAFT, max_micro_cny=1_000_000)
    preview = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, preview, draft).status_code == 202
    with factory() as db:
        run = db.get(m.Run, jobs[0])
        business = dict(run.run_config["business_iteration"])
        del business["max_micro_cny"]
        run.run_config = dict(run.run_config, business_iteration=business)
        db.commit()
    with pytest.raises(ValueError, match="预算"):
        asyncio.run(LoopRunner(factory).execute(jobs[0]))
    assert not calls


def test_reprice_whole_locked_pair_before_opening_any_case(site, fake, monkeypatch):
    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    base = c.post(URL + "/preview", json=DRAFT).json()
    draft = dict(DRAFT, max_micro_cny=base["acceptance_micro_cny"] + 18000)
    plan = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, plan, draft).status_code == 202
    send = text.send

    def extend(api, data):
        raw = send(api, data)
        message = raw["choices"][0]["message"]
        if message["content"].startswith("```"):
            message["content"] = message["content"].replace("新版", "新版" + "审核" * 800)
        return raw

    monkeypatch.setattr(text, "send", extend)
    asyncio.run(LoopRunner(factory).execute(jobs[0]))
    result = c.get("/api/runs/2/report").json()
    detail = json.loads(result["summary"])
    assert detail["validation_winner_id"] and not result["recommended_candidate_id"]
    assert detail["locked_test_incomplete_reason"] == "budget_exhausted:max_micro_cny"
    assert result["candidate_comparison"]["business_risk"]["status"] == "unmeasured"
    assert not any("HOLD" in q for q in calls)
    assert c.post(URL + "/preview", json=draft).status_code == 200


@pytest.mark.parametrize("fault", ["usage", "exception", "overrun"])
def test_pending_or_unexpected_charges_stop(site, fake, monkeypatch, fault):
    from packages.loop_core.llm_client import LLMProviderError

    c, factory = site
    calls, jobs = evaluated(site, monkeypatch)
    draft = dict(DRAFT, max_micro_cny=1_000_000)
    plan = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, plan, draft).status_code == 202
    send = text.send

    def unexpected(api, data):
        raw = send(api, data)
        if fault == "exception":
            raise TimeoutError("timeout")
        raw["usage"] = (
            {} if fault == "usage" else {"prompt_tokens": 1_000_000, "completion_tokens": 5}
        )
        return raw

    monkeypatch.setattr(text, "send", unexpected)
    with pytest.raises(ResourceBudgetExhausted if fault == "overrun" else LLMProviderError):
        asyncio.run(LoopRunner(factory).execute(jobs[0]))
    status = c.get("/api/runs/2").json()
    cost = status["amount"]
    assert len(calls) == cost["sent"] == 1
    if fault == "overrun":
        assert cost["pending_micro_cny"] == 0 and cost["spent_micro_cny"] == 1_000_010
    else:
        assert cost["spent_micro_cny"] == 0 and cost["pending_micro_cny"] > 0


def test_skillopt_stop_counts_only_dispatched_calls(site, fake, monkeypatch):
    c, factory = site
    monkeypatch.setattr(subprocess, "Popen", isolated)
    calls, jobs = evaluated(site, monkeypatch, "skill")
    draft = {"variant": "V1", "goal": "处理手续费"}
    preview = c.post(URL + "/preview", json=draft).json()
    draft.update(max_micro_cny=preview["opening_micro_cny"])
    plan = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, plan, draft).status_code == 202
    asyncio.run(LoopRunner(factory).execute(jobs[0]))
    result = c.get("/api/runs/2/report").json()
    assert result["stop_reason_detail"] == "budget_exhausted:max_micro_cny"
    usage = result["resource_consumption"]
    assert usage["optimizer_calls"] == 0
    assert usage["target_calls"] == len(calls) == usage["amount"]["sent"]
    assert usage["budget"]["calls"]["skillopt_analyst"] == 1
    assert not any("HOLD" in q for q in calls)


def test_iteration_requires_prices_to_use_money_limit(team, tmp_path, monkeypatch):
    from tests.integration.test_evaluation_iteration import private_evaluation

    c, _, _ = team
    draft, calls = private_evaluation(team, monkeypatch, tmp_path, save=True)
    before = len(calls)
    assert c.post(URL + "/preview", json=draft).status_code == 200
    bad = c.post(URL + "/preview", json=dict(draft, max_micro_cny=500_000))
    assert bad.status_code == 422 and "单价" in bad.text
    assert len(calls) == before


def test_parallel_editor_reservations_and_retry_share_one_cap():
    from concurrent.futures import ThreadPoolExecutor

    from apps.api.app.iteration_amount import Spending
    from packages.loop_core.llm_client import LLMUsage
    from tests.integration.test_evaluation_auto import APIS

    api = text.Provider(**APIS[0], token_param="max_completion_tokens")
    data = {"messages": [{"role": "user", "content": "复核"}], api.token_param: 4096}
    cost = text.reserve(api, data)
    assert cost > 8192
    route = api.model_dump(exclude={"key_env"})
    pool = Spending({"max_micro_cny": cost + 5, "acceptance_micro_cny": 5, "api": route})

    def reserve(_):
        try:
            return pool.reserve(api, data, target=False)
        except ResourceBudgetExhausted:
            return 0

    with ThreadPoolExecutor(max_workers=3) as threads:
        assert sum(threads.map(reserve, range(3))) == cost
    assert pool.snapshot()["pending_micro_cny"] == cost
    pool.settle(cost, LLMUsage(5, 2), 4096)
    assert not reserve(1)
    assert pool.snapshot()["sent"] == 1
