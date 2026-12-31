"""Real SkillOpt trainer and aggregation, with local scripted model responses."""

import json
from functools import partial

import pytest
from pydantic import ValidationError

from packages.loop_core import runner
from packages.optimizers import OptimizerPlan
from tests.integration.test_skillopt_rewrite import MODE, install
from tests.integration.test_web_skillopt import NEW, OLD, PARTIAL, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414

MARKER = "## Evidence and scope"


@pytest.mark.parametrize("mode", ["patch", MODE])
@pytest.mark.parametrize("enabled", [True, False])
def test_profile_through_site(site, monkeypatch, mode, enabled):
    _, _, models, execute = site
    body = payload("skill", skill_update_mode=mode)
    if enabled:
        body["optimizer"]["skillopt_prompt_profile"] = "evidence_v1"
    if mode == MODE:
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
        body["max_rounds"] = 2
        install(models, [PARTIAL, NEW], combine=True, notes=True)
    else:
        body["prompt_content"] = OLD + "\n\nKeep the prefix."
        models.combine = True

    _, summary, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    assert trace.get("skillopt_prompt_profile", "official") == (
        "evidence_v1" if enabled else "official"
    )
    assert summary["locked_test_passed"] and NEW in report["recommended_content"]
    assert trace["attempts"][0]["ranking"]["selected_indices"] == (
        [2, 1] if mode == MODE else [1, 2]
    )
    if mode == MODE:
        first, second = trace["attempts"]
        assert first["appendix_version_id"] == second["parent_version_id"]
        assert "Review width." in report["recommended_content"]
    observed = []
    for request in models.requests:
        system, user = (m["content"] for m in request["messages"])
        if request["model"] == "optimizer":
            assert "validation-" not in system + user and "locked_test-" not in system + user
        if "Failed Trajectories" in user:
            expected = "what was already correct"
        elif "Successful Trajectories" in user:
            expected = "contrasting successes"
        elif "Two pre-merged patch groups" in user:
            expected = "success group's exceptions"
        else:
            assert MARKER not in system
            continue
        observed.append(expected)
        assert (MARKER in system) == enabled
        if enabled:
            assert expected in system
            assert (
                "in the instruction itself" if mode == MODE else "Keep edit targets exact"
            ) in system
    assert len(set(observed)) == 3
    assert len(observed) == 3 * body["max_rounds"]


def test_empty_success_proposal_keeps_official_single_side_path(site):
    _, _, models, execute = site
    # The scripted success response has reasoning but zero suggestions.
    install(models, [NEW], combine=False)
    _, _, report = execute(
        payload("skill", skill_update_mode=MODE, skillopt_prompt_profile="evidence_v1")
    )
    assert NEW in report["recommended_content"]
    usage = report["resource_consumption"]["budget"]["calls"]
    assert usage["skillopt_analyst"] == 2
    assert usage.get("skillopt_merge", 0) == 0
    assert usage["skillopt_rewrite"] == 1


@pytest.mark.parametrize("mode", ["patch", MODE])
def test_hierarchical_merge_preserves_interfaces(tmp_path, monkeypatch, mode):
    pytest.importorskip("skillopt")
    from skillopt import prompts
    from skillopt.gradient import aggregate

    from packages.optimizers.skillopt_worker import TEMPLATES, merge_templates

    key = "edits" if mode == "patch" else "revise_suggestions"
    suffix = "" if mode == "patch" else "_rewrite"
    monkeypatch.setattr(prompts, "_PROMPTS_DIR", str(TEMPLATES))
    names = [f"merge_{s}{suffix}" for s in ("failure", "success", "final")]
    originals = [prompts.load_prompt(name) for name in names]
    local = merge_templates(tmp_path, mode)
    changed = {
        p.stem for p in local.glob("*.md") if p.read_bytes() != (TEMPLATES / p.name).read_bytes()
    }
    assert changed == set(names)
    monkeypatch.setattr(prompts, "_PROMPTS_DIR", str(local))
    calls = []

    def patch(text):
        item = (
            {"op": "append", "content": text}
            if mode == "patch"
            else {"type": "clarify", "instruction": text}
        )
        return {key: [item]}

    failure = patch("Require confirmation before recording use.")
    success = patch("Eligibility alone is insufficient.")
    scoped = patch("Record use only on confirmation. Eligibility alone is insufficient.")

    def reply(system, user, **kwargs):
        calls.append((system, user))
        return json.dumps([failure, success, scoped][len(calls) - 1]), {}

    monkeypatch.setattr(aggregate, "chat_optimizer", reply)
    result = aggregate.merge_patches(
        "Keep distinct states.",
        [failure] * 2,
        [success] * 2,
        workers=1,
        update_mode=mode,
        verbose=False,
    )
    assert result == scoped
    assert len(calls) == 3
    for (system, _), original, expected in zip(
        calls, originals, ["distinct causes", "Keep exceptions", "unresolved conflict"], strict=True
    ):
        assert expected in system
        assert system.partition("Respond ONLY")[2] == original.partition("Respond ONLY")[2]
    assert "Require confirmation" in calls[-1][1] and "Eligibility alone" in calls[-1][1]
    monkeypatch.setattr(prompts, "_PROMPTS_DIR", str(TEMPLATES))
    assert [prompts.load_prompt(name) for name in names] == originals


def test_profile_is_explicit_and_skillopt_only():
    assert OptimizerPlan(engine="skillopt").skillopt_prompt_profile == "official"
    with pytest.raises(ValidationError):
        OptimizerPlan(engine="skillopt", skillopt_prompt_profile="unknown")
    with pytest.raises(ValidationError):
        OptimizerPlan(engine="gepa", skillopt_prompt_profile="evidence_v1")
