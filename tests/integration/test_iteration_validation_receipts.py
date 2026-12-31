"""Real search and workbench reports with independent, deterministic provider doubles."""

import asyncio
import subprocess
from collections import Counter

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.api.app.iteration_offline import Lane, ScriptedModel, verify_trace
from packages.evaluation.skill_bundle import Bundle, encode
from packages.loop_core.runner import LoopRunner
from scripts.iteration_offline import EXAMPLE, bind, load
from tests.integration import test_evaluation_iteration as harness
from tests.integration.test_evaluation_auto import APIS, LIVE
from tests.integration.test_evaluation_auto import fake as fake  # noqa: PLC0414
from tests.integration.test_evaluation_auto import site as site  # noqa: PLC0414


def compare(site, monkeypatch, engine, model, *, interrupt=False):
    client, factory = site
    target = "prompt" if engine == "gepa" else "skill"
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([{**APIS[0], "model": "offline-script"}]))
    data, bundle, spec, answered = harness.library(client, factory, monkeypatch, target)
    if target == "prompt":
        spec["rounds"] = data["rounds"] = 2
        spec["edits"] = [spec["edits"][0]] * 2
    else:
        monkeypatch.setattr(subprocess, "Popen", harness.isolated)
    queued = []
    monkeypatch.setattr(optimization, "_run_in_background", queued.append)
    plan = client.post(harness.URL + "/preview", json=data)
    assert plan.status_code == 200, plan.text
    launch = client.post(
        harness.URL + "/start",
        json=dict(data, seal=plan.json()["seal"], approved=True, access_token=LIVE),
    )
    assert launch.status_code == 202, launch.text
    [run_id] = queued
    seed = answered[0]["messages"][0]["content"]
    database = create_engine("sqlite://")
    m.Base.metadata.create_all(database)
    with Session(database) as db:
        _, runs = bind(db, bundle, spec)
        lane = Lane(bundle, runs[target][1], target, engine, spec, model(spec, bundle, seed))
    database.dispose()
    replay = harness.EditorReplay(lane.model, engine)
    research = asyncio.run(lane.search())
    local = model(spec, bundle, seed)
    editors = []
    changes = [*research["edits"], *research["native"].get("cross", [])]

    def respond(api, data):
        messages = data["messages"]
        if len(messages) == 2 and "预约办理" in messages[0]["content"]:
            answer = local.answer(data)
            if interrupt and "PATCH_4" in messages[0]["content"] and local.replayed:
                return {
                    **harness.reply(answer),
                    "choices": [{"message": {"content": answer}, "finish_reason": "length"}],
                }
            return harness.reply(answer)
        prompt = [m["content"] for m in messages]
        key = encode(prompt[0] if len(prompt) == 1 else prompt)
        editors.append(key)
        return harness.reply(replay.respond(messages))

    monkeypatch.setattr(text, "send", respond)
    asyncio.run(LoopRunner(factory).execute(run_id))
    report = client.get(f"/api/runs/{run_id}/report").json()
    search = report["candidate_comparison"]["search"]
    assert not replay.pending
    assert Counter(editors) == Counter(encode(e["messages"]) for e in changes if "messages" in e)
    assert all(
        bundle.items[b.case.case].prompt not in str(editors)
        for b in lane.bindings
        if b.partition != "train"
    )
    assert local.requests[: len(lane.model.requests)] == lane.model.requests
    assert research["calls"]["target"] == len(lane.model.requests)
    for web, step in zip(search["attempts"], research["steps"], strict=True):
        assert web["feedback_sha"] == step["feedback_sha"]
        assert web["development_ids"] == step["development_ids"]
    return research, search, report, local


class Model(ScriptedModel):
    def __init__(self, spec, bundle, seed):
        super().__init__(spec)
        self.bundle = bundle
        self.seed = seed
        self.visits = Counter()
        self.requests = []
        self.valid = {
            item.prompt: item
            for item in bundle.items.values()
            if spec["families"][item.family] == "validation"
        }

    def answer(self, request):
        self.requests.append(request)
        system, question = request["messages"]
        prompt = question["content"].split("\n")[0]
        if prompt in self.valid:
            item = self.valid[prompt]
            self.visits[system["content"], item.id] += 1
            return self.validate(system["content"], item, request)
        return self.development(request)

    def development(self, request):
        return super().answer(request)

    def validate(self, body, item, request):
        if body != self.seed and item.id == "q05" and self.visits[body, item.id] == 1:
            return encode(self.spec["answers"]["取"])
        return super().answer(request)


def test_gepa_same_proposal_new_validation(site, fake, monkeypatch):
    run, web, report, model = compare(site, monkeypatch, "gepa", Model)
    assert model.visits[run["versions"]["1"], "q05"] == 2
    assert web["metric_calls"] == run["native"]["metric_calls"] == 24
    assert (web["upstream_best_index"], run["native"]["best_idx"], run["calls"]["target"]) == (
        2,
        2,
        18,
    )
    assert run["milestones"]["final"] == 2
    assert run["versions"]["1"] == run["versions"]["2"] == report["recommended_content"]
    # Both proposals have the same parent and body. They share one locked
    # comparison even though their validation observations are different.
    first, second = (entry["attribution"] for entry in web["attempts"])
    assert first == second and first["status"] == "measured"
    assert first["restored"] == first["lost_repairs"] == 0
    assert sum(first["counts"].values()) == 6
    assert run["calls"] == {"target": 18, "optimizer": 2}
    assert run["validation_cache_hits"] == 0 and run["reused"] == 6
    assert len(model.requests) == 18 + 12
    assert (
        [a["parent_index"] for a in web["attempts"]]
        == [s["parent"] for s in run["steps"]]
        == [0, 0]
    )
    assert [s["decision"] for s in run["steps"]] == ["accepted_into_pool"] * 2
    for i, (step, attempt) in enumerate(zip(run["steps"], web["attempts"], strict=True), 1):
        assert attempt["decision"] == step["decision"]
        index = step["validation_batch"]
        assert index == attempt["validation_batch"] == 3 * i
        assert sum(step["validation"].values()) == i
        assert list(step["validation"].values()) == web["batches"][index]["scores"]
        assert not any(t["reused"] for t in run["batches"][index]["trials"])
    assert web["batches"][4]["source_batch"] == 1
    assert web["batches"][5]["source_batch"] == 2
    for index in (4, 5):
        assert run["batches"][index]["source_batch"] == index - 3
    run["steps"][0]["validation_batch"] = run["steps"][1]["validation_batch"]
    with pytest.raises(ValueError, match="validation"):
        verify_trace(run, run["steps"][0]["development_ids"])


class Retest(Model):
    replayed = False

    def development(self, request):
        return "{}"

    def validate(self, body, item, request):
        self.replayed = self.visits[body, item.id] > 1
        if body == self.seed or ("PATCH_4" in body and not self.replayed):
            return self.bundle.reference(item)
        return "{}"

    def edit(self, step, stage, messages, parent):
        if stage == "analyst":
            return encode({"patch": {"edits": [{"op": "append", "content": f"PATCH_{step}"}]}})
        if stage == "slow_update":
            return encode({"slow_update_content": f"SLOW_{step}" if step < 4 else ""})
        return super().edit(step, stage, messages, parent)


@pytest.mark.parametrize("interrupt", [False, True])
def test_skillopt_gate_survives_final_retest(site, fake, monkeypatch, interrupt):
    run, web, report, model = compare(site, monkeypatch, "skillopt", Retest, interrupt=interrupt)
    step, attempt = run["steps"][-1], web["attempts"][-1]
    gate = [e["detail"] for e in run["events"] if e["event"] == "gate"][-1]
    assert (
        gate["score"] == 1
        and gate["action"] == step["decision"] == attempt["upstream_action"] == "accept"
    )
    assert attempt["decision"] == "accepted" and not report["recommended_candidate_id"]
    assert run["native"]["best_origin"] == "initial_skill"
    assert run["native"]["current_origin"] == "step_0004"
    assert run["native"]["trace"]["final_selection_hard"] == 0
    gate_scores = web["batches"][attempt["validation_batch"]]["scores"]
    assert (set(step["validation"].values()), set(gate_scores)) == ({1}, {1})
    index = step["validation_batch"]
    assert index == attempt["validation_batch"]
    assert web["batches"][index]["scores"] == [1] * 4
    assert not attempt["from_original"]["validation"]["regressed"]
    assert len(attempt["validation"]["fixed"]) == 4
    candidate = next(
        c
        for c in report["candidate_comparison"]["candidates"]
        if c["candidate_id"] == attempt["candidate_id"]
    )
    assert candidate["composite_score"] == 1
    if interrupt:
        assert not web["training_complete"] and not web["acceptance_eligible"]
        assert web["interruption"]["kind"] == "incomplete_rollout"
        assert "upstream" not in web and "final_validation_batch" not in attempt
        return
    assert web["upstream"]["best_origin"] == "initial_skill"
    final = web["upstream"]["final_validation_batch"]
    assert final == run["native"]["final_validation_batch"] == attempt["final_validation_batch"]
    assert index < final and web["batches"][final]["scores"] == [0] * 4
    assert (
        run["batches"][index]["body_sha"] == run["batches"][final]["body_sha"] == step["body_sha"]
    )
    assert not any(t["passed"] for t in run["batches"][final]["trials"])
    assert len(model.requests) == run["calls"]["target"]
    bad_best = dict(run["native"], best_validation_batch=final)
    with pytest.raises(ValueError, match="validation"):
        verify_trace(dict(run, native=bad_best), sorted(step["development_ids"]))
    client, factory = site
    review_url = f"/api/runs/{report['run_id']}/candidates/{attempt['candidate_id']}/review"
    response = client.get(review_url)
    assert response.status_code == 200, response.text
    review = response.json()
    assert review["splits"]["validation"]["candidate"]["correct"] == 4
    assert "末次复验 0/4" in review["note"]
    for row in review["rows"]:
        if row["split"] == "validation":
            assert row["candidate"]["passed"] is True
            assert row["final_validation"]["passed"] is False
        else:
            assert "final_validation" not in row
    # A repeated execution cannot be discarded if the recorded pair is ambiguous.
    web["batches"][index]["execution_ids"][0] = web["batches"][final]["execution_ids"][0]
    with factory() as db:
        db.get(m.Report, report["id"]).candidate_comparison = report["candidate_comparison"]
        db.commit()
    assert client.get(review_url).status_code == 409
    run["native"]["final_validation_batch"] = index
    with pytest.raises(ValueError, match="validation"):
        verify_trace(run, sorted(step["development_ids"]))


class Exact(Model):
    def development(self, request):
        return "X"

    def validate(self, body, item, request):
        return "X"


@pytest.mark.parametrize("promote", [False, True])
def test_skillopt_final_promotion_or_native_cache_hit(site, fake, monkeypatch, promote):
    class Promotion(Retest):
        def validate(self, body, item, request):
            if body == self.seed:
                passed = promote and item.id != "q04"
            else:
                passed = "PATCH_4" in body and (
                    self.visits[body, item.id] == 2 or item.id in {"q04", "q05"}
                )
            return self.bundle.reference(item) if passed else "{}"

    run, web, report, model = compare(site, monkeypatch, "skillopt", Promotion)
    native, upstream = run["native"], web["upstream"]
    assert native["best_origin"] == upstream["best_origin"] == "step_0004"
    assert native["final_validation_reused"] == upstream["final_validation_reused"] == (not promote)
    step, attempt = run["steps"][-1], web["attempts"][-1]
    assert (
        step["decision"]
        == attempt["upstream_action"]
        == ("accept" if promote else "accept_new_best")
    )
    assert sum(step["validation"].values()) == 2
    gate = step["validation_batch"]
    final = native["final_validation_batch"]
    assert gate == attempt["validation_batch"] and (gate != final) == promote
    assert final == upstream["best_validation_batch"] == native["best_validation_batch"]
    assert model.visits[run["versions"]["4"], "q04"] == 1 + int(promote)
    assert sum(web["batches"][gate]["scores"]) == 2
    assert sum(web["batches"][final]["scores"]) == (4 if promote else 2)
    assert report["candidate_comparison"]["candidates"][-1]["composite_score"] == (
        1 if promote else 0.5
    )


@pytest.mark.parametrize("engine", ["skillopt", "gepa"])
def test_exact_reference_survives_official_reflection(site, fake, monkeypatch, tmp_path, engine):
    bundle, spec = load(EXAMPLE)
    spec["critical"] = []
    (tmp_path / "config.yaml").write_text(
        (EXAMPLE / "config.yaml").read_text().replace("grader: json", "grader: exact")
    )
    (tmp_path / "SKILL.md").write_text(bundle.skill)
    (tmp_path / "dataset.jsonl").write_text(
        "\n".join(
            encode({**r.model_dump(), "expected": "  X " if r.id == "q01" else "\tY\n"})
            for r in bundle.items.values()
        )
    )
    monkeypatch.setattr(harness, "load", lambda _: (Bundle(tmp_path), spec))
    run, web, _, _ = compare(site, monkeypatch, engine, Exact)
    actual = run["edits"][0]["messages"]
    prompt = actual if isinstance(actual, str) else actual[-1]
    assert '"  X "' in prompt and '"X"' in prompt
    assert '"\\tY\\n"' in prompt
    assert not any(t["passed"] for t in run["batches"][1]["trials"])
    assert web["batches"][1]["scores"] == [0] * 3
