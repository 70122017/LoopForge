"""Offline site regression for uploaded text and the official validation cache."""

import json

import pytest

from apps.api.app.models import ArtifactVersion, Candidate, CandidateStatus
from packages.optimizers import skillopt_business, skillopt_runtime
from packages.optimizers.skillopt_bridge import _site_document
from tests.integration.test_web_skillopt import OLD
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414
from tests.integration.test_web_skillopt_defaults import business_job, replies

pytestmark = pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt source"
)


@pytest.mark.parametrize("model_crlf", [False, True])
def test_mixed_endings_keep_original_and_locked_fragment_through_delivery(site, model_crlf):
    _, factory, models, execute = site
    job = business_job()
    protected = "Keep this line.\r\nAnd this one.\n" + OLD
    original = "# ID formatting\r\n\n" + protected
    job["prompt_content"] = original
    job["optimizer"]["protected_text"] = [protected]
    respond = replies()

    def mixed_reply(model, system, user):
        reply = respond(model, system, user)
        if model_crlf and model == "optimizer":
            data = json.loads(reply)
            for edit in data.get("patch", {}).get("edits", []):
                edit["content"] += "\r\nMore detail."
            if "slow_update_content" in data:
                data["slow_update_content"] += "\r\nMore guidance."
            return json.dumps(data)
        return reply

    models.respond = mixed_reply
    _, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    assert search["training_complete"] and summary["locked_test_passed"]
    assert search["upstream"]["best_origin"] == "slow_update_epoch_04"
    if model_crlf:
        assert "edit-1\nMore detail." in report["recommended_content"]
        assert "slow-rule-3\nMore guidance." in report["recommended_content"]
    with factory() as db:
        seed = db.get(ArtifactVersion, search["attempts"][0]["parent_version_id"])
        assert seed.content == original
        winner = db.get(Candidate, summary["validation_winner_id"])
        assert winner.artifact_version.content == report["recommended_content"]
        for version in db.query(ArtifactVersion):
            assert version.content.startswith(original)
            assert "\r\r\n" not in version.content
    targets = [r["messages"] for r in models.requests if r["model"] == "target"]
    assert targets[0][0]["content"] == original
    assert all(protected in t[0]["content"] for t in targets)
    assert [t[0]["content"] for t in targets if t[-1]["content"].startswith("locked_test-")] == [
        original,
        original,
        report["recommended_content"],
        report["recommended_content"],
    ]


def test_repeated_slow_candidate_uses_actual_cached_validation_before_final_retest(site):
    client, factory, models, execute = site
    respond = replies()
    validation_calls = 0

    def same_slow(model, system, user):
        nonlocal validation_calls
        if model == "target" and "stable-guidance" in system:
            if user.startswith("validation-"):
                validation_calls += 1
                if validation_calls <= 3:
                    return "wrong"
            return f"{int(user.split('-')[-1]):03}"
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": "stable-guidance"})
        if "Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = same_slow
    ident, summary, report = execute(business_job())
    search = report["candidate_comparison"]["search"]
    assert search["training_complete"] and summary["locked_test_passed"]
    assert validation_calls == 6
    assert search["upstream"]["best_origin"] == "slow_update_epoch_04"
    first, cached, final = search["slow_updates"][1:]
    by_id = {c["id"]: c for c in client.get(f"/api/runs/{ident}/candidates").json()}
    visible = [by_id[u["candidate_id"]] for u in (first, cached, final)]
    assert [c["status"] for c in visible] == ["passed"] * 3
    assert [c["composite_score"] for c in visible] == [0.0, 0.0, 1.0]
    assert [c["composite_score"] for c in report["candidate_comparison"]["candidates"]] == [
        0.0,
        0.0,
        1.0,
    ]
    with factory() as db:
        rows = [db.get(Candidate, update["candidate_id"]) for update in (first, cached, final)]
        assert len({c.artifact_version_id for c in rows}) == 3
        assert len({c.artifact_version.content for c in rows}) == 1
        assert [c.parent_candidate_id for c in rows] == [None, rows[0].id, rows[1].id]
        assert [c.status for c in rows] == [CandidateStatus.PASSED] * 3
        assert [c.composite_score for c in rows] == [0.0, 0.0, 1.0]
        assert rows[1].scores == rows[0].scores
        assert summary["validation_winner_id"] == rows[2].id
        assert report["recommended_candidate_id"] == rows[2].id
    assert cached["from_original"] == first["from_original"]
    assert "cached_validation_batch" not in first
    assert (
        cached["validation_batch"] == cached["cached_validation_batch"] == first["validation_batch"]
    )
    assert final["cached_validation_batch"] == first["validation_batch"]
    assert search["batches"][final["validation_batch"]]["origin"] == final["origin"]
    actual = [b for b in search["batches"] if b["partition"] == "validation"]
    assert [b["origin"] for b in actual] == ["initial_skill", first["origin"], final["origin"]]


def test_same_guidance_on_changed_parent_does_not_reuse_old_validation(site):
    _, factory, models, execute = site
    respond = replies()

    def change_parent(model, system, user):
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": "stable-guidance"})
        if "Failed Trajectories" in user and "stable-guidance" not in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = change_parent
    _, summary, report = execute(business_job())
    search = report["candidate_comparison"]["search"]
    assert search["training_complete"]
    first, middle, final = search["slow_updates"][1:]
    third_step = search["attempts"][2]
    assert third_step["upstream_action"] == "accept_new_best"
    assert first["validation_batch"] != middle["validation_batch"]
    assert search["batches"][middle["validation_batch"]]["version_id"] == third_step["version_id"]
    assert final["validation_batch"] == middle["validation_batch"]
    assert summary["validation_winner_id"] == third_step["candidate_id"]
    with factory() as db:
        assert db.get(Candidate, first["candidate_id"]).composite_score == 0
        for item in (middle, final):
            assert db.get(Candidate, item["candidate_id"]).composite_score == pytest.approx(1 / 3)


def test_mixed_endings_do_not_bypass_protection(site):
    _, _, models, execute = site
    job = business_job()
    protected = "Keep this.\r\n" + OLD
    job["prompt_content"] = "# Task\n" + protected
    job["optimizer"]["protected_text"] = [protected]
    respond = replies()

    def change_protected(model, system, user):
        if "Failed Trajectories" in user:
            edit = {"op": "replace", "target": OLD, "content": "Modified."}
            return json.dumps({"patch": {"edits": [edit]}})
        return respond(model, system, user)

    models.respond = change_protected
    _, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    assert search["interruption"]["kind"] == "protection_failed"
    assert not search["training_complete"] and summary["locked_test_passed"] is None
    assert report["recommended_content"] is None and "locked_test-ID" not in str(models.requests)


@pytest.mark.parametrize(
    ("original", "draft", "expected"),
    [
        ("a\r\nb\r\n", "a\r\nb\nc", "a\r\nb\r\nc"),
        ("a\rb\r", "a\nb\nc", "a\rb\rc"),
        ("a\r\nb\nc", "x\na\nb\nc", "x\na\r\nb\nc"),
        ("a\nb\r\nc", "a\nx\nb\nc", "a\nx\nb\r\nc"),
        ("a\rb\nc", "a\n\nb\nc", "a\r\r\nb\nc"),
        ("a\r\nb\nc", "a\n  b\t\nc\n", "a\r\n  b\t\nc\n"),
    ],
)
def test_text_round_trip_only_restores_line_breaks(original, draft, expected):
    assert _site_document(original, skillopt_business.file_text(original)) == original
    result = _site_document(original, draft)
    assert result == expected
    assert skillopt_business.file_text(result) == skillopt_business.file_text(draft)


def test_rendering_same_site_text_does_not_merge_distinct_native_cache_keys(site):
    _, factory, models, execute = site
    job = business_job()
    job["prompt_content"] = "# ID formatting\r\n\n" + OLD
    respond = replies()
    guidance = iter(["hint\r\ncontinued", "hint\ncontinued", "hint\r\ncontinued"])
    calls = 0

    def vary_native_breaks(model, system, user):
        nonlocal calls
        if model == "target" and "hint" in system and user.startswith("validation-"):
            calls += 1
            return f"{int(user.split('-')[-1]):03}" if 3 < calls <= 6 else "wrong"
        if "## Previous Slow Update Guidance" in user:
            return json.dumps({"slow_update_content": next(guidance)})
        if "Trajectories" in user:
            return json.dumps({"patch": {"edits": []}})
        return respond(model, system, user)

    models.respond = vary_native_breaks
    _, summary, report = execute(job)
    search = report["candidate_comparison"]["search"]
    first, middle, last = search["slow_updates"][1:]
    assert search["training_complete"] and calls == 9
    assert "cached_validation_batch" not in middle
    assert last["cached_validation_batch"] == first["validation_batch"]
    assert last["validation_batch"] != last["cached_validation_batch"]
    assert search["upstream"]["best_origin"] == "initial_skill"
    assert not summary["validation_winner_id"] and report["recommended_content"] is None
    with factory() as db:
        candidates = [db.get(Candidate, m["candidate_id"]) for m in (first, middle, last)]
        assert len({c.artifact_version.content for c in candidates}) == 1
        assert [c.composite_score for c in candidates] == [0.0, 1.0, 0.0]
