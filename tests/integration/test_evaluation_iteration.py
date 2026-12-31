"""Actual evaluation worker → website confirmation → official search → sealed delivery.

All provider requests are recorded and answered locally. Only the pinned SkillOpt
subprocess is enabled, with its normal isolated interpreter and private pipe.
"""

import asyncio
import json
import shutil
import subprocess
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.api.app.iteration_acceptance import accept, acceptance_budget
from apps.api.app.iteration_offline import Lane, ScriptedModel, request_body
from apps.worker import evaluations as worker
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import Bundle, encode
from packages.loop_core.runner import LoopRunner
from scripts.iteration_offline import EXAMPLE, bind, load
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_auto import APIS, AUTO, LIVE, RUN
from tests.integration.test_evaluation_auto import fake as fake_fixture
from tests.integration.test_evaluation_auto import site as site_fixture
from tests.integration.test_evaluation_auto import team as team_fixture

site, team, fake = site_fixture, team_fixture, fake_fixture
POPEN = subprocess.Popen
URL = "/api/runs/1/iteration"


def library(client, factory, monkeypatch, target="prompt", strict=None):
    bundle, spec = load(EXAMPLE)
    if strict:
        root = shutil.copytree(EXAMPLE, strict / "library")
        config = root / "config.yaml"
        config.write_text(config.read_text().replace("grader: json", "grader: strict_json"))
        bundle = Bundle(root)
    spec.update(
        seed=0, skillopt_profile="official_defaults", rounds=4, target_limit=240, edit_limit=64
    )
    spec["edits"] *= 2
    lines = {"train": [], "validation": [], "locked_test": []}
    for row in bundle.items.values():
        lines[spec["families"][row.family]].append(encode(row.model_dump()))
    body = bundle.skill if target == "skill" else bundle.skill.split("\n---\n")[1]
    task = {
        "project_id": 1,
        "name": "图书预约",
        "original": "不应进入优化器",
        "candidate": body,
        "target": target,
        "grader": bundle.config.grader,
        "abs_tol": bundle.config.abs_tol,
        "risks": spec.get("risk_rules", []),
        "baseline": True,
        "dataset": "\n".join(lines["train"]),
        "repeats": 1,
        "apis": ["one"],
    }
    preview = client.post(AUTO + "preview", json=task).json()
    response = client.post(
        AUTO + "runs",
        json={
            "plan_ids": preview["plan_ids"],
            "seals": preview["seals"],
            "approve_budget": preview["budget"],
            "access_token": LIVE,
        },
    )
    assert response.status_code == 202, response.text
    answered = []
    model = ScriptedModel(spec)

    def respond(api, data):
        if len(data["messages"]) > 1 and "预约办理" in data["messages"][0]["content"]:
            answered.append(data)
            return reply(model.answer(data))
        return reply('{"ignore":"prior-output"}')

    monkeypatch.setattr(text, "send", respond)
    assert worker.work_once(factory) == "completed"
    assert len(answered) == 3
    data = {
        "variant": "V2",
        "goal": spec["goal"],
        "critical_fields": spec["critical"],
        "validation": "\n".join(lines["validation"]),
        "locked_test": "\n".join(lines["locked_test"]),
        "max_target_calls": spec["target_limit"],
        "max_optimizer_calls": spec["edit_limit"],
    }
    if target == "prompt":
        data["rounds"] = spec["rounds"]
    return data, bundle, spec, answered


def reply(content):
    return {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }


def isolated(args, *rest, **kw):
    assert list(args[:4]) == [sys.executable, "-I", "-X", "utf8"]
    assert set(kw["env"]) == {"HOME"}
    return POPEN(args, *rest, **kw)


class EditorReplay:
    """Match each real request once. Only same-step analyst calls may arrive out of order."""

    def __init__(self, model, engine):
        self.edits = []
        self.pending = []
        self.engine = engine
        self.edit = model.edit
        model.edit = self.record

    def record(self, step, stage, messages, parent):
        turns = (
            [{"role": "user", "content": messages}]
            if isinstance(messages, str)
            else [
                {"role": role, "content": value}
                for role, value in zip(("system", "user"), messages, strict=True)
            ]
            if self.engine == "skillopt"
            else messages
        )
        response = self.edit(step, stage, messages, parent)
        self.pending.append(len(self.edits))
        self.edits.append((turns, response, step, stage))
        return response

    def respond(self, messages):
        first = self.edits[self.pending[0]]
        for position, index in enumerate(self.pending):
            turns, response, step, stage = self.edits[index]
            if position and (stage != "analyst" or (step, stage) != first[2:]):
                break
            if turns == messages:
                self.pending.pop(position)
                return response
        pytest.fail("unmatched, repeated or out-of-order editor request")


def test_parallel_editor_replay_never_crosses_round_or_merge():
    class Editor:
        def edit(self, step, stage, messages, parent):
            return parent

    model = Editor()
    replay = EditorReplay(model, "skillopt")
    for step, stage, prompt, answer in [
        (1, "analyst", "failure", "first"),
        (1, "analyst", "success", "second"),
        (1, "merge", "combine", "third"),
        (2, "analyst", "failure", "fourth"),
    ]:
        model.edit(step, stage, ["system", prompt], answer)
    a, b, c, _ = [row[0] for row in replay.edits]
    assert replay.respond(b) == "second"
    with pytest.raises(pytest.fail.Exception):
        replay.respond(c)
    assert replay.respond(a) == "first"
    with pytest.raises(pytest.fail.Exception):
        replay.respond(a)
    assert replay.respond(c) == "third"
    assert replay.respond(a) == "fourth" and not replay.pending


@pytest.mark.parametrize("target,engine", [("prompt", "gepa"), ("skill", "skillopt")])
@pytest.mark.parametrize("strict", [False, True])
def test_frozen_workbench_to_research(site, fake, monkeypatch, target, engine, strict, tmp_path):
    client, factory = site
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([{**APIS[0], "model": "offline-script"}]))
    data, bundle, spec, answered = library(
        client, factory, monkeypatch, target, tmp_path if strict else None
    )
    before = client.get(RUN + "/export").json()
    submitted = []
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    preview = client.post(URL + "/preview", json=data)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["engine"] == engine and plan["counts"] == {
        "train": 3,
        "validation": 4,
        "locked_test": 6,
    }
    assert plan["rounds"] == 4 and plan["requires_token"] and not submitted
    baseline = plan["baseline"]
    assert baseline["development"]["valid"] == len(answered) == 3
    assert baseline["validation"]["status"] == "unmeasured"
    assert baseline["validation"]["planned_cases"] == baseline["validation"]["missing"] == 4
    assert baseline["validation"]["planned_families"] == len(
        {json.loads(row)["family"] for row in data["validation"].splitlines()}
    )
    assert "locked_test" not in baseline
    assert baseline["actual_usage"]["calls"] == 3
    assert baseline["budget_preview"]["requests"] == 3
    assert baseline["budget_preview"]["micro_cny"] >= baseline["actual_usage"]["micro_cny"]
    assert "expected" not in preview.text and "不应进入" not in preview.text
    confirmed = dict(data, seal=plan["seal"], approved=True, access_token=LIVE)
    result = client.post(URL + "/start", json=confirmed)
    assert result.status_code == 202, result.text
    ident = result.json()["run_id"]
    assert submitted == [ident] and result.json()["project_id"] == 1
    assert client.post(URL + "/start", json=confirmed).status_code == 409
    assert submitted == [ident]
    assert client.get(f"/api/runs/{ident}").json()["source_run_id"] == 1

    # Independent DB: bind the very same business packet via the research entry.
    database = create_engine("sqlite://")
    m.Base.metadata.create_all(database)
    with Session(database) as db:
        _, runs = bind(db, bundle, spec)
        lane = Lane(bundle, runs[target][1], target, engine, spec, ScriptedModel(spec))
    database.dispose()
    assert answered == [request_body(bundle, target, lane.versions[0], uid) for uid in lane.train]
    targets, sent = [], []
    answer = lane.model.answer

    def target_reply(payload):
        targets.append(payload)
        return answer(payload)

    lane.model.answer = target_reply
    replay = EditorReplay(lane.model, engine)
    if engine == "skillopt":
        monkeypatch.setattr(subprocess, "Popen", isolated)
    reference = asyncio.run(lane.search())
    assert replay.edits and targets
    actual_edits, answers = [], []

    def respond(api, payload):
        assert api.id == "one" and api.model == payload["model"]
        messages = payload["messages"]
        if len(messages) == 2 and "预约办理" in messages[0]["content"]:
            sent.append(payload)
            answers.append(answer(payload))
            return reply(answers[-1])
        actual_edits.append(messages)
        return reply(replay.respond(messages))

    monkeypatch.setattr(text, "send", respond)
    asyncio.run(LoopRunner(factory).execute(ident))
    assert not replay.pending and len(actual_edits) == len(replay.edits)
    assert sent[: len(targets)] == targets
    assert list(map(fingerprint, sent[: len(targets)])) == list(map(fingerprint, targets))
    assert "prior-output" not in str(actual_edits) and "不应进入" not in str(actual_edits)
    assert "development_progress" in str(actual_edits)
    locked = [r.id for r in bundle.items.values() if spec["families"][r.family] == "locked_test"]
    assert all(bundle.items[uid].prompt not in str(actual_edits) for uid in lane.valid + locked)
    assert len(sent) == len(targets) + 2 * len(locked)
    assert sent[len(targets) :] == [
        request_body(bundle, target, reference["versions"][str(index)], uid)
        for index in (0, reference["milestones"]["final"])
        for uid in locked
    ]
    report = client.get(f"/api/runs/{ident}/report").json()
    search = report["candidate_comparison"]["search"]
    usage = report["resource_consumption"]
    assert usage["target_calls"] == len(sent) == reference["calls"]["target"] + len(locked) * 2
    assert usage["optimizer_calls"] == len(actual_edits) == reference["calls"]["optimizer"]
    assert json.loads(report["summary"])["locked_test_passed"] is True
    assert len(search["attempts"]) == len(reference["steps"]) == 4
    count = len(sent) + len(actual_edits)
    assert usage["input_tokens"] == 5 * count and usage["output_tokens"] == 2 * count
    assert usage["estimated_micro_cny"] == 9 * count
    for web, research in zip(search["attempts"], reference["steps"], strict=True):
        for key in ("feedback_sha", "development_ids", "progress_sha", "development_progress"):
            assert web[key] == research[key]
    assert report["recommended_candidate_id"]
    edited = (
        search["attempts"]
        if engine == "gepa"
        else report["candidate_comparison"]["assessment"]["trajectory"]["rounds"]
    )
    seed = fingerprint(reference["versions"]["0"])
    measured = {seed, fingerprint(reference["versions"][str(reference["milestones"]["final"])])}
    for event, source in zip(edited, reference["steps"], strict=True):
        change = event["attribution"]
        if source["proposal"] is None:
            assert change["status"] == "no_proposal"
        elif source["parent_sha"] == source["body_sha"]:
            assert change["status"] == "same_body"
        elif {source["parent_sha"], source["body_sha"]} <= measured:
            assert change["status"] == "measured"
            assert sum(change["counts"].values()) == len(locked)
        else:
            assert change["status"] == "unmeasured" and "counts" not in change
    # Compare only like-for-like responses. Research also evaluates the direct
    # control and intermediate drafts, while this site runs a single pair.
    verify_delivery(
        client,
        ident,
        report,
        target,
        engine,
        reference,
        bundle,
        spec,
        locked,
        list(zip(sent, answers, strict=True))[len(targets) :],
    )
    public = client.get(f"/api/runs/{ident}/config").json()
    assert public["adapter_type"] == "llm_classifier"
    assert len(public["test_cases"]) == 3
    assert all(bundle.items[uid].prompt not in str(public) for uid in lane.valid + locked)
    if engine == "skillopt":
        assert search["upstream"]["best_origin"] == reference["native"]["best_origin"]
    else:
        assert search["upstream_best_index"] == reference["native"]["best_idx"]
    with factory() as db:
        run = db.get(m.Run, ident)
        assert (
            db.query(m.Project).count() == 1
            and db.get(m.Project, 1).adapter_type != "llm_classifier"
        )
        assert "secret-one" not in encode(run.run_config) and LIVE not in encode(run.run_config)
        assert run.run_config["business_iteration"]["seal"] == plan["seal"]
        case_ids = run.run_config["business_iteration"]["case_ids"]
        for batch, offline in zip(search["batches"], reference["batches"], strict=True):
            trials = offline["trials"]
            # SkillOpt labels the two development observations in slow updates separately.
            assert {
                "train": "development",
                "rollout_prev": "development",
                "rollout_curr": "development",
                "validation": "validation",
            }[batch["partition"]] == offline["partition"]
            assert [case_ids[str(i)] for i in batch["case_ids"]] == [t["case"] for t in trials]
            assert batch["scores"] == [int(t["passed"]) for t in trials]
            rows = [db.get(m.Execution, key) for key in batch["execution_ids"]]
            assert [row.answer for row in rows] == [t["answer"] for t in trials]
        for web, step in zip(search["attempts"], reference["steps"], strict=True):
            if step["proposal"] is not None:
                version = db.get(m.Candidate, web["candidate_id"]).artifact_version
                header_len = run.run_config.get("skill_header_length", 0)
                assert version.content[header_len:] == reference["versions"][str(step["proposal"])]
        winner = db.get(m.Candidate, report["recommended_candidate_id"]).artifact_version.content
        assert winner.endswith(reference["versions"][str(reference["milestones"]["final"])])
        assert winner.startswith("---") == (target == "skill")
    decision = client.post(f"/api/runs/{ident}/iteration/reviews", json={})
    assert decision.status_code == 200, decision.text
    assert decision.json()["versions"][-1] == winner
    assert decision.json()["evidence"]["candidate_id"] == report["recommended_candidate_id"]
    assert decision.json()["evidence"]["acceptance_complete"]
    assert client.get(RUN + "/export").json() == before


def verify_delivery(
    client, ident, report, target, engine, reference, bundle, spec, locked, observed
):
    database = create_engine("sqlite://")
    m.Base.metadata.create_all(database)
    settings = {**spec, "acceptance_repeats": 1}
    with Session(database) as db:
        project, runs = bind(db, bundle, settings)
        source, bindings = runs[target]
        direct = Lane(bundle, bindings, target, "direct", settings, ScriptedModel(settings))
        lanes = {"direct": asyncio.run(direct.search()), engine: reference}
        budget, count = acceptance_budget({target: lanes}, settings, len(locked))
        research = accept(
            db,
            project,
            source.id,
            target,
            bundle,
            locked,
            lanes,
            settings,
            ScriptedModel(settings),
            budget,
        )
        assert len(research["trials"]) == count == budget.state.calls["target"]
    database.dispose()
    replies = {trial["request_sha"]: trial["answer"] for trial in research["trials"]}
    assert all(replies[fingerprint(p)] == answer for p, answer in observed)
    scores = research["scores"][engine]
    summary = json.loads(report["summary"])
    for arm, role in (("original", "baseline"), ("final", "candidate")):
        assert summary[f"locked_test_{role}_score"] == pytest.approx(
            scores["scores"][arm]["passed"] / len(locked)
        )
    uid = report["recommended_candidate_id"]
    stats = client.get(f"/api/runs/{ident}/candidates/{uid}/review").json()["splits"]["holdout"]
    delta = scores["vs_final"]["original"]
    assert (stats["fixed"], stats["regressed"]) == (delta["fixed"], delta["harmed"])
    assert scores["decision"] == "eligible_for_review" and scores["approval"] == "not_reviewed"


def test_preview_does_not_credit_legacy_requests_or_changed_grades(site, fake, monkeypatch):
    client, factory = site
    data, _, _, answered = library(client, factory, monkeypatch)
    monkeypatch.setattr(text, "send", lambda *_: pytest.fail("preview sent a model request"))
    first = client.post(URL + "/preview", json=data).json()
    payload, score = text.payload, Bundle.score

    def changed_score(*args, **kwargs):
        grade = score(*args, **kwargs)
        grade.passed = not grade.passed
        return grade

    for target, method, replacement in (
        (text, "payload", lambda *a, **kw: dict(payload(*a, **kw), temperature=0.5)),
        (Bundle, "score", changed_score),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(target, method, replacement)
            response = client.post(URL + "/preview", json=data)
            assert response.status_code == 200
            result = response.json()
            assert result["seal"] == first["seal"]
            old = result["baseline"]
            assert old["actual_usage"] == first["baseline"]["actual_usage"]
            assert old["development"]["status"] == "unmeasured"
            assert old["development"]["invalid"] == len(answered)
            assert old["development"]["wrong"] is None


def test_scope_and_mutation_fail_before_launch(team, fake, monkeypatch):
    client, member, factory = team
    data, bundle, _, _ = library(client, factory, monkeypatch)
    submitted = []
    monkeypatch.setattr(optimization, "_run_in_background", submitted.append)
    assert member.post(URL + "/preview", json=data).status_code == 404
    assert grant(client, "viewer").status_code == 200
    assert member.post(URL + "/preview", json=data).status_code == 403
    first = bundle.items["q01"].model_dump()
    for patch in (
        {"goal": "  "},
        {"variant": "V0"},
        {"critical_fields": ["不可用"]},
        {"locked_test": ""},
        {"validation": "not-json"},
        {"validation": encode(dict(first, id="other", family="other"))},
        {"validation": encode(dict(first, id="other", prompt="新题", family=" COUNTER "))},
        {"validation": encode(dict(first, prompt="新题", family="other"))},
        {"max_target_calls": 13},
        {"model": "override"},
        {"api_key": "no-persist"},
    ):
        res = client.post(URL + "/preview", json={**data, **patch})
        assert res.status_code == 422, res.text
        assert not any(secret in res.text for secret in ("no-persist", first["prompt"], LIVE))
    plan = client.post(URL + "/preview", json=data).json()
    confirmed = dict(data, seal=plan["seal"], approved=True, access_token=LIVE)
    assert grant(client, "editor").status_code == 200
    assert member.post(URL + "/start", json=confirmed).status_code == 409
    for patch, status in (
        ({"goal": "another"}, 409),
        ({"variant": "V1"}, 409),
        ({"max_optimizer_calls": 65}, 409),
        ({"locked_test": data["locked_test"].replace("q08", "different")}, 409),
        ({"approved": False}, 422),
        ({"access_token": "bad"}, 403),
        ({"api_base": "https://other.invalid"}, 422),
    ):
        resp = client.post(URL + "/start", json={**confirmed, **patch})
        assert resp.status_code == status, resp.text
    assert not submitted
    with factory() as db:
        assert db.query(m.Run).count() == 1 and not db.query(m.IterationInput).count()
    assert client.post(URL + "/start", json=confirmed).status_code == 202
    assert len(submitted) == 1
    # Swapping validation with holdout is a replay even if input IDs have changed.
    swapped = dict(
        data, validation=data["locked_test"].replace("q0", "c0"), locked_test=data["validation"]
    )
    assert client.post(URL + "/preview", json=swapped).status_code == 409
    assert client.post(f"/api/runs/{submitted[0]}/start").status_code == 409
    with factory() as db:
        entry = db.query(m.EvaluationPlan).one()
        entry.result_sha = "invalid"
        db.commit()
    changed = client.post(URL + "/preview", json=data)
    assert changed.status_code == 409 and "回执" in changed.text


@pytest.mark.parametrize(("save", "repeats"), [(True, 1), (False, 1), (True, 2)])
def test_same_personal_model_only(team, monkeypatch, tmp_path, save, repeats):
    from apps.api.app import personal_models as personal
    from apps.api.app.iteration_model import workbench_model
    from packages.loop_core.llm_client import LLMProviderError
    from tests.integration.test_evaluation_personal import KEY, add

    client, member, factory = team
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOPFORGE_MODEL_VAULT_KEY", raising=False)
    monkeypatch.delenv("LOOPFORGE_EVAL_LIVE_TOKEN", raising=False)
    [api] = add(
        client, save=save, models=["alpha"], max_tokens=2300, token_param="max_completion_tokens"
    )
    calls = []

    actual_exchange = personal.exchange

    def exchange(url, key, payload, *, on_dispatch=None):
        assert key == KEY and payload["model"] == "alpha"
        assert "max_tokens" not in payload and "temperature" not in payload
        if on_dispatch:
            on_dispatch(payload["messages"][-1]["content"])
        calls.append(payload)
        return reply('{"x":1}')

    monkeypatch.setattr(personal, "exchange", exchange)
    rows = [
        encode(
            {
                "id": "case" + str(n),
                "family": str(n),
                "prompt": str(n),
                "input": {},
                "expected": {"x": 1},
                "should_trigger": True,
            }
        )
        for n in range(6)
    ]
    source = {
        "name": "检查",
        "project_id": 1,
        "original": "seed",
        "repeats": repeats,
        "apis": [api],
        "dataset": "\n".join(rows[:2]),
        "target": "prompt",
    }
    plan = client.post(AUTO + "preview", json=source).json()
    confirmation = {
        "plan_ids": plan["plan_ids"],
        "seals": plan["seals"],
        "approve_budget": plan["budget"],
    }
    assert client.post(AUTO + "runs", json=confirmation).status_code == 202
    assert worker.work_once(factory) == "completed"
    data = {
        "goal": "goal",
        "variant": "V1",
        "validation": "\n".join(rows[2:4]),
        "locked_test": "\n".join(rows[4:]),
        "max_target_calls": 40,
        "max_optimizer_calls": 8,
    }
    assert grant(client, "editor").status_code == 200
    assert member.post(URL + "/preview", json=data).status_code == 403
    preview = client.post(URL + "/preview", json=data)
    if not save:
        assert preview.status_code == 409 and "临时" in preview.text
        return
    assert preview.status_code == 200 and not preview.json()["requires_token"]
    baseline = preview.json()["baseline"]
    assert baseline["development"]["repeated_cases"] == (2 if repeats == 2 else 0)
    assert baseline["development"]["mixed_cases"] == (0 if repeats == 2 else None)
    assert baseline["development"]["valid"] == len(calls) == 2 * repeats
    assert baseline["validation"]["planned_cases"] == baseline["validation"]["missing"] == 2
    confirmed = dict(data, seal=preview.json()["seal"], approved=True)
    pending = []
    monkeypatch.setattr(optimization, "_run_in_background", pending.append)
    run = client.post(URL + "/start", json=confirmed)
    assert run.status_code == 202 and KEY not in run.text
    with factory() as db:
        config = db.get(m.Run, pending[0]).run_config
        assert KEY not in encode(config)
    asyncio.run(LoopRunner(factory).execute(pending[0]))
    assert calls[0] in calls[2 * repeats :] and calls[0]["max_completion_tokens"] == 2300
    # The personal transport still has local address checks after permissions.
    dispatched = []
    with monkeypatch.context() as mp:
        mp.setattr(personal, "exchange", actual_exchange)
        mp.setattr(personal.socket, "getaddrinfo", lambda *a, **kw: [])
        api_client = workbench_model(
            factory, config["business_iteration"], target=True, on_dispatch=dispatched.append
        )
        with pytest.raises(LLMProviderError):
            api_client.exchange(dict(calls[0], max_tokens=1))
    assert dispatched == []
    assert client.post(AUTO + "personal/" + api + "/remove").status_code == 200
    with pytest.raises(LLMProviderError):
        workbench_model(factory, config["business_iteration"]).exchange(
            dict(calls[0], max_tokens=1)
        )


def test_diagnose_before_supplements_without_provider(team, fake, monkeypatch):
    client, member, factory = team
    data, *_ = library(client, factory, monkeypatch)
    url = URL + "/baseline"
    previous = client.post(URL + "/preview", json=data).json()["baseline"]
    assert member.get(url, params={"variant": "V1"}).status_code == 404
    assert grant(client, "viewer").is_success
    monkeypatch.setattr(text, "providers", lambda: pytest.fail("looked up credentials"))
    monkeypatch.setattr(text, "send", lambda *_: pytest.fail("diagnosis called provider"))
    for variant in ("V2", "V1", "V2"):
        r = member.get(url, params={"variant": variant})
        assert r.status_code == 200, r.text
        assert "key_env" not in r.text and "locked_test" not in r.text
        result = r.json()
        assert result["authorization"]["scope"] == "site"
        assert result["validation"]["planned_cases"] == 0
        assert result["development"]["valid"] == 3
        if variant == "V2":
            assert result["development"] == previous["development"]
        else:
            assert result["development"]["wrong"] == 3
    assert client.get(url, params={"variant": "V0"}).status_code == 422
    with factory() as db:
        assert not db.query(m.IterationInput).count() and not db.query(m.IterationFamily).count()


def private_evaluation(
    team, monkeypatch, tmp_path, *, target="prompt", count=2, save=False, project=1
):
    from apps.api.app import personal_models as pm
    from tests.integration.test_evaluation_personal import KEY, add

    client, _, factory = team
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOPFORGE_MODEL_VAULT_KEY", raising=False)
    monkeypatch.delenv("LOOPFORGE_EVAL_LIVE_TOKEN", raising=False)
    [old] = add(client, save=save, models=["alpha"])
    calls = []

    def exchange(url, key, data, *, on_dispatch=None):
        if on_dispatch:
            on_dispatch(data["messages"][-1]["content"])
        calls.append((key, data))
        return reply('{"x":1}' if len(calls) % 2 else '{"x":0}')

    monkeypatch.setattr(pm, "exchange", exchange)
    rows = [
        encode(
            {
                "id": f"q{i}",
                "family": f"f{i // 2}",
                "prompt": f"行{i}",
                "input": {},
                "expected": {"x": 1},
                "should_trigger": True,
            }
        )
        for i in range(count + 24)
    ]
    task = {
        "project_id": project,
        "name": "核对",
        "original": "核对行号",
        "target": target,
        "repeats": 2,
        "apis": [old],
        "dataset": "\n".join(rows[:count]),
    }
    plan = client.post(AUTO + "preview", json=task).json()
    assert (
        client.post(
            AUTO + "runs",
            json={
                "plan_ids": plan["plan_ids"],
                "seals": plan["seals"],
                "approve_budget": plan["budget"],
            },
        ).status_code
        == 202
    )
    assert worker.work_once(factory) == "completed"
    assert len(calls) == count * 2 and all(key == KEY for key, _ in calls)
    assert (old in client.get(AUTO + "providers").text) == save
    data = {
        "goal": "检查",
        "variant": "V1",
        "validation": "\n".join(rows[count : count + 8]),
        "locked_test": "\n".join(rows[count + 8 :]),
        "max_target_calls": 200,
        "max_optimizer_calls": 48,
    }
    return data, calls


@pytest.mark.parametrize("target,minimum", [("prompt", 40), ("skill", 128)])
def test_preview_separates_spend_from_reservations(team, monkeypatch, tmp_path, target, minimum):
    client, _, factory = team
    data, calls = private_evaluation(
        team, monkeypatch, tmp_path, target=target, count=12, save=True
    )
    short = dict(data, max_target_calls=minimum + 31)
    assert client.post(URL + "/preview", json=short).status_code == 422
    result = client.post(URL + "/preview", json=dict(data, max_target_calls=minimum + 32))
    assert result.status_code == 200, result.text
    plan = result.json()
    assert plan["minimum_training_calls"] == plan["training_target_limit"] == minimum
    assert plan["acceptance_target_calls"] == 32 and plan["max_optimizer_calls"] == 48
    assert plan["max_optimizer_tokens"] == 4096
    assert plan["authorization"]["scope"] == "personal"
    usage = plan["baseline"]["actual_usage"]
    assert usage["calls"] == len(calls) == 24 and usage["micro_cny"] is None
    assert (usage["input"], usage["output"]) == (120, 48)
    with factory() as db:
        assert not db.query(m.IterationInput).count() and not db.query(m.IterationFamily).count()


@pytest.mark.parametrize("save", [True, False])
def test_renew_after_original_destruction(team, monkeypatch, tmp_path, save):
    from tests.integration.test_evaluation_personal import add

    client, member, factory = team
    data, calls = private_evaluation(team, monkeypatch, tmp_path)
    exported = client.get(RUN + "/export").json()
    assert grant(client, "editor").is_success
    assert member.get(URL + "/baseline?variant=V1").status_code == 403
    check = client.get(URL + "/baseline?variant=V1")
    assert check.status_code == 200, check.text
    dev = check.json()["development"]
    assert dev["valid"] == 4 and dev["passed"] == dev["wrong"] == 2
    assert dev["observed_cases"] == 2 and dev["observed_families"] == 1
    assert dev["mixed_cases"] == dev["repeated_cases"] == 2
    assert client.post(URL + "/preview", json=data).status_code == 409
    key = "fresh-key-local-test"
    prices = {"api_key": key, "input_cny": 1, "output_cny": 2}
    if save:
        [auth] = add(client, models=["alpha"], save=True, **prices)
    else:
        auth = pending_authorization(client, **prices)
    data["authorization_id"] = auth
    preview = client.post(URL + "/preview", json=data)
    assert preview.status_code == 200, preview.text
    assert preview.json()["authorization"]["id"] == auth and key not in preview.text
    assert preview.json()["baseline"]["development"] == dev
    assert preview.json()["baseline"]["budget_preview"]["micro_cny"] is None
    assert preview.json()["baseline"]["actual_usage"]["micro_cny"] is None
    assert preview.json()["input_cny"] == 1 and preview.json()["output_cny"] == 2
    pending = []
    monkeypatch.setattr(optimization, "_run_in_background", pending.append)
    approved = dict(data, approved=True, seal=preview.json()["seal"])
    assert member.post(URL + "/start", json=approved).status_code == 403
    assert client.post(URL + "/start", json=approved).status_code == 202
    assert len(calls) == 4 and len(pending) == 1
    assert (auth in client.get(AUTO + "providers").text) == save
    assert client.post(URL + "/start", json=approved).status_code == 409
    asyncio.run(LoopRunner(factory).execute(pending[0]))
    assert len(calls) > 4 and all(k == key for k, _ in calls[4:])
    assert calls[0][1] in [payload for _, payload in calls[4:]]
    assert client.get(RUN + "/export").json() == exported
    assert key not in client.get(f"/api/runs/{pending[0]}/report").text
    with factory() as db:
        assert bool(db.get(m.PersonalModel, auth)) == save
        assert db.query(m.EvaluationCharge).count() == 4
        assert all(key not in r.message for r in db.query(m.RunLog))
        assert key not in encode(db.get(m.Run, pending[0]).run_config)


@pytest.mark.parametrize("failure", ["start", "cancel", "expired", "revoked", "role"])
def test_single_use_renewal_aborts_safely(team, monkeypatch, tmp_path, failure):
    from datetime import timedelta

    from apps.api.app import access
    from apps.api.app import personal_models as pm
    from apps.api.app.iteration_model import workbench_model
    from packages.loop_core.llm_client import LLMProviderError

    admin, member, factory = team
    assert grant(admin, "editor").is_success
    data, calls = private_evaluation((member, admin, factory), monkeypatch, tmp_path)
    auth = pending_authorization(member)
    data["authorization_id"] = auth
    preview = member.post(URL + "/preview", json=data)
    assert preview.status_code == 200, preview.text
    approved = dict(data, approved=True, seal=preview.json()["seal"])
    pending = []

    def launch(ident):
        pending.append(ident)
        if failure == "start":
            raise RuntimeError("offline")

    monkeypatch.setattr(optimization, "_run_in_background", launch)
    response = member.post(URL + "/start", json=approved)
    assert response.status_code == (503 if failure == "start" else 202)
    [ident] = pending
    with factory() as db:
        snapshot = db.get(m.Run, ident).run_config["business_iteration"]
    if failure != "start":
        isolated = dict(data, locked_test=data["locked_test"].replace("行", "另一行"))
        assert member.post(URL + "/preview", json=isolated).status_code == 409
        assert member.post(AUTO + "personal/" + auth + "/probe").status_code == 404
        for change in ({"reservation": "wrong"}, {"project_id": 2}):
            with pytest.raises(LLMProviderError):
                workbench_model(factory, dict(snapshot, **change)).exchange(calls[0][1])
        if failure == "expired":
            with factory() as db:
                db.get(m.PersonalModel, auth).expires = access.now() - timedelta(seconds=1)
                db.commit()
        elif failure == "revoked":
            assert member.post(AUTO + "personal/" + auth + "/remove").is_success
        elif failure == "role":
            assert grant(admin, "viewer").is_success
        if failure == "cancel":

            async def interrupt(*args, **kwargs):
                raise asyncio.CancelledError

            runner = LoopRunner(factory)
            monkeypatch.setattr("packages.loop_core.runner.run_official", interrupt)
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(runner.execute(ident))
        else:
            with pytest.raises(LLMProviderError):
                workbench_model(factory, snapshot).exchange(calls[0][1])
            with pytest.raises(LLMProviderError):
                asyncio.run(LoopRunner(factory).execute(ident))
    assert len(calls) == 4
    with factory() as db:
        assert not db.get(pm.Record, auth)
        assert not db.query(m.IterationInput).filter_by(partition="locked_test").count()
        assert db.get(m.Run, ident).phase == m.RunPhase.FAILED


def pending_authorization(client, source=1, **config):
    from tests.integration.test_evaluation_personal import ENTRY

    response = client.post(
        AUTO + "personal",
        params={"source_run_id": source},
        json={**ENTRY, "models": ["alpha"], **config},
    )
    assert response.status_code == 201, response.text
    return response.json()[0]["id"]


def test_iteration_only_before_binding(team, monkeypatch, tmp_path):
    from tests.integration.test_evaluation_personal import ENTRY

    client, other, _ = team
    data, calls = private_evaluation(team, monkeypatch, tmp_path)
    assert grant(client, "editor").is_success
    second = client.post("/api/projects", json={"name": "另外项目"}).json()["id"]
    private_evaluation(team, monkeypatch, tmp_path, project=second)
    auth = pending_authorization(client)
    assert auth not in client.get(AUTO + "providers").text
    assert auth in client.get(AUTO + "providers?source_run_id=1").text
    assert auth not in client.get(AUTO + "providers?source_run_id=2").text
    assert auth not in other.get(AUTO + "providers?source_run_id=1").text
    other.base_url = "https://testserver"
    assert other.post(AUTO + "personal?source_run_id=1", json=ENTRY).status_code == 403
    assert client.post(AUTO + "personal/" + auth + "/probe").status_code == 404
    assert (
        client.post(
            "/api/runs/2/iteration/preview", json=dict(data, authorization_id=auth)
        ).status_code
        == 409
    )
    assert client.post(URL + "/preview", json=dict(data, authorization_id=auth)).is_success
    assert len(calls) == 4


def test_renewal_stale_or_wrong_configuration(team, monkeypatch, tmp_path):
    from datetime import timedelta

    from apps.api.app import access
    from apps.api.app import personal_models as pm
    from tests.integration.test_evaluation_personal import ENTRY, add

    client, member, factory = team
    data, calls = private_evaluation(team, monkeypatch, tmp_path)
    assert grant(client, "editor").is_success
    [other] = add(member, save=True, models=["alpha"])
    assert client.post(URL + "/preview", json=dict(data, authorization_id=other)).status_code == 409
    for mismatch in (
        {"base_url": "https://other.example.test/v1"},
        {"models": ["unknown"]},
        {"max_tokens": 1080},
        {"token_param": "max_completion_tokens"},
    ):
        extra = {**ENTRY, "models": ["alpha"], **mismatch}
        assert client.post(AUTO + "personal?source_run_id=1", json=extra).status_code == 409
        [invalid] = add(client, save=True, **extra)
        assert (
            client.post(URL + "/preview", json=dict(data, authorization_id=invalid)).status_code
            == 409
        )
    first, second = (pending_authorization(client) for _ in range(2))
    data["authorization_id"] = first
    plan = client.post(URL + "/preview", json=data).json()
    confirmed = dict(data, approved=True, seal=plan["seal"])
    monkeypatch.setattr(
        optimization, "_run_in_background", lambda *_: pytest.fail("unexpected run")
    )
    for patch in ({"authorization_id": second}, {"rounds": 2}, {"max_target_calls": 201}):
        assert client.post(URL + "/start", json={**confirmed, **patch}).status_code == 409
    with factory() as db:
        db.get(pm.Record, first).expires = access.now() - timedelta(minutes=1)
        db.commit()
    assert client.post(URL + "/start", json=confirmed).status_code == 409
    with factory() as db:
        assert pm.purge(db) == 1
        db.commit()
        assert not db.get(m.IterationGrant, first) and db.get(m.IterationGrant, second)
        assert not db.query(m.IterationInput).count()
    data["authorization_id"] = second
    plan = client.post(URL + "/preview", json=data).json()
    assert client.post(AUTO + "personal/" + second + "/remove").is_success
    assert (
        client.post(URL + "/start", json=dict(data, approved=True, seal=plan["seal"])).status_code
        == 409
    )
    assert len(calls) == 4


@pytest.mark.parametrize("event", ["delete", "cancel", "revoke"])
def test_abort_before_dispatch(team, monkeypatch, tmp_path, event):
    from threading import Event

    from apps.api.app import personal_models as pm
    from packages.loop_core.llm_client import LLMProviderError

    client, _, factory = team
    data, calls = private_evaluation(team, monkeypatch, tmp_path)
    auth = pending_authorization(client)
    data["authorization_id"] = auth
    plan = client.post(URL + "/preview", json=data).json()
    pending = []
    monkeypatch.setattr(optimization, "_run_in_background", pending.append)
    assert (
        client.post(URL + "/start", json=dict(data, approved=True, seal=plan["seal"])).status_code
        == 202
    )
    [ident] = pending
    dispatched = []
    resolving, resolved = Event(), Event()

    def blocked(url, key, payload, *, on_dispatch=None):
        resolving.set()
        assert resolved.wait(10)
        if on_dispatch:
            on_dispatch(payload["messages"][-1]["content"])
        dispatched.append(payload)
        return reply('{"x":1}')

    async def exercise():
        run = asyncio.create_task(LoopRunner(factory).execute(ident))
        try:
            assert await asyncio.to_thread(resolving.wait, 6)
            if event == "cancel":
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run
            else:
                assert client.post(AUTO + "personal/" + auth + "/remove").is_success
                resolved.set()
                with pytest.raises(LLMProviderError):
                    await run
        finally:
            resolved.set()

    if event == "delete":
        assert client.delete(f"/api/runs/{ident}").is_success
    else:
        monkeypatch.setattr(pm, "exchange", blocked)
        asyncio.run(exercise())
    assert not dispatched and len(calls) == 4
    with factory() as db:
        assert not db.get(pm.Record, auth) and not db.get(m.IterationGrant, auth)
        assert not db.query(m.IterationInput).filter_by(partition="locked_test").count()
        assert not db.query(m.IterationFamily).filter_by(partition="locked_test").count()


def test_diagnostic_mismatch_is_not_a_wrong_answer(site, fake, monkeypatch):
    client, factory = site
    data, *_ = library(client, factory, monkeypatch)
    base = URL + "/baseline?variant=V2"
    original = client.get(base).json()
    payload = text.payload

    def incompatible(api, task, *args, **kwargs):
        answer = payload(api, task, *args, **kwargs)
        if task.prompt == first:
            answer["temperature"] = 0.5
        return answer

    with factory() as db:
        first = json.loads(
            db.query(m.EvaluationPlan)
            .one()
            .snapshot["spec"]["files"]["dataset.jsonl"]
            .splitlines()[0]
        )["prompt"]
    monkeypatch.setattr(text, "payload", incompatible)
    altered = client.get(base).json()
    assert altered["development"]["status"] == "partial"
    assert altered["development"]["valid"] == 2 and altered["development"]["invalid"] == 1
    assert altered["actual_usage"] == original["actual_usage"]
    assert (
        client.post(URL + "/preview", json=data).json()["baseline"]["development"]
        == altered["development"]
    )
    monkeypatch.setattr(text, "payload", lambda *a, **kw: dict(payload(*a, **kw), temperature=0.5))
    unverified = client.get(base).json()["development"]
    assert unverified["status"] == "unmeasured" and unverified["wrong"] is None
    with factory() as db:
        db.query(m.EvaluationPlan).one().result_sha = "tampered"
        db.commit()
    assert client.get(base).status_code == 409
