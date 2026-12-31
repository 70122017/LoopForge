"""Use the pinned upstream trainer and a fully local transport."""

import json

import pytest

from packages.optimizers import OptimizerPlan
from packages.optimizers import skillopt_runtime as runtime
from tests.integration.test_skillopt_batches import body_for, simulate
from tests.integration.test_skillopt_rewrite import MODE, install
from tests.integration.test_web_skillopt import BAD, NEW, OLD, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414


def test_requires_sar_and_verifies_source(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="skill_aware"):
        OptimizerPlan(engine="skillopt", skill_aware_gate_appendix=True)
    file = tmp_path / "untrusted.zip"
    file.write_bytes(b"unknown")
    monkeypatch.setattr(runtime, "ARCHIVE", file)
    with pytest.raises(ValueError, match="校验"):
        runtime.worker_args(tmp_path, True)


pinned = pytest.mark.skipif(
    not runtime.ARCHIVE.is_file(), reason="requires pinned upstream archive"
)


@pinned
@pytest.mark.parametrize("enabled", [True, False])
def test_rejected_notes_do_not_enter_next_working_draft(site, enabled):
    _, _, models, execute = site
    install(models, [BAD, NEW], notes=True)
    fn = models.respond
    rewrites = []

    def observe(model, system, user):
        if "## Selected Revise Suggestions" in user:
            rewrites.append(user.split("## Current Skill\n")[1].split("\n\n## Selected")[0])
        return fn(model, system, user)

    models.respond = observe
    _, summary, report = execute(
        payload(
            "skill",
            rounds=2,
            skill_update_mode=MODE,
            skill_aware=True,
            skill_aware_gate_appendix=enabled,
        )
    )
    assert "candidate_comparison" in report, summary
    search = report["candidate_comparison"]["search"]
    assert search["upstream_revision"] == runtime.REVISION
    assert search["skill_aware_gate_appendix"] is enabled
    assert [a["decision"] for a in search["attempts"]] == ["insufficient_gain", "accepted"]
    assert ("Review width." in rewrites[1]) is (not enabled)
    assert OLD in rewrites[1] and BAD not in rewrites[1]
    if enabled:
        assert "Review width." in report["recommended_content"]
        assert search["appendix"][1]["official_action"] == "reject"
        assert search["upstream"]["current_version_id"] == search["upstream"]["best_version_id"]


@pinned
@pytest.mark.parametrize("accept", [True, False])
def test_only_notes_are_evaluated(site, accept):
    _, _, models, execute = site

    def respond(model, system, user):
        if model == "target":
            i = int(user.split("-")[-1])
            ok = "-A-" in user or (accept and "Check width." in system)
            return f"{i:03}" if ok else str(i)
        assert "validation-" not in user and "locked_test-" not in user
        return json.dumps(
            {"appendix_notes": ["Check width."]}
            if "Failed Trajectories" in user
            else {"patch": {"edits": []}}
        )

    models.respond = respond
    _, summary, report = execute(payload("skill", skill_aware=True, skill_aware_gate_appendix=True))
    assert "candidate_comparison" in report, summary
    trace = report["candidate_comparison"]["search"]
    assert trace["appendix"][1]["notes_only"]
    assert trace["attempts"][0]["decision"] == ("accepted" if accept else "insufficient_gain")
    assert ("Check width." in (report["recommended_content"] or "")) is accept


@pinned
def test_dynamic_trials(site):
    trace, _, _ = simulate(
        site, body_for(verify_suggestions=True, skill_aware=True, skill_aware_gate_appendix=True)
    )
    assert trace["training_complete"]
    assert [a["decision"] for a in trace["attempts"]] == [
        "accepted",
        "insufficient_gain",
        "accepted",
        "accepted",
    ]


@pinned
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "task,arm,step",
    [
        ("rental", "v1", 3),
        ("rental", "v1", 4),
        ("rental", "v2", 2),
        ("rental", "v2", 3),
        ("airing", "v2", 2),
        ("airing", "v2", 3),
        ("airing", "v2", 4),
    ],
)
def test_archived_note_groups_with_controlled_rejection(site, enabled, task, arm, step):
    """Real notes, synthetic body and scoring. A controlled lineage test, not a replay."""
    import gzip

    from packages.benchmark.skillopt_offline import DATA

    with gzip.open(DATA / "retention-skill-01/receipts.json.gz", "rt") as f:
        tr = json.load(f)["results"][task][arm]["trace"]
    attempt = tr["attempts"][step - 1]
    assert attempt["upstream_action"] == "reject"
    notes = [note for call in attempt["calls"] for note in call.get("appendix_notes", [])]
    assert notes
    _, _, models, execute = site
    install(models, [BAD, NEW])
    respond = models.respond
    drafts = []

    def inject(model, system, user):
        if "## Selected Revise Suggestions" in user:
            drafts.append(user.split("## Current Skill\n")[1].split("\n\n## Selected")[0])
        answer = respond(model, system, user)
        if "Failed Trajectories" in user and not drafts:
            return json.dumps({**json.loads(answer), "appendix_notes": notes})
        return answer

    models.respond = inject
    _, summary, report = execute(
        payload(
            "skill",
            rounds=2,
            skill_update_mode=MODE,
            skill_aware=True,
            skill_aware_gate_appendix=enabled,
        )
    )
    assert "candidate_comparison" in report, summary
    search = report["candidate_comparison"]["search"]
    assert [a["upstream_action"] for a in search["attempts"]] == ["reject", "accept_new_best"]
    assert (drafts[0] == drafts[1]) is enabled
    assert (notes[0] in drafts[1]) is (not enabled)


@pinned
@pytest.mark.parametrize("notes", [True, False])
def test_no_suggestions_with_verified_rewrite(site, notes):
    _, _, models, execute = site
    install(models, [])
    respond = models.respond

    def analyst(model, system, user):
        if "Trajectories" in user:
            return json.dumps(
                {
                    "patch": {"revise_suggestions": []},
                    "appendix_notes": ["Review width."] if notes else [],
                }
            )
        return respond(model, system, user)

    models.respond = analyst
    _, summary, report = execute(
        payload(
            "skill",
            skill_update_mode=MODE,
            skill_aware=True,
            skill_aware_gate_appendix=True,
            verify_suggestions=True,
        )
    )
    assert "candidate_comparison" in report, summary
    trace = report["candidate_comparison"]["search"]
    assert trace["training_complete"]
    assert trace["attempts"][0]["decision"] == ("insufficient_gain" if notes else "skip_no_patches")
    # SAR may inject an empty placeholder before training. A skipped/rejected
    # update must retain that initial working copy and the original best draft.
    initial, latest = trace["appendix"]
    for key in ("version_id", "best_version_id"):
        assert latest[key] == initial[key]
    assert trace["upstream"]["current_version_id"] == initial["version_id"]
    assert trace["upstream"]["best_version_id"] == initial["best_version_id"]
    assert trace["rewrite_usage"]["calls"] == 0


@pinned
def test_controlled_study_uses_same_pinned_engine(tmp_path, monkeypatch):
    import asyncio
    from functools import partial

    import httpx

    from packages.benchmark import rotating_study as study

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    async def run():
        meter = study.Meter(
            tmp_path / "B",
            study.training(study.plan()["tasks"]["rental"], "B"),
            "B",
            "mock",
            asyncio.Semaphore(20),
        )
        return await study.train(meter, "offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    monkeypatch.setattr(
        study.site, "search", partial(study.site.search, skill_aware_gate_appendix=True)
    )
    report = asyncio.run(run())
    assert report["trace"]["upstream_revision"] == runtime.REVISION
    study.check("rental", "B", report)
