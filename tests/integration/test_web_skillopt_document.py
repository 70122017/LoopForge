"""Website SkillOpt only optimizes a SKILL.md body, while keeping the uploaded artifact."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.api.app.models import ArtifactVersion, Run
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_document import split_skill_document
from packages.loop_core.runner import LoopRunner
from packages.optimizers import skillopt_runtime
from tests.integration.test_web_skillopt import OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job, replies

HEADER = "\ufeff---\r\nname: id-format\ndescription: >\r\n  本地说明-私有标记\n---\r\n"
PINNED = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


@pytest.mark.parametrize("plain", [OLD, "---\nTitle\n---\nBody", "# Intro\r\n---\r\nBody"])
def test_plain_markdown_is_not_a_skill_header(plain):
    assert split_skill_document(plain) == ("", plain)


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_preserve_upload_verbatim(eol):
    header = eol.join(["---", "name: id-format", "description: test", "---", ""])
    body = eol.join(["", "---", "# My rule", OLD, ""])
    assert split_skill_document(header + body) == (header, body)


def test_changed_header_stops_before_request():
    run = SimpleNamespace(
        run_config={"skill_header_length": len(HEADER)},
        start_artifact_version=SimpleNamespace(content=HEADER + OLD),
    )
    candidate = SimpleNamespace(content=HEADER.replace("id-format", "id-other!") + OLD)
    with pytest.raises(ValueError, match="文件头不一致"):
        asyncio.run(LoopRunner._execute_against_cases(None, None, run, None, candidate, []))


@PINNED
def test_training_and_acceptance_receive_body_and_recommend_complete_skill(site):
    _, factory, models, execute = site
    job = business_job()
    body = "# ID formatting\r\n\n" + OLD
    job["prompt_content"] = HEADER + body
    job["optimizer"]["protected_text"] = ["本地说明-私有标记", "ID formatting"]
    models.respond = replies()
    ident, summary, report = execute(job)
    assert summary["locked_test_passed"]
    winner = report["recommended_content"]
    assert winner.startswith(HEADER) and winner.count("本地说明-私有标记") == 1
    assert "slow-rule-3" in winner
    assert "本地说明-私有标记" not in str(models.requests)
    # Verify the actual prompt formatted by the pinned upstream trainer.
    analysts = [
        r["messages"][-1]["content"]
        for r in models.requests
        if "Trajectories" in r["messages"][-1]["content"]
    ]
    assert analysts and "Task: Preserve width" in analysts[0]
    for request in analysts:
        assert "Task: train-ID" not in request
        assert "validation-ID" not in request and "locked_test-ID" not in request
    for case in job["test_cases"]:
        if case["partition"] == "train":
            assert analysts[0].count(case["question"]) == 1
    targets = [r["messages"][0]["content"] for r in models.requests if r["model"] == "target"]
    assert targets[0] == body
    assert targets[-4:] == [body, body, winner[len(HEADER) :], winner[len(HEADER) :]]
    search = report["candidate_comparison"]["search"]
    assessment = report["candidate_comparison"]["assessment"]
    assert (
        search["training_complete"] and search["upstream"]["best_origin"] == "slow_update_epoch_04"
    )
    assert assessment["delivery"]["body_sha"] == fingerprint(winner[len(HEADER) :])
    assert assessment["research"]["final_minus"]["original"]["net"] == 2
    with factory() as db:
        run = db.get(Run, ident)
        assert run.run_config["skill_header_length"] == len(HEADER)
        assert run.start_artifact_version.content == HEADER + body
        for version in search["versions"].values():
            text = db.get(ArtifactVersion, version["version_id"]).content
            assert text.startswith(HEADER)
            assert version["body_sha"] == fingerprint(text[len(HEADER) :])


@PINNED
def test_repeated_body_uses_same_evidence_without_merging_versions(site):
    _, _, models, execute = site
    job = business_job()
    job["prompt_content"] = HEADER + OLD
    respond = replies()

    def repeat_guidance(model, system, user):
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": "slow-rule-3"})
        if "Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = repeat_guidance
    _, _, report = execute(job)
    comparison = report["candidate_comparison"]
    assert "cached_validation_batch" in comparison["search"]["slow_updates"][2]
    _, *updates = comparison["assessment"]["trajectory"]["rounds"]
    assert len({step["working_version_id"] for step in updates}) == 3
    body = report["recommended_content"][len(HEADER) :]
    assert {step["working"] for step in updates} == {fingerprint(body)}
    assert all(step["working_score"] is not None for step in updates)


@PINNED
@pytest.mark.parametrize(
    "invalid",
    [
        "---\nname: id-format\ndescription: x\n---\n  ",
        "---\nname: x\nname: y\ndescription: x\n---\ntext",
        "---\nname: id-format\ndescription: x\n",
        "---\nname: id-format\ndescription: [oops\n---\ntext",
        "---\nname: id-format\ndescription: '   '\n---\ntext",
        "---\nname: id-format\n---\ntext",
    ],
)
def test_invalid_skill_stops_before_any_request(site, invalid):
    client, factory, models, _ = site
    job = business_job()
    job["prompt_content"] = invalid
    result = client.post("/api/optimization/run", json=job).json()
    assert "SKILL.md" in result["error"] and "run_id" not in result
    with factory() as db:
        assert db.query(Run).count() == 0
    assert not models.requests


@PINNED
@pytest.mark.parametrize("legacy", [True, False])
def test_legacy_skill_and_prompt_keep_original_inputs(site, legacy):
    _, factory, models, execute = site
    job = payload("skill") if legacy else business_job()
    if not legacy:
        job["artifact_type"] = "prompt"
        models.respond = replies()
    # Archived jobs only supported uniform line endings.
    job["prompt_content"] = HEADER.replace("\r\n", "\n") + OLD
    ident, _, _ = execute(job)
    with factory() as db:
        assert "skill_header_length" not in db.get(Run, ident).run_config
    assert models.requests[0]["messages"][0]["content"] == job["prompt_content"]


@PINNED
def test_body_lock_cannot_be_satisfied_by_header_alone(site):
    _, _, models, execute = site
    job = business_job()
    job["prompt_content"] = HEADER.replace("本地说明-私有标记", OLD) + OLD
    job["optimizer"]["protected_text"] = [OLD]
    respond = replies()

    def change_body(model, system, user):
        if "Failed Trajectories" in user:
            edit = {"op": "replace", "target": OLD, "content": "Modified."}
            return json.dumps({"patch": {"edits": [edit]}})
        return respond(model, system, user)

    models.respond = change_body
    _, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    assert search["interruption"]["kind"] == "protection_failed"
    assert summary["locked_test_passed"] is None and report["recommended_content"] is None
