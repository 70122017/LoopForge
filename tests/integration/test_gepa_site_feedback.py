"""Compare real GEPA requests through the website and the research adapter offline."""

import asyncio
import json
import shutil

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models as m
from apps.api.app.iteration_offline import Lane, ScriptedModel, request_body
from packages.evaluation.skill_bundle import Bundle, encode, parse
from packages.loop_core.runner import LoopRunner
from scripts.iteration_offline import EXAMPLE, bind
from tests.integration.test_web_gepa import payload
from tests.integration.test_web_gepa import web as web  # noqa: PLC0414


def library_job(web, root=EXAMPLE, *, target_limit=48):
    pytest.importorskip("gepa")
    client, factory, _, _ = web
    bundle = Bundle(root)
    spec = parse((root / "simulation.json").read_text())
    # Four development cases expose the old three-case cap. The last round
    # sees a perfect parent and must not generate an extra reflection.
    spec["families"]["branch"] = "train"
    spec["rounds"] = 4
    spec["target_limit"] = target_limit
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    with Session(engine) as db:
        _, runs = bind(db, bundle, spec)
        lane = Lane(bundle, runs["prompt"][1], "prompt", "gepa", spec, ScriptedModel(spec))
    engine.dispose()

    body = payload(selection="current_best", defer_locked=False, max_target_calls=target_limit)
    seed = lane.versions[0]
    body.update(
        prompt_content=seed,
        optimization_goal=lane.goal,
        grader={"kind": bundle.config.grader},
        optimizer_seed=lane.seed,
        max_rounds=lane.rounds,
        test_cases=[
            {
                "question": request_body(bundle, "prompt", seed, uid)["messages"][-1]["content"],
                "expected_answer": bundle.reference(item),
                "partition": spec["families"][item.family],
                "family_id": item.family,
            }
            for uid, item in bundle.items.items()
        ],
    )
    ident = client.post("/api/optimization/run", json=body).json()["run_id"]
    # Exercise the adapter from the persisted business snapshot. The workbench
    # conversion and its authorizations are covered separately.
    with factory() as db:
        run = db.get(m.Run, ident)
        cases = db.query(m.TestCase).order_by(m.TestCase.id).all()
        case_ids = {str(c.id): uid for c, uid in zip(cases, bundle.items, strict=True)}
        run.run_config = {
            **run.run_config,
            "business_iteration": {
                "source_run_id": 100,
                "variant": "V1",
                "target": "prompt",
                "grader": bundle.config.grader,
                "critical_fields": spec["critical"],
                "case_ids": case_ids,
            },
        }
        db.commit()
    return lane, ident, case_ids


def replay_models(web, monkeypatch, answer, edits=()):
    _, _, transport, _ = web
    replies = iter(row["response"] for row in edits)

    def replay(self, request):
        assert request.url.host == "offline.invalid"
        data = json.loads(request.content)
        self.requests.append((data["model"], data["messages"]))
        if data["model"] == "target":
            assert data["temperature"] == 0 and data["max_tokens"] == 1024
            reply = answer(data)
        else:
            reply = next(replies)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    monkeypatch.setattr(type(transport), "__call__", replay)


@pytest.mark.parametrize("grader", ["json", "strict_json"])
def test_gepa_target_and_reflection_messages_match_research(web, monkeypatch, tmp_path, grader):
    client, factory, transport, _ = web
    root = shutil.copytree(EXAMPLE, tmp_path / "library")
    config = root / "config.yaml"
    config.write_text(config.read_text().replace("grader: json", f"grader: {grader}"))
    lane, ident, case_ids = library_job(web, root)
    research = []
    answer = lane.model.answer
    edit = lane.model.edit

    def record_answer(data):
        research.append(("target", data["messages"]))
        return answer(data)

    def record_edit(step, stage, messages, parent):
        turns = [{"role": "user", "content": messages}] if isinstance(messages, str) else messages
        research.append(("optimizer", turns))
        return edit(step, stage, messages, parent)

    lane.model.answer = record_answer
    lane.model.edit = record_edit
    run = asyncio.run(lane.search())
    replay_models(web, monkeypatch, answer, run["edits"])
    asyncio.run(LoopRunner(factory).execute(ident))
    report = client.get(f"/api/runs/{ident}/report").json()
    search = report["candidate_comparison"]["search"]
    assert search["batch_protocol"] == "full_epoch_v1"
    assert search["metric_calls"] == run["native"]["metric_calls"] == 37
    assert search["upstream_best_index"] == run["native"]["best_idx"] == 2
    assert transport.requests[: len(research)] == research
    hidden = [b.case.case for b in lane.bindings if b.partition == "locked_test"]
    assert transport.requests[len(research) :] == [
        ("target", request_body(lane.bundle, "prompt", lane.versions[i], uid)["messages"])
        for i in (0, run["milestones"]["final"])
        for uid in hidden
    ]
    reflections = [turns for model, turns in transport.requests if model == "optimizer"]
    assert len(reflections) == 3
    assert "correct_fields" in str(reflections[0]) and "errors" in str(reflections[0])
    assert "consecutive_failures" in str(reflections[1])
    assert "gained_fields" in str(reflections[1])
    for uid, item in lane.bundle.items.items():
        assert (item.prompt in str(reflections)) == (uid in lane.train)

    attempts = search["attempts"]
    assert [r["cached_answers"] for r in attempts] == [0, 4, 4, 4]
    assert [
        row["reflection_usage"]["request_sha"] for row in attempts if row["reflection_usage"]
    ] == [edit["request_sha"] for edit in run["edits"]]
    for actual, expected in zip(attempts, run["steps"], strict=True):
        for key in (
            "feedback_sha",
            "progress_sha",
            "development_progress",
            "development_ids",
            "decision",
            "pool_index",
        ):
            assert actual[key] == expected[key]
        assert [case_ids[str(i)] for i in actual["training_ids"]] == expected["development_ids"]
        batch = search["batches"][actual["development_batch"]]
        if actual["cached_answers"]:
            source = search["batches"][batch["source_batch"]]
            assert source["body_sha"] == batch["body_sha"]
            executions = dict(zip(source["case_ids"], source["execution_ids"], strict=True))
            assert batch["execution_ids"] == [executions[i] for i in batch["case_ids"]]
    counts = report["resource_consumption"]["budget"]["calls"]
    assert counts == {"target": run["calls"]["target"] + 2 * len(hidden), "gepa_reflect": 3}
    assert report["resource_consumption"]["total_tokens"] == len(transport.requests) * 7


@pytest.mark.parametrize("cap", [40, 44])
def test_four_full_rounds_at_cached_parent_capacity(web, tmp_path, cap):
    root = shutil.copytree(EXAMPLE, tmp_path / "library")
    dataset = root / "dataset.jsonl"
    extra = dict(
        parse(dataset.read_text().splitlines()[4]), id="extra", prompt="再核对一条假日预约"
    )
    with dataset.open("a") as out:
        out.write(encode(extra) + "\n")
    lane, _, _ = library_job(web, root, target_limit=cap)
    assert len(lane.train) == len(lane.valid) == 4
    answers = {}
    for split in (lane.train, lane.valid):
        for i, uid in enumerate(split):
            msg = lane.request(lane.versions[0], uid)["messages"][-1]["content"]
            answers[msg] = (i, lane.bundle.reference(lane.bundle.items[uid]))

    def answer(data):
        source, question = data["messages"]
        version = int(source["content"].split("稿号")[-1][0]) if "稿号" in source["content"] else 0
        i, expected = answers[question["content"]]
        return expected if i < version else "{}"

    lane.model.answer = answer
    lane.model.edit = lambda step, *_: f"```\n稿号{step}\n```"
    result = asyncio.run(lane.search())
    assert result["native"]["stop"] == "max_rounds"
    assert result["native"]["best_idx"] == 4
    assert result["calls"]["target"] == 40
    assert len(result["edits"]) == 4


def test_gepa_reserves_full_business_batch_before_any_development_call(web, monkeypatch):
    client, factory, transport, _ = web
    lane, ident, _ = library_job(web, target_limit=13)  # 3 + 2 * 4 + 3 needs 14.

    replay_models(web, monkeypatch, lane.model.answer)
    asyncio.run(LoopRunner(factory).execute(ident))
    report = client.get(f"/api/runs/{ident}/report").json()
    assert not report["candidate_comparison"]["search"]["attempts"]
    assert report["stop_reason_detail"] == "budget_exhausted:max_target_calls"
    assert transport.requests == [
        ("target", request_body(lane.bundle, "prompt", lane.versions[0], uid)["messages"])
        for uid in lane.valid
    ]


def test_first_repair_relapse_reaches_editor_without_changing_selection(web, monkeypatch, tmp_path):
    client, factory, transport, _ = web
    root = shutil.copytree(EXAMPLE, tmp_path / "library")
    spec_file = root / "simulation.json"
    spec = parse(spec_file.read_text())
    # Let draft 2 win by fixing more pending reservations than it harms.
    spec["outputs"][spec["edits"][1]] = {"可领取": "放", "排队中": "等", "*": "取"}
    spec_file.write_text(encode(spec))
    dataset = root / "dataset.jsonl"
    pending = parse(dataset.read_text().splitlines()[2])
    with dataset.open("a") as stream:
        for n in range(3):
            stream.write(encode(dict(pending, id=f"extra{n}", prompt=f"第 {n} 次排队询问")) + "\n")

    lane, ident, _ = library_job(web, root, target_limit=60)
    run = asyncio.run(lane.search())
    replay_models(web, monkeypatch, lane.model.answer, run["edits"])
    asyncio.run(LoopRunner(factory).execute(ident))
    report = client.get(f"/api/runs/{ident}/report").json()
    search = report["candidate_comparison"]["search"]
    assert search["upstream_best_index"] == run["native"]["best_idx"] == 3
    third = search["attempts"][2]
    assert third["parent_index"] == 2
    assert third["development_progress"] == run["steps"][2]["development_progress"]
    changes = third["development_progress"]["by_case"]
    assert changes["q01"]["critical_losses"] == ["通知"]
    assert changes["q02"]["first_repair_relapsed"]
    assert changes["q02"]["vs_previous"]["harmed"]
    prompts = [turns[0]["content"] for model, turns in transport.requests if model == "optimizer"]
    assert prompts[2] == run["edits"][2]["messages"]
    assert all(encode(change) in prompts[2] for change in changes.values())
