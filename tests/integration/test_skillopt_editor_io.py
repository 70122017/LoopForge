"""No providers. Exercise the original workbench, pinned worker, budget and report."""

import asyncio
import json
import subprocess
from threading import Event, Lock

import pytest

from apps.api.app import evaluation_text as text
from packages.loop_core.runner import LoopRunner
from tests.integration.test_evaluation_auto import APIS
from tests.integration.test_evaluation_iteration import URL, isolated, reply
from tests.integration.test_iteration_amount import confirm, evaluated, fake_fixture, site_fixture

site, fake = site_fixture, fake_fixture


class LocalEditor:
    def __init__(self):
        self.calls = []
        self.lock = Lock()
        self.overlap = Event()
        self.first_returned = Event()
        self.completions = []

    def __call__(self, api, data):
        system, user = [m["content"] for m in data["messages"]]
        with self.lock:
            self.calls.append((system, user, data[api.token_param]))
            n = len(self.calls)
        if "演出票规则" in system:
            return reply(
                json.dumps({"批准": True, "手续费": 10 if "DEV0" in user else 50, "短信": True})
            )
        if "## Previous Optimizer Meta Skill" in user:
            return reply('{"meta_skill_content":"note"}')
        if "## Previous Slow Update Guidance" in user:
            return reply('{"slow_update_content":"unchanged"}')
        assert "Trajectories" in user
        # Force the first two independent analyst calls to complete in reverse order.
        if n == 6:
            self.overlap.wait(timeout=1.5)
        with self.lock:
            self.completions.append(n)
            if n == 7:
                self.overlap.set()
            if n == 6:
                self.first_returned.set()
        return reply(json.dumps({"patch": {"edits": [], "reasoning": f"call {n}"}}))


def submit(site, monkeypatch, editor, **overrides):
    c, factory = site
    monkeypatch.setattr(subprocess, "Popen", isolated)
    _, jobs = evaluated(site, monkeypatch, "skill")
    monkeypatch.setattr(text, "send", editor)
    draft = {"variant": "V1", "goal": "核对手续费", "max_micro_cny": 1_000_000, **overrides}
    preview = c.post(URL + "/preview", json=draft)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    if "max_optimizer_tokens" in draft:
        assert plan["max_optimizer_tokens"] == draft["max_optimizer_tokens"]
        assert confirm(c, plan, dict(draft, max_optimizer_tokens=123)).status_code == 409
    assert not editor.calls and not jobs
    assert confirm(c, plan, draft).status_code == 202
    asyncio.run(LoopRunner(factory).execute(jobs[0]))
    result = c.get(f"/api/runs/{jobs[0]}/report")
    assert result.status_code == 200, result.text
    report = result.json()
    amount = report["resource_consumption"]["amount"]
    assert amount["sent"] == len(editor.calls)
    assert amount["pending_micro_cny"] == 0
    assert amount["spent_micro_cny"] == 9 * len(editor.calls) <= amount["max_micro_cny"]
    return plan, report


@pytest.mark.parametrize("authorized", [None, 20000, 2048])
def test_official_cap_approval_and_wire(site, fake, monkeypatch, authorized):
    if authorized == 20000:
        monkeypatch.setenv(
            "LOOPFORGE_EVAL_APIS",
            json.dumps([dict(a, token_param="max_completion_tokens") for a in APIS]),
        )
    editor = LocalEditor()
    opts = {"max_optimizer_tokens": authorized} if authorized else {}
    plan, report = submit(site, monkeypatch, editor, **opts)
    approved = authorized or 4096
    assert plan["max_optimizer_tokens"] == approved
    search = report["candidate_comparison"]["search"]
    assert search["training_complete"]
    calls = [c for a in search["attempts"] for c in a["calls"]]
    assert {"slow_update", "meta_skill", "analyst"} <= {c["stage"] for c in calls}
    expected = min(approved, 16384)
    assert [c["output_limits"] for c in calls] == [
        {"requested": 16384, "authorized": approved, "effective": expected}
    ] * len(calls)
    assert [n for system, _, n in editor.calls if "演出票规则" not in system] == [expected] * len(
        calls
    )
    assert all(n == plan["max_tokens"] for system, _, n in editor.calls if "演出票规则" in system)


def test_official_analysts_overlap_without_crossing_budget(site, fake, monkeypatch):
    editor = LocalEditor()
    _, report = submit(site, monkeypatch, editor)
    assert editor.completions[:2] == [7, 6]
    assert editor.first_returned.is_set()
    assert report["candidate_comparison"]["search"]["training_complete"]
    assert all("HOLD" not in q for _, q, _ in editor.calls)


def test_budget_exhausted_waits_for_inflight_analyst(site, fake, monkeypatch):
    editor = LocalEditor()
    _, report = submit(site, monkeypatch, editor, max_optimizer_calls=1)
    assert editor.completions == [6]
    assert report["stop_reason_detail"] == "budget_exhausted:max_optimizer_calls"
    assert report["resource_consumption"]["optimizer_calls"] == 1
    assert not report["candidate_comparison"]["search"]["training_complete"]
    assert all("HOLD" not in q for _, q, _ in editor.calls)


def test_money_is_reserved_for_inflight_analyst_and_acceptance(site, fake, monkeypatch):
    editor = LocalEditor()
    plan, report = submit(
        site, monkeypatch, editor, max_micro_cny=75000, max_optimizer_tokens=16384
    )
    assert plan["acceptance_micro_cny"] > 0
    assert editor.completions == [6]
    assert report["stop_reason_detail"] == "budget_exhausted:max_micro_cny"
    assert not report["candidate_comparison"]["search"]["training_complete"]
    assert all("HOLD" not in q for _, q, _ in editor.calls)


def test_queued_editor_cap_is_bound_even_without_money_limit(site, fake, monkeypatch):
    from apps.api.app import models as m

    c, factory = site
    calls, jobs = evaluated(site, monkeypatch, "skill")
    draft = {"variant": "V1", "goal": "核对手续费", "max_optimizer_tokens": 2048}
    plan = c.post(URL + "/preview", json=draft).json()
    assert confirm(c, plan, draft).status_code == 202
    with factory() as db:
        run = db.get(m.Run, jobs[0])
        business = dict(run.run_config["business_iteration"], max_optimizer_tokens=16384)
        run.run_config = dict(run.run_config, business_iteration=business)
        db.commit()
    with pytest.raises(ValueError, match="预算"):
        asyncio.run(LoopRunner(factory).execute(jobs[0]))
    assert not calls


def test_research_parallel_analysts_observe_official_request(tmp_path):
    from tests.integration.test_iteration_batch_history import lane_for

    lane = lane_for(tmp_path)
    model = lane.model
    edit = model.edit
    seen, finished = [], []
    lock, second = Lock(), Event()

    def simulate(step, stage, messages, parent):
        if stage == "analyst" and step == 1:
            with lock:
                seen.append(messages[0])
                index = len(seen)
            if index == 1:
                second.wait(timeout=1.5)
            with lock:
                finished.append(index)
                if index == 2:
                    second.set()
        return edit(step, stage, messages, parent)

    model.edit = simulate
    result = asyncio.run(lane.search())
    assert finished == [2, 1]
    records = result["edits"] + [e for e in result["native"]["cross"] if "messages" in e]
    assert result["calls"]["optimizer"] == len(records)
    for row in records:
        assert row["output_limits"] == {"requested": 16384, "authorized": None, "effective": None}


def test_strict_prefix_and_existing_replay_keep_ordered_transport(tmp_path):
    from scripts.codex_transport import Sessions

    def local(ticket, prompt):
        return (
            str(ticket["n"]),
            {"input_tokens": 1, "output_tokens": 2, "cached_input_tokens": 0},
            "ok",
        )

    arms = [
        {"id": name, "engine": "skillopt", "target": "skill", "progress_feedback": flag}
        for name, flag in (("on", True), ("off", False))
    ]
    (tmp_path / "pair").mkdir()
    (tmp_path / "independent").mkdir()
    paired = Sessions(tmp_path / "pair", limit=8, reserve=0, invoke=local, arms=arms)
    for arm in arms:
        assert not paired.model("skill", "skillopt", arm=arm).parallel_analysts
    single = Sessions(tmp_path / "independent", limit=8, reserve=0, invoke=local)
    model = single.model("skill", "skillopt")
    assert model.parallel_analysts
    model.edit(1, "analyst", ["a", "b"], "initial")
    replay = Sessions(tmp_path / "independent", limit=8, reserve=0, invoke=local, resume=True)
    assert not replay.model("skill", "skillopt").parallel_analysts


@pytest.mark.parametrize("returned", [512, 513])
def test_research_transport_uses_approved_cap_and_checks_usage(tmp_path, returned):
    from scripts import observatory_study as study

    def local(payload):
        assert payload["max_tokens"] == 512
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": returned},
        }

    transport = study.Transport(tmp_path, "local", study.LANE, local, None)
    transport.ledger.max_output = 2048
    assert transport.editor_max_tokens == 2048
    if returned == 512:
        assert transport.edit(1, "analyst", ["a", "b"], "old", max_tokens=512) == "ok"
    else:
        with pytest.raises(ValueError, match="over reservation"):
            transport.edit(1, "analyst", ["a", "b"], "old", max_tokens=512)
        assert not transport.answers.exists()
    assert transport.ledger.used == study.gw.PRICE.cost(5, returned)
    assert not transport.ledger.pending
