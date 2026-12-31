"""Exercise the website's actual API, database and pinned SkillOpt worker without model calls."""

import json

import pytest

from apps.api.app.models import Candidate, Run
from packages.optimizers import skillopt_runtime
from tests.integration.test_web_skillopt import OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414

pytestmark = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


def business_job():
    job = payload("skill")
    job.pop("max_rounds")
    job["optimizer"] = {"engine": "skillopt"}
    job["max_candidates_per_round"] = 1
    return job


def replies(*, empty_slow=False):
    updates = 0
    patches = 0

    def respond(model, system, user):
        nonlocal updates, patches
        if model == "target":
            n = int(user.split("-")[-1])
            ok = "slow-rule-3" in system or ("edit-" in system and "-A-" in user)
            return f"{n:03}" if ok else str(n)
        assert "locked_test-ID" not in user and "validation-ID" not in user
        if "## Previous Optimizer Meta Skill" in user:
            assert "train-ID" in user
            return json.dumps({"meta_skill_content": f"teacher-note-{updates}"})
        if "## Previous Slow Update Guidance" in user:
            assert "train-ID" in user
            updates += 1
            return json.dumps({"slow_update_content": "" if empty_slow else f"slow-rule-{updates}"})
        if "Failed Trajectories" in user:
            assert "train-ID" in user and "Hidden Reference" in user
            patches += 1
            return json.dumps(
                {"patch": {"edits": [{"op": "append", "content": f"edit-{patches}"}]}}
            )
        if "Successful Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        raise AssertionError(user[:200])

    return respond


def test_site_default_schedule_and_frozen_winner(site):
    _, factory, models, execute = site
    job = business_job()
    models.respond = replies()
    ident, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    upstream = search["upstream"]
    assert summary["optimizer_seed"] == 42
    assert search["training_complete"] and search["profile"] == "official_defaults"
    assert search["review_protocol"] == "official_defaults_v1"
    assert search["upstream_revision"] == skillopt_runtime.REVISION
    assert upstream["recipe"]["num_epochs"] == 4
    assert upstream["recipe"]["batch_size"] == 40
    assert upstream["recipe"]["merge_batch_size"] == 8
    assert upstream["recipe"]["lr_scheduler"] == "cosine"
    epochs = upstream["trace"]["epochs"]
    assert [e["edit_budget"] for e in epochs] == [[4], [3], [2], [2]]
    assert [e["slow_pairs"] for e in epochs] == [0, 4, 4, 4]
    assert [e["meta_generated"] for e in epochs] == [False, True, True, True]
    assert [e["meta_used"] for e in epochs] == [False, False, True, True]
    assert all(sorted(e["batches"][0]) == list(range(4)) for e in epochs)
    assert upstream["best_origin"] == "slow_update_epoch_04"
    assert summary["locked_test_passed"]
    assert "slow-rule-3" in report["recommended_content"]
    assert not any(
        "teacher-note-" in r["messages"][0]["content"]
        for r in models.requests
        if r["model"] == "target"
    )
    assert not any("update-size controller" in r["messages"][0]["content"] for r in models.requests)
    assert all("locked_test-ID" in r["messages"][-1]["content"] for r in models.requests[-4:])
    assert all("locked_test-ID" not in r["messages"][-1]["content"] for r in models.requests[:-4])
    with factory() as db:
        stored = db.get(Run, ident)
        assert (
            stored.max_rounds == 4
            and stored.run_config["optimizer"]["skillopt_profile"] == "official_defaults"
        )
        winner = db.get(Candidate, summary["validation_winner_id"])
        assert winner.artifact_version_id == upstream["best_version_id"]
        assert winner.mutation_strategy == "skillopt_slow_update"
        assert winner.parent_candidate_id == search["slow_updates"][-2]["candidate_id"]
        assert winner.artifact_version.parent_version_id == search["slow_updates"][-2]["version_id"]
        assert search["attempts"][1]["parent_version_id"] == search["slow_updates"][0]["version_id"]
        assert search["attempts"][0]["upstream_action"] == "accept_new_best"


def test_reject_insufficient_steps_before_start(site):
    client, factory, models, _ = site
    job = business_job()
    job["max_rounds"] = 3
    created = client.post("/api/optimization/run", json=job).json()
    assert "4 个普通步" in created["error"]
    with factory() as db:
        assert not models.requests and db.query(Run).count() == 0


def test_source_must_be_present_and_verified_before_new_job(site, monkeypatch, tmp_path):
    client, factory, models, _ = site
    path = tmp_path / "missing.zip"
    monkeypatch.setattr(skillopt_runtime, "ARCHIVE", path)
    for error in ("缺少固定版本", "源码包校验失败"):
        available = client.get("/api/optimization/optimizers").json()
        assert "skillopt" not in available and error in available["skillopt_error"]
        assert error in client.post("/api/optimization/run", json=business_job()).json()["error"]
        path.write_bytes(b"invalid")
    with factory() as db:
        assert not models.requests and db.query(Run).count() == 0


def test_declared_limits_block_incomplete_acceptance(site):
    _, _, models, execute = site
    job = business_job()
    job["optimizer"].update(max_target_calls=10)
    job["optimizer_seed"] = 17
    models.respond = replies()
    _, summary, report = execute(job)
    assert summary["optimizer_seed"] == 17
    assert not report["candidate_comparison"]["search"]["training_complete"]
    assert report["recommended_content"] is None and summary["locked_test_passed"] is None
    assert "locked_test-ID" not in str(models.requests)


def test_empty_slow_updates_keep_distinct_working_and_best_documents(site):
    _, factory, models, execute = site
    job = business_job()
    job["prompt_content"] = job["prompt_content"].replace("\n", "\r\n")
    models.respond = replies(empty_slow=True)
    _, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    upstream = search["upstream"]
    assert search["training_complete"]
    assert [e["slow_action"] for e in upstream["trace"]["epochs"][1:]] == ["no_content"] * 3
    assert len(search["slow_updates"]) == 1
    assert upstream["current_origin"] == "slow_update_placeholder_epoch_01"
    assert upstream["best_origin"] == "step_0001"
    with factory() as db:
        winner = db.get(Candidate, summary["validation_winner_id"])
        assert winner.artifact_version_id == upstream["best_version_id"]
        assert winner.artifact_version_id != upstream["current_version_id"]
        assert "\n" not in winner.artifact_version.content.replace("\r\n", "")


def test_user_protected_fragment_is_respected(site):
    _, _, models, execute = site
    job = business_job()
    job["optimizer"]["protected_text"] = [OLD]
    alternative = replies()

    def change_protected(model, system, user):
        if "Failed Trajectories" in user:
            assert OLD in user and "protected_fragments" in user
            edit = {"op": "replace", "target": OLD, "content": "Modified."}
            return json.dumps({"patch": {"edits": [edit]}})
        return alternative(model, system, user)

    models.respond = change_protected
    _, _, report = execute(job)
    search = report["candidate_comparison"]["search"]
    assert not search["training_complete"]
    assert search["interruption"]["kind"] == "protection_failed"
    assert "locked_test-ID" not in str(models.requests)


def test_empty_guidance_with_final_promotion_delivers_exact_version(site):
    _, factory, models, execute = site
    alternative = replies(empty_slow=True)

    def improve_only_after_placeholder(model, system, user):
        if "Failed Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        if model == "target" and "SLOW_UPDATE_START" in system:
            return f"{int(user.split('-')[-1]):03}"
        return alternative(model, system, user)

    models.respond = improve_only_after_placeholder
    _, summary, report = execute(business_job())
    upstream = report["candidate_comparison"]["search"]["upstream"]
    assert upstream["best_origin"] == "slow_update_placeholder_epoch_01"
    assert summary["locked_test_passed"]
    assert "SLOW_UPDATE_START" in report["recommended_content"]
    with factory() as db:
        winner = db.get(Candidate, summary["validation_winner_id"])
        assert winner.artifact_version_id == upstream["best_version_id"]


def test_partial_batch_in_every_epoch_and_no_candidates(site):
    _, factory, models, execute = site
    job = business_job()
    job["test_cases"].extend(
        {
            "question": f"train-ID-width-B-{i}",
            "expected_answer": f"{i:03}",
            "partition": "train",
            "family_id": str(i),
        }
        for i in range(10, 47)
    )
    alternative = replies(empty_slow=True)

    def abstain(model, system, user):
        if "Failed Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        return alternative(model, system, user)

    models.respond = abstain
    ident, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    upstream = search["upstream"]
    assert search["training_complete"] and upstream["steps"] == 8
    assert upstream["best_origin"] == "initial_skill"
    assert not search["acceptance_eligible"] and not summary["validation_winner_id"]
    assert "locked_test-ID" not in str(models.requests)
    epochs = upstream["trace"]["epochs"]
    assert [e["slow_pairs"] for e in epochs] == [0, 20, 20, 20]
    for e in epochs:
        assert [len(b) for b in e["batches"]] == [40, 1]
        assert sorted(i for b in e["batches"] for i in b) == list(range(41))
    with factory() as db:
        assert db.get(Run, ident).max_rounds == 8
        assert db.query(Candidate).count() == 0


def test_form_without_partitions_uses_frozen_split_and_same_model(site):
    client, factory, models, execute = site
    assert client.get("/api/optimization/optimizers").json()["skillopt_official_defaults"]
    job = business_job()
    job["test_llm"] = job["llm"]
    job["test_cases"] = [
        {"question": f"reference-number-{n}", "expected_answer": f"{n:03}"} for n in range(1, 11)
    ]
    job["optimizer_seed"] = 17
    job["max_rounds"] = 10

    def answer(model, system, user):
        assert model == "optimizer"
        if user.startswith("reference-number-"):
            n = int(user.split("-")[-1])
            return f"{n:03}" if "new-rule" in system else str(n)
        if "## Previous Optimizer Meta Skill" in user:
            return json.dumps({"meta_skill_content": "lesson"})
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": "guidance"})
        edits = [{"op": "append", "content": "new-rule"}] if "Failed Trajectories" in user else []
        return json.dumps({"patch": {"edits": edits}})

    models.respond = answer
    ident, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    with factory() as db:
        run = db.get(Run, ident)
        split = run.run_config["dataset_split"]
        assert run.max_rounds == 4 and search["upstream"]["recipe"]["seed"] == 17
        assert [len(split[k]) for k in ("train_ids", "validation_ids", "locked_test_ids")] == [
            6,
            2,
            2,
        ]
    for batch in search["batches"]:
        expected = split["validation_ids" if batch["partition"] == "validation" else "train_ids"]
        assert sorted(batch["case_ids"]) == sorted(expected)
    assert search["training_complete"] and summary["locked_test_passed"]
