"""Inspect actual messages on both sides of the local G05a chat boundary."""

import json
from unittest.mock import AsyncMock

import pytest

from packages.benchmark import g05_evolution as demo
from packages.benchmark.materials import digest
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.instruction_evolution import Evolution, IncompleteRun


def experiment(**overrides):
    settings = {
        "task": demo.TASK,
        "cases": demo.development(),
        "target": demo.Warehouse(),
        "proposer": demo.ScriptedEditor("inherit"),
        "max_calls": 77,
        "max_tokens": 100_000,
    }
    return Evolution(**(settings | overrides))


@pytest.mark.asyncio
async def test_real_requests_show_shared_first_parent_rollback_and_harm():
    editor, target = demo.ScriptedEditor("inherit"), demo.Warehouse()
    editor.chat = AsyncMock(wraps=editor.chat)
    target.chat = AsyncMock(wraps=target.chat)
    report = await experiment(proposer=editor, target=target).run()
    assert report["complete"] and report["outcome"] == "cumulative"
    assert [v["correct"] for v in report["versions"].values()] == [7, 9, 9, 11]
    assert editor.chat.await_count == 5 and target.chat.await_count == 72
    assert report["calls"] == 77 == len(report["receipts"])
    assert report["tokens"] == sum(
        r["input_tokens"] + r["output_tokens"] for r in report["receipts"]
    )
    assert all(r["complete"] for r in report["receipts"])
    assert len(report["results"]) == 6
    assert all(len(rows) == 12 for rows in report["results"].values())
    slots, inputs = {}, {}
    for event, call in zip(report["attempts"], editor.chat.await_args_list, strict=True):
        messages = call.args[0]
        assert messages == event["messages"]
        assert call.kwargs == {"tag": "g05_edit", "max_retries": 1}
        assert digest(messages) == report["receipts"][event["receipt_start"]]["request_hash"]
        packet = json.loads(messages[1]["content"])
        assert [r["question"] for r in packet["cases"]] == [c.question for c in demo.development()]
        assert "shipment-" not in messages[1]["content"]
        inputs[event["slot"]], slots[event["slot"]] = packet, event
    assert list(slots) == ["C1", "R2", "E2", "R3", "E3"]
    for slot in ("R2", "R3"):
        assert inputs[slot]["parent"] == report["versions"]["P0"]["text"]
        assert inputs[slot]["cases"] == inputs["C1"]["cases"]
        assert inputs[slot]["last_rejection"] is None
        assert slots[slot]["incumbent"] == slots["C1"]["retained"]
        assert slots[slot]["reason"] == "regression"
    assert slots["E2"]["correct"] == 10
    assert slots["E2"]["reason"] == "regression"
    assert slots["E2"]["comparison"]["regressed"] == ["D01"]
    assert slots["E2"]["prediction_check"]["lost"] == ["D01"]
    assert slots["E2"]["retained"] == slots["E3"]["parent"] == slots["C1"]["retained"]
    third = inputs["E3"]
    assert third["parent"] == report["versions"]["E1"]["text"]
    assert demo.BROAD not in third["parent"]
    assert demo.BROAD in third["last_rejection"]["patch"]["replace"]
    harm = third["last_rejection"]["harm"]["D01"]
    assert harm["before"] == harm["expected"] and harm["after"]["release"] is True
    assert third["focus"]["priority"]["contrast"] == "D01"
    assert third["focus"]["priority"]["retry"]
    assert slots["E3"]["comparison"]["fixed"] == ["D03", "D04"]
    assert slots["E3"]["comparison"]["regressed"] == []
    assert report["comparisons"]["E3-R3"]["fixed"] == ["D03", "D04"]
    assert demo.PERMIT in report["versions"]["E3"]["diff"]
    assert all(
        call.kwargs == {"tag": "g05_answer", "max_retries": 1}
        for call in target.chat.await_args_list
    )
    for call in target.chat.await_args_list:
        messages = call.args[0]
        assert len(messages) == 2 and messages[1]["content"] in {
            c.question for c in demo.development()
        }
        assert "expected" not in str(messages) and "last_rejection" not in str(messages)


@pytest.mark.asyncio
async def test_control_remove_failed_patch_from_scripted_editor():
    class NoMemory(demo.ScriptedEditor):
        def suggest(self, request):
            return super().suggest({**request, "last_rejection": None})

    report = await experiment(proposer=NoMemory("inherit")).run()
    assert report["outcome"] == "first_only"
    assert report["versions"]["E3"] == report["versions"]["E1"]
    assert report["attempts"][-1]["cached"]
    assert report["attempts"][-1]["reason"] == "regression"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "outcome", "correct", "calls"),
    [
        ("first", "first_only", 11, 29),
        ("late", "late_from_original", 9, 29),
        ("reject", "unchanged", 7, 17),
        ("partial", "unchanged", 7, 29),
    ],
)
async def test_no_false_inheritance_and_cached_identical_bodies(mode, outcome, correct, calls):
    report = await demo.demo(mode)
    assert report["outcome"] == outcome
    assert report["calls"] == calls and report["external_requests"] == 0
    assert report["versions"]["E3"]["correct"] == correct
    if mode == "late":
        assert report["attempts"][-1]["cached"]
        assert report["versions"]["E1"] == report["versions"]["P0"]
        assert report["versions"]["R3"] == report["versions"]["E3"]
    if mode == "partial":
        event = report["attempts"][0]
        assert event["correct"] == 9 and event["reason"] == "critical_loss"
        assert event["comparison"]["regressed"] == []
        assert event["comparison"]["critical_losses"] == {"D05": ["tracking"]}
        assert all(item["cached"] for item in report["attempts"][1:])
        assert json.loads(report["attempts"][2]["messages"][1]["content"])["last_rejection"]


@pytest.mark.asyncio
async def test_perfect_original_or_first_stops_without_extra_proposals():
    cases = demo.development()
    for selected, edits in [(cases[5:], 0), (cases[:2] + cases[5:], 1)]:
        result = await experiment(cases=selected).run()
        assert len(result["attempts"]) == edits
        assert result["calls"] == (1 + edits) * len(selected) + edits
        assert result["versions"]["E3"]["correct"] == len(selected)


@pytest.mark.asyncio
async def test_skill_header_is_frozen_through_multiple_edits():
    prefix = "---\nname: warehouse\nallowed-tools: []\n---\n" + demo.TASK.prefix
    task = demo.TASK.model_copy(update={"prefix": prefix})
    result = await experiment(task=task).run()
    assert result["outcome"] == "cumulative"
    for v in result["versions"].values():
        assert v["text"].startswith(prefix) and v["text"].endswith(task.suffix)


@pytest.mark.asyncio
async def test_bad_proposals_consume_attempts_without_target_replay():
    class Broken:
        async def chat(self, messages, **kwargs):
            return demo.simulated_reply(
                messages, '{"action":"patch","action":"no_change","reason":"r"}'
            )

    report = await experiment(proposer=Broken()).run()
    assert report["calls"] == 17
    assert report["outcome"] == "unchanged"
    assert [e["reason"] for e in report["attempts"]] == ["invalid_proposal"] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "attempted"),
    [
        ({"max_calls": 11}, 0),
        ({"max_calls": 24}, 13),
        ({"max_input_bytes": 2}, 0),
        ({"max_tokens": 2}, 1),
        ({"max_calls": 76}, 65),
    ],
)
async def test_budget_aborts_without_partial_winner(limits, attempted):
    run = experiment(**limits)
    with pytest.raises(IncompleteRun):
        await run.run()
    assert len(run.receipts) == attempted
    assert all(len(v.rows) == 12 for v in run.cache.values())
    with pytest.raises(RuntimeError, match="新建"):
        await run.run()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        None,
        LLMResponse("{}"),
        LLMResponse("{}", LLMUsage(1, 1), "length"),
        LLMResponse("{}", LLMUsage(1, -1)),
        TimeoutError(),
    ],
)
async def test_missing_or_incomplete_receipt_terminates_before_promotion(bad):
    target = demo.Warehouse()
    working = target.chat
    n = 0

    async def fail_mid_candidate(*args, **kwargs):
        nonlocal n
        n += 1
        if n != 15:
            return await working(*args, **kwargs)
        if isinstance(bad, Exception):
            raise bad
        return bad

    target.chat = fail_mid_candidate
    run = experiment(target=target)
    with pytest.raises(IncompleteRun):
        await run.run()
    assert n == 15 and len(run.cache) == 1 and len(run.history) == 1
    assert not run.receipts[-1]["complete"]


def test_cli_emits_machine_readable_audit(capsys):
    demo.main(["--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "offline_simulation"
    assert report["usage_unit"] == "simulated_characters"
    assert report["external_requests"] == 0 and report["cases"] == 12
    assert report["attempts"][-1]["messages"][0]["role"] == "system"
    with pytest.raises(SystemExit):
        demo.main(["--live"])


@pytest.mark.asyncio
async def test_project_chat_client_separates_questions_from_corrections_over_mock_http():
    """Exercise the existing serializer and response parser, without opening any socket."""
    import httpx

    from packages.loop_core.llm_client import LLMClient, LLMConfig
    from packages.optimizers.instruction_evolution import DevCase, Task

    task = Task(
        contract="分拣档案。", editable="已接收的材料归档。", suffix="\n输出 archive 布尔值。"
    )
    cases = [
        DevCase(
            partition="dev",
            ident=f"sample-{i}",
            family=f"private-filename-{i}",
            condition="有撤回记录" if i < 2 else "正常",
            question=q,
            expected={"archive": i == 2},
        )
        for i, q in enumerate(["已接收，后由作者撤回。", "接收后收到撤回通知。", "已接收。"])
    ]
    changed = "已接收的材料若被撤回则不归档。"
    roles = []
    expected_requests = (
        (task.render(region), case.question)
        for region in (task.editable, changed)
        for case in cases
    )

    def respond(req):
        body = json.loads(req.content)
        messages = body["messages"]
        roles.append(body["model"])
        assert len(messages) == 2 and "private-filename" not in str(messages)
        if body["model"] == "editor":
            packet = json.loads(messages[1]["content"])
            assert packet["cases"][0]["expected"] == {"archive": False}
            assert packet["cases"][0]["actual"] == {"archive": True}
            content = {
                "action": "patch",
                "parent_hash": packet["parent_hash"],
                "find": task.editable,
                "replace": changed,
                "prediction": "纠正撤回情形",
                "evidence_ids": ["sample-0", "sample-1"],
                "preserve_ids": ["sample-2"],
            }
        else:
            prompt, question = next(expected_requests)
            assert messages == [
                {"role": "system", "content": prompt},
                {"role": "user", "content": question},
            ]
            content = {"archive": not ("撤回" in prompt and "撤回" in question)}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(content)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        target, proposer = [
            LLMClient(LLMConfig(model_name=name, api_base="https://offline.invalid"))
            for name in ("target", "editor")
        ]
        target._client = proposer._client = http
        report = await experiment(task=task, cases=cases, proposer=proposer, target=target).run()
    assert roles == ["target"] * 3 + ["editor"] + ["target"] * 3
    assert report["calls"] == 7 and report["tokens"] == 175
    assert report["versions"]["E3"]["correct"] == 3
    assert report["versions"]["E3"]["text"] == task.render(changed)
    assert report["outcome"] == "first_only"
