"""Native trainer with archived or deterministic local HTTP, including actual next-step prompts."""

import asyncio
import json
from functools import partial

import pytest

from packages.benchmark import print_combination
from packages.loop_core import runner
from packages.optimizers.skillopt_combination import INSTRUCTIONS
from tests.integration.test_skillopt_rewrite import MODE
from tests.integration.test_web_skillopt import OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414

FIX = "Preserve leading zeros for group B."
NOTE = "Only pad group B."
CORRECT = "Keep the original width for both groups."
SAR_NOTE = "Recheck group A."


def test_archived_boundary():
    pytest.importorskip("skillopt")
    boundary = asyncio.run(print_combination.offline())
    assert boundary == json.loads(print_combination.REPORT.read_text())
    review = boundary["feedback"]["previous_combination"]
    assert review["regressed"] == ["D3", "D21"]
    assert len(review["fixed"]) == 9 and len(review["selected_changes"]) == 4
    damaged = review["counterexamples"]
    assert [c["case"] for c in damaged] == ["D3", "D4", "D9", "D12", "D21", "D23"]
    assert all("/复核" in c["lost_checks"] for c in damaged)
    assert review["remaining"]["D19"] == ["合格", "补印"]
    assert {
        key for d in review["standalone_only"] for key in d["fixes_missing_in_combination"]
    } == {"D2", "D23"}
    assert not ({"validation", "mixed_provisional", "scores", "candidate_id"} & review.keys())


def feedback(user):
    return json.loads(user.split(INSTRUCTIONS + "\n", 1)[1].split("\n", 1)[0])


@pytest.mark.parametrize("mode", ["patch", MODE])
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "appendix"])
def test_official_next_round_checks_working_parent(site, monkeypatch, mode, outcome):
    _, _, models, execute = site
    models.combine = True
    if outcome == "appendix":
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    rewrite = mode == MODE
    key = "revise_suggestions" if rewrite else "edits"
    sent = []

    def item(text):
        if rewrite:
            return {"type": "clarify", "instruction": text}
        if text == FIX:
            return {"op": "replace", "target": OLD, "content": text}
        if text == CORRECT and outcome != "rejected":
            return {"op": "replace", "target": NOTE, "content": text}
        return {"op": "append", "content": text}

    def respond(model, system, user):
        has_feedback = INSTRUCTIONS in user
        if model == "target":
            assert INSTRUCTIONS not in system
            n = int(user.split("-")[-1])
            ok = "-A-" in user or FIX in system or CORRECT in system
            if FIX in system and NOTE in system:
                # The SAR working copy recovers A but loses another prior gain.
                ok = n != 4 if SAR_NOTE in system else "-B-" in user
                if outcome == "rejected" and user.startswith("validation"):
                    ok = False
            return f"{n:03}" if ok else str(n)
        assert "validation-" not in user and "locked_test-" not in user
        if has_feedback:
            sent.append(feedback(user))
        if "Trajectories" in user:
            failed = "Failed Trajectories" in user
            edits = [item(CORRECT if has_feedback else FIX)] if failed else [item(NOTE)]
            body = {"patch": {key: edits}}
            if failed and not has_feedback and outcome == "appendix":
                body["appendix_notes"] = [SAR_NOTE]
            return json.dumps(body)
        if "Two pre-merged" in user:
            # Only the paired edits break A. The second merge uses the feedback.
            edits = [item(CORRECT)] if has_feedback else [item(FIX), item(NOTE)]
            return json.dumps({key: edits})
        if "## Selected Revise Suggestions" in user:
            assert not has_feedback
            draft = user.split("## Current Skill\n", 1)[1].split("\n\n## Selected", 1)[0]
            selected = json.JSONDecoder().raw_decode(
                user.split("## Selected Revise Suggestions")[1].split("\n", 1)[1]
            )[0]
            for change in selected:
                text = change["instruction"]
                if text == CORRECT and NOTE in draft:
                    draft = draft.replace(NOTE, CORRECT)
                else:
                    draft += "\n" + text
            return json.dumps({"new_skill": draft})
        raise AssertionError(user[:100])

    models.respond = respond
    _, _, report = execute(
        payload("skill", rounds=2, verify_suggestions=True, skill_update_mode=mode)
    )
    first, second = report["candidate_comparison"]["search"]["attempts"]
    assert all(not t["development"]["regressed"] for t in first["verification"]["trials"])
    review = first["combination_review"]
    assert len(review["selected_changes"]) == 2
    assert review["regressed"] == ["D1"]
    assert review["fixed"] == ["D2", "D3", "D4"]
    assert review["selection"] == ("rejected" if outcome == "rejected" else "accepted")
    assert second["parent_candidate_id"] == (
        None if outcome == "rejected" else first["candidate_id"]
    )
    info = second["combination_feedback"]
    history = second["repair_context"]
    assert history["previous_selection"] == review["selection"]
    assert history["previous_selected_trials"] == review["selected_trials"]
    assert (
        history["examples"]["D1"]["previous_loss"]["after"] == review["counterexamples"][0]["after"]
    )
    if outcome == "rejected":
        assert not history["has_accepted_draft"] and not history["repairs_preserved"]
        assert not history["repairs_missing"]
    else:
        assert "$" in history["repairs_preserved"]["D2"]
    if rewrite:
        calls = [m["messages"][-1]["content"] for m in models.requests if m["model"] == "optimizer"]
        formal = [
            json.loads(u.splitlines()[-1])
            for u in calls
            if "## Selected Revise Suggestions" in u and '"tested_edits"' in u
        ]
        assert len(formal) == 2 and formal[-1]["development_history"] == history
    assert info["working"]["still_regressed"] == (["D1"] if outcome == "accepted" else [])
    if outcome == "appendix":
        assert "$" in history["lost_on_entry"]["D4"] and "$" in history["repairs_missing"]["D4"]
        assert first["appendix_version_id"] == second["parent_version_id"]
        assert info["working"]["previous_fixes_now_wrong"] == ["D4"]
    assert "analyst" in info["sent_to"] and "merge" in info["sent_to"]
    assert sent == [{"previous_combination": review, "current_development": info["working"]}] * len(
        info["sent_to"]
    )
    assert second["decision"] == "accepted"
    assert not info["candidate"]["still_regressed"]
    assert not info["candidate"]["previous_fixes_now_wrong"]


def test_direct_ranking_and_no_stale_feedback_after_cache_hit(site):
    _, _, models, execute = site
    from tests.integration.test_skillopt_probes import model_fixture

    model_fixture(models, "patch")
    base = models.respond
    rank_feedback = []

    def respond(model, system, user):
        if model == "optimizer" and "Trajectories" in user:
            edits = [{"op": "replace", "target": OLD, "content": text} for text in (NOTE, FIX)]
            return json.dumps({"patch": {"edits": edits if "Failed Trajectories" in user else []}})
        if model == "optimizer" and "0-based indices" in user:
            rank_feedback.append(INSTRUCTIONS in user)
            return json.dumps({"selected_indices": [0]})
        if model == "target" and NOTE in system:
            n = int(user.split("-")[-1])
            return str(n)
        return base(model, system, user)

    models.respond = respond
    _, _, report = execute(payload("skill", rounds=3, verify_suggestions=True))
    first, second, third = report["candidate_comparison"]["search"]["attempts"]
    assert first["combination_review"]["selection"] == "rejected"
    assert second["decision"] == "duplicate"
    assert "combination_review" not in second
    assert "combination_feedback" not in third
    assert rank_feedback == [False, True, False]
