"""Work from a real evaluation report, with a private test DB and no transport."""

import asyncio
import json

import pytest

from packages.loop_core.llm_client import LLMProviderError
from tests.integration import test_evaluation_iteration as flow

site, fake = flow.site, flow.fake


def preview(client, data):
    return client.post(flow.URL + "/preview", json=data)


def submit(client, data, plan):
    return client.post(
        flow.URL + "/start",
        json=dict(data, approved=True, seal=plan["seal"], access_token=flow.LIVE),
    )


def start(client, data, monkeypatch):
    ids = []
    monkeypatch.setattr(flow.optimization, "_run_in_background", ids.append)
    plan = preview(client, data)
    assert plan.status_code == 200, plan.text
    result = submit(client, data, plan.json())
    assert result.status_code == 202, result.text
    assert preview(client, data).status_code == 409  # Held until this run settles.
    return ids[0]


@pytest.mark.parametrize("target,minimum", [("prompt", 26), ("skill", 46)])
def test_preview_separates_acceptance_from_training(site, fake, monkeypatch, target, minimum):
    client, factory = site
    data, *_ = flow.library(client, factory, monkeypatch, target)
    refused = preview(client, dict(data, max_target_calls=minimum - 1))
    assert refused.status_code == 422 and "验收" in refused.text
    plan = preview(client, dict(data, max_target_calls=minimum)).json()
    assert plan["acceptance_target_calls"] == 12
    assert plan["training_target_limit"] == minimum - 12
    assert plan["minimum_training_calls"] == minimum - 12
    with factory() as db:
        assert not db.query(flow.m.IterationInput).count()


@pytest.mark.parametrize("mode", ["exact", "no_winner", "provider", "partial", "revoked"])
def test_holdout_lifecycle(site, fake, monkeypatch, mode):
    client, factory = site
    data, _, spec, answers = flow.library(client, factory, monkeypatch)
    data.update(max_target_calls=26, rounds=4)
    ident = start(client, data, monkeypatch)
    model = flow.ScriptedModel(spec)
    seed = answers[0]["messages"][0]["content"]
    holdout = [json.loads(x) for x in data["locked_test"].splitlines()]
    requests, sent, edits = [], [], []

    def respond(api, payload):
        messages = payload["messages"]
        if len(messages) == 1:
            edits.append(messages)
            if mode == "no_winner":
                return flow.reply("```\n" + seed + "\n```")
            return flow.reply(model.edit(1, "gepa", messages, seed))
        requests.append(payload)
        for item in holdout:
            if messages[-1]["content"].startswith(item["prompt"]):
                sent.append(item["id"])
        if mode == "provider" or (mode == "partial" and len(sent) == 1):
            raise OSError("offline provider failed")
        if mode == "revoked" and len(requests) == 14:
            mp.delenv(flow.APIS[0]["key_env"])
        return flow.reply(model.answer(payload))

    with monkeypatch.context() as mp:
        mp.setattr(flow.text, "send", respond)
        if mode in {"provider", "partial", "revoked"}:
            with pytest.raises(LLMProviderError):
                asyncio.run(flow.LoopRunner(factory).execute(ident))
        else:
            result = asyncio.run(flow.LoopRunner(factory).execute(ident))
    if mode == "exact":
        assert len(edits) == 1 and len(requests) == 26 and len(sent) == 12
        assert result["recommended_candidate_id"] is not None
    elif mode == "no_winner":
        assert result["recommended_candidate_id"] is None
    assert set(sent) == (
        {r["id"] for r in holdout}
        if mode == "exact"
        else {holdout[0]["id"]}
        if mode == "partial"
        else set()
    )
    assert preview(client, data).status_code == (409 if sent else 200)
    if mode == "partial":
        unused = "\n".join(data["locked_test"].splitlines()[1:])
        assert preview(client, dict(data, locked_test=unused)).status_code == 200
    with factory() as db:
        run = db.get(flow.m.Run, ident)
        assert set(run.run_config["locked_dispatched"]) == set(sent)


def test_thread_launch_failure_releases_holdout(site, fake, monkeypatch):
    client, factory = site
    data, *_ = flow.library(client, factory, monkeypatch)
    plan = preview(client, data).json()

    def unavailable(run_id):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(flow.optimization, "_run_in_background", unavailable)
    assert submit(client, data, plan).status_code == 503
    assert preview(client, data).status_code == 200
    with factory() as db:
        assert db.get(flow.m.Run, 2).phase == flow.m.RunPhase.FAILED
