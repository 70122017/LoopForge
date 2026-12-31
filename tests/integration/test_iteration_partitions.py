"""Offline workbench confirmations and reports share the same project and frozen split."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import iteration_inputs
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.api.app.iteration_offline import ScriptedModel
from apps.worker import evaluations as worker
from packages.evaluation.skill_bundle import encode
from packages.loop_core.runner import LoopRunner
from tests.integration.test_evaluation_iteration import APIS, AUTO, LIVE, URL, library, reply
from tests.integration.test_evaluation_iteration import fake as fake_fixture
from tests.integration.test_evaluation_iteration import site as site_fixture

site, fake = site_fixture, fake_fixture


def confirm(client, data):
    preview = client.post(URL + "/preview", json=data)
    assert preview.status_code == 200, preview.text
    return dict(data, approved=True, access_token=LIVE, seal=preview.json()["seal"])


def moved(row):
    return {
        **row,
        "id": "moved-" + row["id"],
        "family": "other",
        "prompt": row["prompt"] + "\n" + json.dumps(row["input"], ensure_ascii=False, indent=2),
        "input": {},
    }


@pytest.fixture
def example(site, fake, monkeypatch):
    client, factory = site
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([{**APIS[0], "model": "offline-script"}]))
    data, _, spec, answers = library(client, factory, monkeypatch)
    locked = [
        dict(json.loads(line), family="Together") for line in data["locked_test"].splitlines()
    ]
    data.update(locked_test="\n".join(map(encode, locked)), rounds=1)
    submitted, questions = [], []
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    model = ScriptedModel(spec)
    seed = answers[0]["messages"][0]["content"]

    def respond(api, payload):
        messages = payload["messages"]
        if len(messages) == 2 and "预约办理" in messages[0]["content"]:
            questions.append(messages[-1]["content"])
            return reply(model.answer(payload))
        return reply(model.edit(1, "gepa", messages, seed))

    monkeypatch.setattr(text, "send", respond)
    return client, factory, data, locked, submitted, questions


def test_shifted_model_input_cannot_be_reused_after_dispatch(example):
    client, factory, data, locked, submitted, questions = example
    shifted = dict(data, locked_test=encode(moved(locked[0])))
    stale = confirm(client, shifted)
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    asyncio.run(LoopRunner(factory).execute(submitted[0]))
    assert questions.count(moved(locked[0])["prompt"] + "\n只返回 JSON。") == 2
    assert client.post(URL + "/preview", json=data).status_code == 409
    preview = client.post(URL + "/preview", json=shifted)
    start = client.post(URL + "/start", json=stale)
    assert (preview.status_code, start.status_code, len(submitted)) == (409, 409, 1)


def test_historical_families_cannot_change_partition_between_submissions(example):
    client, _, data, locked, submitted, _ = example
    new_row = dict(locked[0], prompt="另一道题")
    other = dict(data, locked_test=encode(dict(new_row, family="other")))
    validation = encode(dict(new_row, id="new", family=" TOGETHER ", prompt="新题"))
    shifted = dict(other, validation=data["validation"] + "\n" + validation)
    stale = confirm(client, shifted)
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    # New inputs from the same family may remain in the same partition.
    assert (
        client.post(URL + "/preview", json=dict(data, locked_test=encode(new_row))).status_code
        == 200
    )
    preview = client.post(URL + "/preview", json=shifted)
    start = client.post(URL + "/start", json=stale)
    assert (preview.status_code, start.status_code, len(submitted)) == (409, 409, 1)


def test_review_counts_frozen_families_before_redacting_locked_answers(example):
    client, factory, data, locked, submitted, _ = example
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    [run_id] = submitted
    asyncio.run(LoopRunner(factory).execute(run_id))
    report = client.get(f"/api/runs/{run_id}/report").json()
    winner = report["recommended_candidate_id"]
    result = client.get(f"/api/runs/{run_id}/candidates/{winner}/review")
    assert result.status_code == 200, result.text
    assert all(row["prompt"] not in result.text for row in locked)
    stats = result.json()["splits"]
    holdout = stats["holdout"]
    assert (holdout["cases"], holdout["fixed"]) == (6, 2)
    assert (holdout["families"], holdout["fixed_families"]) == (1, 1)
    assert (stats["validation"]["families"], stats["all"]["families"]) == (3, 4)
    with factory() as db:
        split = db.get(m.Run, run_id).run_config["dataset_split"]
    baseline = client.get(f"/api/runs/{run_id}/baseline-review").json()
    for review in (result.json(), baseline):
        rows = [r for r in review["rows"] if r["split"] == "holdout"]
        assert {r["family"] for r in rows} == set(split["family_hashes"][-6:])
        assert all(r["expected"] is None and "answer" not in r["baseline"] for r in rows)


def test_old_structured_only_index_uses_the_frozen_task_without_rewriting_it(example):
    client, factory, data, locked, submitted, _ = example
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    [run_id] = submitted
    with factory() as db:
        # Reproduce the old storage format in the private fixture database.
        run = db.get(m.Run, run_id)
        business = dict(run.run_config["business_iteration"])
        structured = [keys[0] for keys in business.pop("input_hashes").values()]
        business.pop("reservation")
        business.pop("locked_families")
        run.run_config = original = {**run.run_config, "business_iteration": business}
        db.query(m.IterationInput).filter(m.IterationInput.input_sha.not_in(structured)).delete()
        db.query(m.IterationInput).update({"seal": business["seal"]})
        db.query(m.IterationFamily).delete()
        db.commit()

    validation = encode(dict(locked[0], id="new", prompt="旧运行的同族新题"))
    fresh = dict(data, locked_test=encode(dict(locked[1], family="other", prompt="另一题")))
    for replay in (
        data,
        dict(data, locked_test=encode(moved(locked[0]))),
        dict(fresh, validation=data["validation"] + "\n" + validation),
    ):
        assert client.post(URL + "/preview", json=replay).status_code == 409
    assert client.post(URL + "/preview", json=fresh).status_code == 200
    with factory() as db:
        assert db.get(m.Run, run_id).run_config == original
        assert db.query(m.IterationInput).count() == 13
        assert not db.query(m.IterationFamily).count()


def test_release_is_scoped_to_one_confirmation_and_preserves_overlapping_family(example):
    client, factory, data, locked, submitted, _ = example
    first = confirm(client, data)
    other = dict(data, locked_test=encode(dict(locked[0], prompt="同族其他验收题")))
    validation = encode(dict(locked[0], id="new", prompt="同族新题"))
    cross = dict(
        data,
        validation=data["validation"] + "\n" + validation,
        locked_test=encode(dict(locked[1], family="other", prompt="另一题")),
    )
    for approval in (first, confirm(client, other)):
        assert client.post(URL + "/start", json=approval).status_code == 202

    def settle(index, used):
        with factory() as db:
            run = db.get(m.Run, submitted[index])
            iteration_inputs.settle_holdout(db, run, used)
            business = run.run_config["business_iteration"]
            db.commit()
            return business

    previous = settle(0, set())
    assert client.post(URL + "/preview", json=cross).status_code == 409
    assert client.post(URL + "/preview", json=other).status_code == 409
    settle(1, set())
    assert client.post(URL + "/preview", json=cross).status_code == 200
    # Identical content can have the same seal after an unused run was released.
    assert client.post(URL + "/start", json=first).status_code == 202
    with factory() as db:
        iteration_inputs.release_unused(db, previous, set())
        db.commit()
    assert client.post(URL + "/preview", json=data).status_code == 409
    settle(2, {locked[0]["id"]})
    assert client.post(URL + "/preview", json=cross).status_code == 409
    assert (
        client.post(URL + "/preview", json=dict(data, locked_test=encode(locked[1]))).status_code
        == 200
    )
    assert (
        client.post(URL + "/preview", json=dict(data, locked_test=encode(locked[0]))).status_code
        == 409
    )


def test_order_and_answer_changes_cannot_bypass_structured_digest(example):
    client, _, data, locked, _, _ = example
    original = dict(locked[0], input={"x": 1, "y": 2})
    source = dict(data, locked_test=encode(original))
    changed = dict(
        original,
        id="other",
        family="unrelated",
        input={"y": 2, "x": 1},
        expected=locked[1]["expected"],
    )
    assert client.post(URL + "/start", json=confirm(client, source)).status_code == 202
    replay = dict(data, locked_test=encode(changed))
    assert client.post(URL + "/preview", json=replay).status_code == 409


def test_only_one_partition_can_claim_a_new_family_concurrently(example, monkeypatch):
    client, _, data, locked, submitted, _ = example
    # Existing train/validation keys are shared. Only the new family conflicts.
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    validation = encode(dict(locked[0], family="Conflict", prompt="验证变体"))
    plans = [
        dict(data, locked_test=encode(dict(locked[0], family="conflict", prompt="验收变体"))),
        dict(
            data,
            validation=data["validation"] + "\n" + validation,
            locked_test=encode(dict(locked[1], family="safe", prompt="独立验收题")),
        ),
    ]
    approvals = [confirm(client, plan) for plan in plans]
    barrier = Barrier(2)
    reserve = iteration_inputs.reserve

    def simultaneous(*args):
        barrier.wait(timeout=10)
        return reserve(*args)

    monkeypatch.setattr(iteration_inputs, "reserve", simultaneous)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda body: client.post(URL + "/start", json=body), approvals))
    assert sorted(response.status_code for response in responses) == [202, 409]
    assert len(submitted) == 2
    for response, plan in zip(responses, plans, strict=True):
        if response.status_code == 409:
            assert client.post(URL + "/preview", json=plan).status_code == 409


def test_same_inputs_are_independent_in_another_project(example, monkeypatch):
    client, factory, data, _, submitted, _ = example
    assert client.post(URL + "/start", json=confirm(client, data)).status_code == 202
    other = client.post("/api/projects", json={"name": "独立工程"}).json()["id"]
    with factory() as db:
        files = db.query(m.EvaluationPlan).one().snapshot["spec"]["files"]
    task = {
        "project_id": other,
        "name": "另一项目",
        "target": "prompt",
        "grader": "json",
        "original": "甲",
        "candidate": "乙",
        "repeats": 1,
        "apis": ["one"],
        "dataset": files["dataset.jsonl"],
    }
    monkeypatch.setattr(text, "send", lambda *_: reply("{}"))
    plan = client.post(AUTO + "preview", json=task).json()
    confirmation = {
        "plan_ids": plan["plan_ids"],
        "seals": plan["seals"],
        "approve_budget": plan["budget"],
        "access_token": LIVE,
    }
    [source] = client.post(AUTO + "runs", json=confirmation).json()["run_ids"]
    assert worker.work_once(factory) == "completed"
    url = f"/api/runs/{source}/iteration"
    preview = client.post(url + "/preview", json=data)
    assert preview.status_code == 200
    approval = dict(data, approved=True, access_token=LIVE, seal=preview.json()["seal"])
    assert client.post(url + "/start", json=approval).status_code == 202
    assert len(submitted) == 2
