"""Independent end-to-end check: a validation improvement can conceal a relapse."""

import json

import pytest

from apps.api.app.iteration_offline import ScriptedModel
from packages.evaluation.skill_bundle import encode
from tests.integration.test_evaluation_auto import fake as fake  # noqa: PLC0414
from tests.integration.test_evaluation_auto import site as site  # noqa: PLC0414
from tests.integration.test_iteration_validation_receipts import Model, compare


class Relapse(Model):
    def __init__(self, spec, bundle, seed):
        super().__init__(spec, bundle, seed)
        self.final_rule = next(k for k in self.spec["outputs"] if "排队中" in k)
        self.spec["edits"] = [self.spec["edits"][0], self.final_rule, *self.spec["edits"][2:]]

    def validate(self, body, item, request):
        if self.rule(body) == self.final_rule and item.id == "q05":
            return encode(self.spec["answers"]["取"])
        return ScriptedModel.answer(self, request)

    def development(self, request):
        system, query = request["messages"]
        if self.rule(system["content"]) == self.final_rule and query["content"].startswith(
            self.bundle.items["q08"].prompt
        ):
            return encode(self.spec["answers"]["放"])
        return super().development(request)


def test_real_gepa_improved_score_does_not_hide_relapse_or_holdout_harm(site, fake, monkeypatch):
    client, _ = site
    run, web, report, model = compare(site, monkeypatch, "gepa", Relapse)
    assert run["native"]["best_idx"] == web["upstream_best_index"] == 2
    assert run["calls"] == {"target": 21, "optimizer": 2}
    assert report["resource_consumption"]["target_calls"] == len(model.requests) == 33
    assert report["resource_consumption"]["optimizer_calls"] == 2
    evidence = [
        (b, w)
        for b, w in zip(run["batches"], web["batches"], strict=True)
        if b["partition"] == "validation"
    ]
    assert len(evidence) == 3
    for (batch, site_batch), expected in zip(
        evidence, [[1, 0, 0, 0], [1, 1, 0, 0], [1, 0, 1, 1]], strict=True
    ):
        assert [r["case"] for r in batch["trials"]] == ["q04", "q05", "q06", "q07"]
        assert [int(r["passed"]) for r in batch["trials"]] == site_batch["scores"] == expected
    summary = json.loads(report["summary"])
    winner = web["attempts"][1]["candidate_id"]
    assert summary["validation_winner_id"] == winner
    assert summary["locked_test_baseline_score"] == pytest.approx(2 / 6)
    assert summary["locked_test_candidate_score"] == pytest.approx(5 / 6)
    assert summary["locked_test_passed"] is False
    assert report["recommended_candidate_id"] is None
    review = client.get(f"/api/runs/2/candidates/{winner}/review")
    assert review.status_code == 200
    stats = review.json()["splits"]["holdout"]
    assert (stats["fixed"], stats["regressed"], stats["families"]) == (4, 1, 4)


@pytest.mark.parametrize("engine,cap", [("gepa", 14), ("skillopt", 34)])
def test_training_budget_stops_at_same_request_boundary(site, fake, monkeypatch, engine, cap):
    """Equal search caps. Only the site may use its separate delivery reserve."""
    import asyncio
    import subprocess

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from packages.loop_core.budget import ResourceBudgetExhausted
    from tests.integration import test_evaluation_iteration as flow
    from tests.integration.test_iteration_reservation import preview, start

    client, factory = site
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([{**flow.APIS[0], "model": "offline-script"}]))
    target = "prompt" if engine == "gepa" else "skill"
    data, bundle, spec, answered = flow.library(client, factory, monkeypatch, target)
    spec["target_limit"] = cap
    data["max_target_calls"] = cap + 12
    ident = start(client, data, monkeypatch)
    seed = answered[0]["messages"][0]["content"]
    db_engine = create_engine("sqlite://")
    flow.m.Base.metadata.create_all(db_engine)
    with Session(db_engine) as db:
        _, runs = flow.bind(db, bundle, spec)
        batches = runs[target][1]
    db_engine.dispose()
    research, website = [Relapse(spec, bundle, seed) for _ in range(2)]
    lane = flow.Lane(bundle, batches, target, engine, spec, research)
    monkeypatch.setattr(subprocess, "Popen", flow.isolated)
    replay = flow.EditorReplay(research, engine)
    with pytest.raises(
        (ResourceBudgetExhausted, ValueError), match="max_target_calls|incomplete GEPA"
    ):
        asyncio.run(lane.search())

    def respond(api, payload):
        messages = payload["messages"]
        if len(messages) == 2 and "预约办理" in messages[0]["content"]:
            return flow.reply(website.answer(payload))
        return flow.reply(replay.respond(messages))

    monkeypatch.setattr(flow.text, "send", respond)
    asyncio.run(flow.LoopRunner(factory).execute(ident))
    report = client.get(f"/api/runs/{ident}/report").json()
    search = report["candidate_comparison"]["search"]
    calls = report["resource_consumption"]
    assert not replay.pending
    assert calls["optimizer_calls"] == len(replay.edits) == lane.budget.state.calls["optimizer"]
    assert calls["target_calls"] == len(website.requests)
    assert website.requests[: len(research.requests)] == research.requests
    assert len(research.requests) == lane.budget.state.calls["target"] <= cap
    assert len(search["batches"]) == len(lane.batches)
    for b, w in zip(lane.batches, search["batches"], strict=True):
        assert [int(r["passed"]) for r in b["trials"]] == w["scores"]
    assert "max_target_calls" in report["stop_reason_detail"]
    if engine == "skillopt":
        assert not search["training_complete"] and not search["acceptance_eligible"]
        assert website.requests == research.requests
        assert preview(client, data).status_code == 200
    else:
        assert len(website.requests) == cap + 12
        assert preview(client, data).status_code == 409
