"""Exercise paired and inherited edits at the chat boundary, using only local doubles."""

import json
from unittest.mock import AsyncMock

import pytest

from packages.benchmark import g05_evolution as warehouse
from packages.benchmark import g05_repair as demo
from packages.benchmark.materials import canonical, digest
from packages.optimizers.instruction_evolution import (
    EDITOR,
    IncompleteRun,
    Version,
    feedback,
    grade,
)
from packages.optimizers.instruction_repair import BOUNDARY, PairedRepair, RepairEvolution


def pair(**kwargs):
    args = {
        "task": demo.TASK,
        "cases": demo.development(),
        "target": demo.TicketRouter(),
        "proposer": demo.ScriptedEditor("same"),
        "enum_fields": ("owner",),
        "max_calls": 39,
        "max_tokens": 100_000,
    }
    return PairedRepair(**(args | kwargs))


@pytest.mark.asyncio
@pytest.mark.parametrize("is_skill", [True, False])
async def test_pair_only_changes_editor_suffix_and_shares_one_answer_batch(is_skill):
    task = demo.TASK
    if is_skill:
        task = task.model_copy(update={"prefix": "---\nname: ticket\n---\n" + task.prefix})
    editor, target = demo.ScriptedEditor("same"), demo.TicketRouter()
    editor.chat = AsyncMock(wraps=editor.chat)
    target.chat = AsyncMock(wraps=target.chat)
    run = pair(task=task, proposer=editor, target=target)
    report = await run.run()
    assert report["trigger"]["slot"] == "C1"
    assert len(report["versions"]) == 3
    assert report["calls"] == len(report["receipts"]) == 24
    assert editor.chat.await_count == 3 and target.chat.await_count == 21
    initial, a, b = [c.args[0] for c in editor.chat.await_args_list]
    p0 = Version(
        task.editable,
        task.render(task.editable),
        {c.ident: grade('{"owner":"一线"}', c.expected) for c in run.cases},
    )
    assert initial == [
        {"role": "system", "content": EDITOR},
        {"role": "user", "content": canonical(feedback(task, run.cases, p0, 1, None))},
    ]
    assert a[1:] == b[1:] and a[0]["content"] == EDITOR
    assert b[0] == {"role": "system", "content": EDITOR + "\n" + BOUNDARY}
    data = json.loads(a[1]["content"])
    assert data["parent_hash"] == report["parent"] == p0.key
    assert data["last_rejection"]["failed_hash"] == report["trigger"]["failed"]
    assert data["focus"]["priority"]["counterexamples"] == ["T05"]
    assert data["groups"][1]["contrast"] == "T06"
    assert data["editable_region"] == demo.BASE
    assert [e["slot"] for e in report["attempts"]] == ["C1", "A2", "B2"]
    for event, call in zip(report["attempts"], editor.chat.await_args_list, strict=True):
        assert call.args[0] == event["messages"]
        assert report["receipts"][event["receipt_start"]]["request_hash"] == digest(call.args[0])
        assert call.kwargs == {"tag": "g05_edit", "max_retries": 1}
        assert event["parent"] == event["incumbent"] == p0.key
    assert not report["attempts"][1]["cached"] and report["attempts"][2]["cached"]
    assert [arm["physical_calls"] for arm in report["arms"].values()] == [8, 1]
    assert all(arm["complete_repair"] for arm in report["arms"].values())
    assert all(arm["outcome"] == "late_from_original" for arm in report["arms"].values())
    assert report["arms"]["A"]["retained"] == report["arms"]["B"]["retained"]
    assert all(v["text"].startswith(task.prefix) for v in report["versions"].values())
    expected = [
        [{"role": "system", "content": v["text"]}, {"role": "user", "content": c.question}]
        for v in report["versions"].values()
        for c in run.cases
    ]
    assert [call.args[0] for call in target.chat.await_args_list] == expected
    with pytest.raises(RuntimeError):
        await run.run()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "quoted", "cached", "calls"),
    [("repeat", False, True, 17), ("execution_error", True, False, 24)],
)
async def test_claimed_protection_and_literal_quotes_never_override_execution(
    scenario, quoted, cached, calls
):
    report = await demo.demo(scenario)
    assert report["calls"] == calls
    assert report["attempts"][1]["cached"] is cached
    assert report["attempts"][2]["prediction_check"]["quoted_in_replace"] is quoted
    assert report["attempts"][2]["prediction_check"]["lost"] == ["T05"]
    for arm in report["arms"].values():
        assert arm["reason"] == "regression" and arm["outcome"] == "rollback"
        assert arm["retained"] == report["original"] and arm["correct"] == 3
        assert not arm["complete_repair"] and not arm["restored_cases"]
        assert not arm["kept_fixes"]


@pytest.mark.asyncio
async def test_partial_recovery_and_no_trigger_stay_distinct():
    report = await demo.demo("partial")
    for arm in report["arms"].values():
        assert arm["correct"] == 5 and arm["reason"] == "accepted"
        assert arm["kept_fixes"] == ["T03", "T04"]
        assert arm["restored_cases"] == ["T05"]
        assert arm["restored_fields"] == {"T05": ["owner"]}
        assert not arm["complete_repair"]
    untouched = await demo.demo("no_trigger")
    assert untouched["status"] == "not_triggered" and untouched["arms"] == {}
    assert untouched["trigger"] is None and untouched["calls"] == 9


@pytest.mark.asyncio
async def test_second_shared_attempt_uses_accepted_parent_and_branches_never_inherit_each_other():
    class Editor(demo.ScriptedEditor):
        async def chat(self, messages, **kwargs):
            reply = await super().chat(messages, **kwargs)
            patch = json.loads(reply.content)
            data = json.loads(messages[1]["content"])
            if data["focus"]["strategy"] == "最常见错误":
                patch.update(replace=demo.BASE + demo.ACCESS, evidence_ids=["T01", "T02"])
            if messages[0]["content"].endswith(BOUNDARY):
                patch["preserve_ids"] = ["T03"]  # Wrong on the parent, correct only on arm A.
            return demo.simulated_reply(messages, canonical(patch))

    report = await pair(proposer=Editor("same")).run()
    first, failed, a, b = report["attempts"]
    assert report["trigger"]["slot"] == "E2"
    assert first["reason"] == "accepted"
    assert first["retained"] == failed["parent"] == a["parent"] == b["parent"]
    assert report["arms"]["A"]["outcome"] == "cumulative"
    assert report["arms"]["A"]["correct"] == 7
    assert b["reason"] == "invalid_references"
    assert report["arms"]["B"]["retained"] == first["retained"]
    assert report["arms"]["B"]["correct"] == 5
    assert b["messages"][1] == a["messages"][1]
    assert len(report["attempts"]) == 4 and report["calls"] == 32


@pytest.mark.asyncio
async def test_new_strategy_also_runs_in_the_three_generation_engine_without_leaking_into_R():
    report = await RepairEvolution(
        warehouse.TASK,
        warehouse.development(),
        proposer=warehouse.ScriptedEditor("inherit"),
        target=warehouse.Warehouse(),
        explicit_boundary=True,
        max_calls=77,
        max_tokens=100_000,
    ).run()
    assert report["outcome"] == "cumulative"
    for event in report["attempts"]:
        messages = event["messages"]
        packet = json.loads(messages[1]["content"])
        if event["slot"] == "E3":
            assert messages[0]["content"].endswith(BOUNDARY)
            assert packet["last_rejection"]["attribution"][0]["reason"] == "no_matching_repair"
        else:
            assert messages[0]["content"] == EDITOR
            assert packet["last_rejection"] is None


@pytest.mark.asyncio
async def test_budget_does_not_turn_an_unfinished_pair_into_a_winner():
    # P, F and A each have all seven answers, but the B proposal would exceed budget.
    with pytest.raises(IncompleteRun):
        await pair(max_calls=23).run()


@pytest.mark.asyncio
async def test_critical_only_loss_triggers_a_pair_and_restores_field_without_claiming_whole_case():
    class Editor(warehouse.ScriptedEditor):
        def suggest(self, request):
            if request["last_rejection"]:
                return warehouse.BASE + warehouse.HOLD
            return super().suggest(request)

    result = await PairedRepair(
        warehouse.TASK,
        warehouse.development(),
        proposer=Editor("partial"),
        target=warehouse.Warehouse(),
        max_calls=50,
        max_tokens=100_000,
    ).run()
    assert result["attempts"][0]["reason"] == "critical_loss"
    assert result["trigger"]["comparison"]["regressed"] == []
    repair = json.loads(result["attempts"][1]["messages"][1]["content"])
    assert repair["protected_behaviors"]["D05"] == ["tracking"]
    assert repair["last_rejection"]["attribution"][0]["reason"] == "unsupported_transition"
    for arm in result["arms"].values():
        assert arm["complete_repair"] and arm["restored_cases"] == []
        assert arm["restored_fields"] == {"D05": ["tracking"]}
        assert "D05" in arm["retained_delta"]["still_wrong"]


def test_historical_engine_digest_applies_only_to_the_exact_sealed_archive(tmp_path, monkeypatch):
    from packages.benchmark import g05_claims as archive

    settings = {"engine": archive.RECHECK_ENGINE, "task": "offline"}
    frozen = {
        "settings": digest(settings),
        "search_sha256": digest({"run": "test"}),
        "usage": {},
        "versions": dict.fromkeys((*archive.ARMS, "H"), "mock"),
        "status": "no_change",
    }
    monkeypatch.setattr(archive, "RECHECK_SEAL", digest(frozen))
    monkeypatch.setattr(archive, "settings", lambda: settings | {"engine": "new"})
    monkeypatch.setattr(archive, "ledger", lambda root, stage: {})
    (tmp_path / "search").mkdir()
    (tmp_path / "search/evolution.json").write_text(canonical({"run": "test"}))
    (tmp_path / "settings.json").write_text(canonical(settings))

    def save_frozen(record):
        (tmp_path / "frozen.json").write_text(canonical(record))
        (tmp_path / "seal.json").write_text(canonical({"sha256": digest(record)}))

    save_frozen(frozen)
    assert archive.review(tmp_path) == frozen
    save_frozen(frozen | {"status": "pending_acceptance"})
    with pytest.raises(archive.StopSearch):
        archive.review(tmp_path)
    save_frozen(frozen)
    (tmp_path / "search/evolution.json").write_text("{}")
    with pytest.raises(archive.StopSearch):
        archive.review(tmp_path)


@pytest.mark.asyncio
async def test_distinct_valid_proposals_each_get_a_complete_batch_against_original_parent():
    class DifferentEdits:
        async def chat(self, messages, **kwargs):
            # Deliberately make A stronger. Branch B must not be scored relative to A.
            scenario = "partial" if messages[0]["content"].endswith(BOUNDARY) else "same"
            return await demo.ScriptedEditor(scenario).chat(messages, **kwargs)

    report = await pair(proposer=DifferentEdits()).run()
    a, b = report["arms"].values()
    assert a["correct"] == 7 and a["complete_repair"]
    assert b["correct"] == 5 and not b["complete_repair"]
    assert a["reason"] == b["reason"] == "accepted"
    assert a["physical_calls"] == b["physical_calls"] == 8
    assert a["retained"] != b["retained"]
    assert report["calls"] == 31
    assert all(len(v["rows"]) == 7 for v in report["versions"].values())
