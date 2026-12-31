"""One upload, actual worker, development-only edits and two frozen versions. No provider."""

import asyncio
import json
import subprocess

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.worker import evaluations as worker
from packages.evaluation.skill_bundle import encode
from packages.loop_core.runner import LoopRunner
from tests.integration.test_evaluation_auto import AUTO, LIVE, RUN
from tests.integration.test_evaluation_auto import fake as fake_fixture
from tests.integration.test_evaluation_auto import site as site_fixture
from tests.integration.test_evaluation_iteration import URL, isolated, reply

site, fake = site_fixture, fake_fixture
RULES = [
    {
        "name": name,
        "field": "手续费",
        "kind": kind,
        "priority": level,
        "where": "批准",
        "equals": "true",
    }
    for name, kind, level in [("多收", "high", "critical"), ("少收", "low", "watch")]
]
DRAFT = {
    "variant": "V1",
    "goal": "按剧院规则退改",
    "critical_fields": ["批准"],
    "max_target_calls": 200,
    "max_optimizer_calls": 40,
    "rounds": 1,
}


def rows(part, n):
    return "\n".join(
        encode(
            {
                "id": f"{part}{i}".lower(),
                "family": part,
                "prompt": f"剧院改签 {part}{i}",
                "input": {"场次": i},
                "expected": {"批准": i != 2, "手续费": 10 if i != 2 else 0, "短信": True},
                "should_trigger": True,
            }
        )
        for i in range(n)
    )


def task():
    return {
        "project_id": 1,
        "name": "剧院改签",
        "original": "演出票规则原稿",
        "target": "prompt",
        "repeats": 1,
        "apis": ["one"],
        "risks": RULES,
        "dataset": rows("DEV", 3),
        "reserved_cases": {"validation": rows("VAL", 2), "locked_test": rows("HOLD", 5)},
    }


def queue(c, plan):
    return c.post(
        AUTO + "runs",
        json={
            "plan_ids": plan["plan_ids"],
            "seals": plan["seals"],
            "approve_budget": plan["budget"],
            "access_token": LIVE,
        },
    )


def test_freeze_rules_with_or_without_control(site, fake):
    c, _ = site
    data = task()
    data.pop("reserved_cases")
    for params in ({}, {"candidate": "候选稿", "baseline": True}):
        resp = c.post(AUTO + "preview", json=dict(data, **params))
        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("target", ["prompt", "skill"])
@pytest.mark.parametrize("prompt", ["剧院改签 DEV0", "剧院改签  dev0"])
def test_repeat_inputs_warn_before_payment_and_on_original_report(
    site, fake, monkeypatch, target, prompt
):
    c, factory = site
    data = dict(task(), target=target)
    supplements = data.pop("reserved_cases")
    if target == "skill":
        # Old reports predate the private split index. Recreate one without
        # editing the report, bypassing the seal or requiring new credentials.
        from apps.api.app import evaluation_store as store

        original = store.build_plan

        def historical(*args, **kwargs):
            kwargs.pop("split_index")
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "build_plan", historical)
    first = json.loads(rows("DEV", 1))
    duplicate = dict(first, id="dev1", prompt=prompt)
    data["dataset"] = "\n".join(map(encode, (first, duplicate)))
    result = c.post(AUTO + "preview", json=data)
    assert result.status_code == 200, result.text
    plan = result.json()
    assert plan["budget"]["requests"] == 2 and not fake
    warning = plan.get("iteration_warning", "")
    assert "第 1 题" in warning and "第 2 题" in warning
    assert "不能继续自动迭代" in warning and "每题每版作答次数" in warning
    assert prompt not in result.text
    # A planned iteration must resolve duplicate rows before dispatch.
    reserved = c.post(AUTO + "preview", json=dict(data, reserved_cases=supplements))
    assert reserved.status_code == 422 and "重复" in reserved.text and not fake
    assert queue(c, plan).status_code == 202
    answered = []

    def answer(api, payload):
        answered.append(payload)
        return reply(encode(first["expected"]))

    monkeypatch.setattr(text, "send", answer)
    assert worker.work_once(factory) == "completed"
    assert len(answered) == 2  # Evaluation-only rows have not been collapsed.
    diagnostic = c.get(URL + "/baseline?variant=V1")
    assert diagnostic.status_code == 200 and diagnostic.json()["iteration_warning"] == warning
    draft = {**DRAFT, **supplements}
    if target == "skill":
        draft.pop("rounds")
    response = c.post(URL + "/preview", json=draft)
    assert response.status_code == 422 and "重复" in response.text
    assert len(answered) == 2


def test_intentional_repeats_keep_iteration_available(site, fake, monkeypatch):
    c, factory = site
    data = dict(task(), repeats=2)
    supplements = data.pop("reserved_cases")
    plan = c.post(AUTO + "preview", json=data).json()
    assert not plan.get("iteration_warning") and plan["budget"]["requests"] == 6
    assert queue(c, plan).status_code == 202
    monkeypatch.setattr(
        text, "send", lambda *_: reply(encode(json.loads(rows("DEV", 1))["expected"]))
    )
    assert worker.work_once(factory) == "completed"
    assert not c.get(URL + "/baseline?variant=V1").json().get("iteration_warning")
    assert c.post(URL + "/preview", json={**DRAFT, **supplements}).status_code == 200
    v = json.loads(rows("VAL", 1))
    extra = dict(supplements, validation=encode(v) + "\n" + encode(dict(v, id="val1")))
    response = c.post(URL + "/preview", json={**DRAFT, **extra})
    assert response.status_code == 422 and "重复" in response.text


def test_reserved_workbench(site, fake, monkeypatch):
    c, factory = site
    resp = c.post(AUTO + "preview", json=task())
    assert resp.status_code == 200, resp.text
    plan = resp.json()
    assert plan["cases"] == plan["budget"]["requests"] == 3
    assert plan["reserved"] == {
        k: {"cases": n, "families": 1}
        for k, n in [("train", 3), ("validation", 2), ("locked_test", 5)]
    }
    assert "HOLD" not in resp.text and "VAL" not in resp.text
    assert queue(c, plan).status_code == 202
    questions, edits, submitted = [], [], []

    def respond(api, payload):
        messages = payload["messages"]
        if "演出票规则" not in messages[0]["content"] or len(messages) != 2:
            edits.append(encode(messages))
            return reply("```\n演出票规则新版\n```")
        q = messages[-1]["content"]
        questions.append(q)
        improved = "新版" in messages[0]["content"]
        result = {
            "批准": "HOLD2" not in q and "DEV2" not in q,
            "手续费": 10 if improved else 15,
            "短信": True,
        }
        if "HOLD" in q:
            result["手续费"] = 10
            if improved and "HOLD1" in q:
                result["手续费"] = 12
            if improved and "HOLD2" in q:
                result["手续费"] = 2
            if improved and "HOLD3" in q:
                result.pop("手续费")
            if improved and "HOLD4" in q:
                result.update(批准=False, 短信=False)
        return reply(encode(result))

    monkeypatch.setattr(text, "send", respond)
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    assert worker.work_once(factory) == "completed"
    assert len(questions) == 3 and all("DEV" in q for q in questions)
    diag = c.get(URL + "/baseline?variant=V1")
    assert diag.json()["reserved"] == plan["reserved"]
    assert diag.json()["risk_rules"] == RULES
    preview = c.post(URL + "/preview", json=DRAFT)
    assert preview.status_code == 200, preview.text
    for value in [diag, preview, c.get(RUN + "/export")]:
        assert "HOLD" not in value.text and "VAL" not in value.text
    assert (
        c.post(URL + "/preview", json=dict(DRAFT, validation=rows("other", 3))).status_code == 422
    )
    assert (
        c.post(
            URL + "/start",
            json=dict(DRAFT, seal=preview.json()["seal"], approved=True, access_token=LIVE),
        ).status_code
        == 202
    )
    asyncio.run(LoopRunner(factory).execute(submitted[0]))
    assert edits and "多收" in str(edits) and "business_risks" in str(edits)
    assert "VAL" not in str(edits) and "HOLD" not in str(edits)
    assert len(questions) > 10 and all("HOLD" not in q for q in questions[:-10])
    assert all("HOLD" in q for q in questions[-10:])
    result = c.get("/api/runs/2/report").json()
    risk = result["candidate_comparison"]["business_risk"]
    assert risk["status"] == "measured" and risk["rules"] == RULES
    assert risk["critical_losses"] == 1 and risk["protected_losses"] == 3
    assert risk["risks"][0]["introduced"] == risk["risks"][0]["unmeasured"] == 1
    assert risk["risks"][0]["applicable"] == 4 and risk["risks"][1]["introduced"] == 0
    assert result["recommended_candidate_id"] is None
    assert risk["candidate_id"] == json.loads(result["summary"])["validation_winner_id"]
    assert c.post(URL + "/preview", json=DRAFT).status_code == 409


@pytest.mark.parametrize(
    "change",
    [{"family": " dev "}, {"id": "dev0"}, {"prompt": "剧院改签 DEV0", "input": {"场次": 0}}],
)
def test_cross_partition_changes(site, fake, change):
    c, _ = site
    data = task()
    part = data["reserved_cases"]
    part["validation"] = encode(dict(json.loads(rows("VAL", 1)), **change))
    resp = c.post(AUTO + "preview", json=data)
    assert resp.status_code == 422 and "HOLD" not in resp.text and not fake


def test_changed_reservation(site, fake):
    c, factory = site
    resp = c.post(AUTO + "preview", json=dict(task(), risks=[]))
    assert resp.status_code == 200, resp.text
    plan = resp.json()
    with factory() as db:
        job = db.get(m.EvaluationPlan, plan["plan_ids"][0])
        job.snapshot = {
            **job.snapshot,
            "reserved_cases": dict(task()["reserved_cases"], locked_test=rows("changed", 5)),
        }
        db.commit()
    assert queue(c, plan).status_code == 409 and not fake


@pytest.mark.parametrize("capped", [False, True])
def test_skillopt_uses_risk_feedback_only_from_training(site, fake, monkeypatch, capped):
    monkeypatch.setattr(subprocess, "Popen", isolated)
    c, factory = site
    data = dict(task(), target="skill")
    response = c.post(AUTO + "preview", json=data)
    assert response.status_code == 200, response.text
    assert queue(c, response.json()).status_code == 202
    questions, edits, submitted = [], [], []

    def respond(api, payload):
        system, user = [m["content"] for m in payload["messages"]]
        if "剧院改签 " in user and "Trajectories" not in user and "## Previous" not in user:
            questions.append(user)
            return reply(
                encode({"批准": True, "手续费": 10 if "新规" in system else 15, "短信": True})
            )
        edits.append(user)
        if "## Previous Optimizer Meta Skill" in user:
            return reply(encode({"meta_skill_content": "保留新规"}))
        if "## Previous Slow Update Guidance" in user:
            return reply(encode({"slow_update_content": "按新规处理"}))
        if "Successful Trajectories" in user:
            return reply(encode({"patch": {"edits": []}}))
        assert "Failed Trajectories" in user
        return reply(encode({"patch": {"edits": [{"op": "append", "content": "按新规处理"}]}}))

    monkeypatch.setattr(text, "send", respond)
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    assert worker.work_once(factory) == "completed"
    # Historical development answers belong only to the initial evaluation.
    source_count = len(questions)
    assert source_count == 3 and not edits
    draft = DRAFT.copy()
    draft.pop("rounds")
    if capped:
        draft.pop("max_target_calls")
        draft.pop("max_optimizer_calls")
        draft["max_micro_cny"] = 1_000_000
    resp = c.post(URL + "/preview", json=draft)
    assert resp.status_code == 200, resp.text
    assert (
        c.post(
            URL + "/start",
            json=dict(draft, seal=resp.json()["seal"], approved=True, access_token=LIVE),
        ).status_code
        == 202
    )
    asyncio.run(LoopRunner(factory).execute(submitted[0]))
    assert any(
        "business_risks" in edit and "多收" in edit and "Failed Trajectories" in edit
        for edit in edits
    )
    assert all("剧院改签 VAL" not in edit and "剧院改签 HOLD" not in edit for edit in edits)
    assert all("HOLD" not in q for q in questions[:-10]) and all(
        "HOLD" in q for q in questions[-10:]
    )
    result = c.get("/api/runs/2/report").json()
    evidence = result["candidate_comparison"]["business_risk"]
    assert evidence["status"] == "measured" and evidence["rules"] == RULES
    assert evidence["risks"][0]["removed"] == 4 and evidence["critical_losses"] == 0
    assert evidence["candidate_id"] == result["recommended_candidate_id"]
    assert len(result["candidate_comparison"]["search"]["attempts"]) == 4
    if capped:
        usage = result["resource_consumption"]
        amount = usage["amount"]
        assert amount["max_micro_cny"] == draft["max_micro_cny"]
        assert amount["sent"] == len(questions) - source_count + len(edits)
        assert amount["target_calls"] == len(questions) - source_count
        assert amount["optimizer_calls"] == len(edits)
        assert usage["estimated_micro_cny"] == amount["spent_micro_cny"] == amount["sent"] * 9


@pytest.mark.parametrize("first_reserved", [True, False])
def test_separate_previews_cannot_move_business_data(site, fake, first_reserved):
    c, _ = site
    full = task()
    ordinary = {**full, "dataset": rows("HOLD", 1)}
    ordinary.pop("reserved_cases")
    a, b = (full, ordinary) if first_reserved else (ordinary, full)
    stale = c.post(AUTO + "preview", json=b).json()
    permitted = c.post(AUTO + "preview", json=a).json()
    assert queue(c, permitted).status_code == 202
    assert queue(c, stale).status_code == 409
    assert c.post(AUTO + "preview", json=b).status_code == 409
    assert not fake
