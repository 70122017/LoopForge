"""Same scripted revisions through the HTTP site and the research adapters."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from apps.api.app.iteration_offline import ScriptedModel, request_body
from apps.api.app.models import Candidate
from packages.evaluation.comparison import fingerprint
from packages.optimizers import OptimizerPlan, execution
from scripts.iteration_offline import EXAMPLE, load, simulate
from tests.integration.test_iteration_batch_history import lane_for
from tests.integration.test_web_skillopt import payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job


def _consume_edit(replies, system):
    # SkillOpt runs the failure and success analysts concurrently. Never match
    # across a merge, a sequential edit, or the next training step.
    step, stage = replies[0][:2]
    for i, (current, role, expected, _) in enumerate(replies):
        if i and (stage != "analyst" or (current, role) != (step, stage)):
            break
        if system == expected:
            return replies.pop(i)[3]
    pytest.fail(f"Unexpected edit request in step {step}, stage {stage}")


def test_parallel_replay_preserves_serial_and_round_boundaries():
    replies = [
        (1, "analyst", "success", "keep"),
        (1, "analyst", "failure", "fix"),
        (1, "merge", "merge", "both"),
        (1, "analyst", "next batch", "check"),
        (2, "analyst", "failure", "another fix"),
    ]
    assert _consume_edit(replies, "failure") == "fix"
    for wrong in ("failure", "merge", "next batch"):
        with pytest.raises(pytest.fail.Exception):
            _consume_edit(replies, wrong)
    assert _consume_edit(replies, "success") == "keep"
    assert _consume_edit(replies, "merge") == "both"
    with pytest.raises(pytest.fail.Exception):
        _consume_edit(replies, "failure")
    assert _consume_edit(replies, "next batch") == "check"
    assert _consume_edit(replies, "failure") == "another fix"
    assert not replies


def test_default_skillopt_same_rollouts_and_gate_through_both_entries(site, tmp_path):
    """The legacy three-step parity fixture below cannot verify official epochs."""
    _, factory, models, execute = site
    lane = lane_for(tmp_path)
    # Give both entry points identical scripted editing responses. This checks
    # the adapters, not the quality or equivalence of their reflection evidence.
    replies = []
    edit = lane.model.edit

    def record(step, stage, messages, parent):
        response = edit(step, stage, messages, parent)
        replies.append((step, stage, messages[0], response))
        return response

    lane.model.edit = record
    run = asyncio.run(lane.search())
    bundle = lane.bundle
    header = bundle.skill[: bundle.skill.index("\n---\n") + 5]
    body = business_job()
    seed = lane.versions[0]
    body.update(
        prompt_content=header + seed,
        optimization_goal=lane.goal,
        grader={"kind": bundle.config.grader},
        test_cases=[],
    )
    hidden = set()
    for binding in lane.bindings:
        uid = binding.case.case
        item = bundle.items[uid]
        question = request_body(bundle, "skill", seed, uid)["messages"][-1]["content"]
        if binding.partition != "train":
            hidden.add(item.prompt)
        body["test_cases"].append(
            {
                "partition": binding.partition,
                "family_id": item.family,
                "question": question,
                "expected_answer": bundle.reference(item),
            }
        )

    def replay(model, system, user):
        if model == "target":
            assert not system.startswith("---")
            return lane.model.answer({"messages": [{"content": system}, {"content": user}]})
        assert not any(text in user for text in hidden)
        return _consume_edit(replies, system)

    models.respond = replay
    _, summary, report = execute(body)
    search = report["candidate_comparison"]["search"]
    assert not replies and search["training_complete"]
    native = run["native"]
    for key in ("recipe", "best_origin", "current_origin"):
        assert search["upstream"][key] == native[key]
    assert search["upstream"]["trace"]["epochs"] == native["trace"]["epochs"]
    assert [row.get("upstream_action", "skip") for row in search["attempts"]] == [
        row["decision"] for row in run["steps"]
    ]
    assert {key: row["body_sha"] for key, row in search["versions"].items()} == {
        key: fingerprint(run["versions"][str(origin)]) for key, origin in native["origins"].items()
    }
    with factory() as db:
        winner = db.get(Candidate, summary["validation_winner_id"])
        assert winner.artifact_version_id == search["versions"][native["best_origin"]]["version_id"]
        assert (
            winner.artifact_version.content
            == header + run["versions"][str(run["milestones"]["final"])]
        )


@pytest.fixture(scope="module")
def simulated(tmp_path_factory):
    plan = asyncio.run(simulate(EXAMPLE))
    folder = tmp_path_factory.mktemp("unified") / "simulation"
    asyncio.run(simulate(EXAMPLE, folder, plan["seal"]))
    return json.loads((folder / "training.json").read_text())


@pytest.mark.parametrize("kind,engine", [("prompt", "gepa"), ("skill", "skillopt")])
def test_site_and_simulation_follow_same_revisions(site, simulated, kind, engine, monkeypatch):
    _, factory, models, run = site
    bundle, spec = load(EXAMPLE)
    model = ScriptedModel(spec)
    lane = simulated[kind][engine]
    versions = lane["versions"]
    development, hidden = set(), set()
    cases = []
    for uid, item in bundle.items.items():
        split = spec["families"][item.family]
        question = request_body(bundle, kind, versions["0"], uid)["messages"][-1]["content"]
        (development if split == "train" else hidden).add(item.prompt)
        cases.append(
            {
                "partition": split,
                "family_id": item.family,
                "question": question,
                "expected_answer": bundle.reference(item),
            }
        )

    parents = []
    seen = []
    execute = execution.execute

    async def watch(job):
        seen.append(type(job))
        return await execute(job)

    def reply(self, request):
        body = json.loads(request.content)
        messages = [m["content"] for m in body["messages"]]
        if body["model"] == "target":
            content = model.answer(body)
        else:
            prompt = "\n".join(messages)
            assert not any(t in prompt for t in hidden)
            if "update-size controller" in messages[0]:
                stage = "lr_autonomous"
            elif "Successful Trajectories" in prompt:
                stage = "analyst"
            else:
                stage = "gepa" if engine == "gepa" else "analyst"
                parent = next(v for v in versions.values() if v in prompt)
                parents.append(parent)
                assert any(t in prompt for t in development)
            content = model.edit(len(parents), stage, messages, parents[-1] if parents else None)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    monkeypatch.setattr(execution, "execute", watch)
    monkeypatch.setattr(type(models), "__call__", reply)
    body = payload(kind, rounds=3)
    body.update(
        prompt_content=versions["0"],
        optimization_goal=spec["goal"],
        test_cases=cases,
        grader={"kind": "json"},
        optimizer_seed=spec["seed"],
    )
    if engine == "gepa":
        body["optimizer"] = {"engine": engine, "selection": "current_best"}
        body["optimizer"].update(
            defer_locked=True,
            acceptance_budget={"max_target_calls": 96, "max_tokens": 10000, "max_seconds": 60},
        )
    body["optimizer"].update(max_target_calls=48, max_optimizer_calls=18)
    ident, _, report = run(body)
    with factory() as db:
        proposals = (
            db.query(Candidate).filter_by(run_id=ident).order_by(Candidate.round_number).all()
        )
        assert [c.artifact_version.content for c in proposals] == [
            versions[str(i)] for i in (1, 2, 3)
        ]
        assert [c.parent_candidate_id for c in proposals] == [
            None,
            proposals[0].id,
            proposals[0].id,
        ]
    assert seen == [execution.SkillOpt if engine == "skillopt" else execution.Gepa]
    assert parents == [versions[str(s["parent"])] for s in lane["steps"]]
    search = report["candidate_comparison"]["search"]
    if engine == "gepa":
        assert report["recommended_content"] is None  # Deferred acceptance
        assert [a["pool_index"] for a in search["attempts"]] == [
            s["pool_index"] for s in lane["steps"]
        ]
        assert search["upstream_best_index"] == lane["native"]["best_idx"]
    else:
        assert report["recommended_content"] == versions[str(lane["milestones"]["final"])]
        assert [a["upstream_action"] for a in search["attempts"]] == [
            s["decision"] for s in lane["steps"]
        ]
        assert search["upstream"]["best"] == lane["native"]["best"]


@pytest.mark.parametrize(
    "malformed",
    [
        [],
        [{"id": "1", "hard": 1, "soft": 1}],
        [{"id": "0", "hard": 1, "soft": 1, "reference_text": "secret"}],
        [{"id": "0", "hard": 1, "soft": "secret"}],
    ],
)
def test_no_incomplete_or_leaking_validation_result(malformed):
    async def worker(config, handle):
        assert config["official_gate"] and config["validation_count"] == 1
        return await handle({"event": "rollout", "partition": "validation"})

    async def reply(event):
        return malformed

    job = execution.SkillOpt(
        prompt="initial",
        train=["a"],
        validation=["v"],
        rounds=1,
        seed=42,
        handle=reply,
        worker=worker,
    )
    with pytest.raises(ValueError, match="验证回执"):
        asyncio.run(execution.execute(job))
    for train in ([], ["v"], ["a", "a"]):
        with pytest.raises(ValueError, match="分区"):
            asyncio.run(execution.execute(replace(job, train=train)))


def test_gepa_validation_only_passes_scores(monkeypatch):
    async def eval_batch(attempt, content, ids, training):
        return ["answer"], [1.0]

    async def check(**kwargs):
        evaluate = kwargs["evaluate"]
        assert await evaluate(None, "a", ["v"], False) == ([None], [1.0])
        assert await evaluate(None, "a", ["t"], True) == (["answer"], [1.0])
        return SimpleNamespace(candidates=[{}], best_idx=0), [], "max_rounds"

    monkeypatch.setattr(execution.official_gepa, "search", check)
    job = execution.Gepa(
        prompt="a",
        train=[("t", ("question", "reference"))],
        validation=["v"],
        seed=0,
        plan=OptimizerPlan(engine="gepa", selection="current_best"),
        budget=None,
        goal="",
        evaluate=eval_batch,
        reflect=None,
    )
    assert asyncio.run(execution.execute(job)).pool == [0]
    with pytest.raises(ValueError, match="分区"):
        asyncio.run(execution.execute(replace(job, train=job.train * 2)))
