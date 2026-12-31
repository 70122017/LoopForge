"""Network-free continuation and paired regression checks."""

import json

import httpx
import pytest

from packages.benchmark import g05_memory as study
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import Patch, apply_patch


async def seeded():
    engine = study.Continuation(None)
    base = await engine._evaluate(engine.task.editable)
    first, _ = await engine._attempt("C1", base, base)
    assert first.correct == 11 and base.correct == 8
    return engine, base, first


@pytest.mark.asyncio
async def test_same_patch_only_allowed_with_confirmed_history():
    engine, _, first = await seeded()
    _, plain = engine._edit_request("E2", first, None)
    _, memo = engine._edit_request("M2", first, None)
    assert plain["cases"] == memo["cases"]
    assert not plain["groups"][0]["eligible"]
    assert memo["groups"][0]["historical_ids"] == ["D09"]
    assert memo["groups"][0]["current_ids"] == ["D11"]
    assert memo["groups"][0]["supporting_families"] == 2
    assert memo["protected_behaviors"]["D09"] == ["route", "count"]

    def patch(ids):
        return Patch(
            action="patch",
            parent_hash=first.key,
            find="款项未入账且正本核验通过",
            replace="双人复核完成且正本核验通过",
            evidence_ids=ids,
            preserve_ids=["D09"],
            prediction="用另一条核验条件",
        )

    def apply(packet, ids):
        return apply_patch(engine.task, engine.cases, first, patch(ids), packet["groups"])

    assert "双人复核完成" in apply(memo, ["D09", "D11"])
    for packet, ids in (
        (memo, ["D09"]),
        (memo, ["D11"]),
        (memo, ["D07", "D11"]),
        (plain, ["D09", "D11"]),
        (memo, ["D09", "D09"]),
    ):
        with pytest.raises(ValueError):
            apply(packet, ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["family", "condition", "direction", "rejected", "stale"])
async def test_history_must_be_same_group_and_a_verified_ancestor(change):
    engine, base, first = await seeded()
    if change == "stale":
        with pytest.raises(ValueError):
            engine._edit_request("M2", base, None)
        return
    if change == "rejected":
        engine.history[0]["reason"] = "regression"
        engine.history[0]["retained"] = base.key
        _, packet = engine._edit_request("M2", base, None)
    else:
        if change == "direction":
            base.rows["D09"]["actual"]["route"] = "risk"
        else:
            cases = list(engine.cases)
            cases[8] = cases[8].model_copy(
                update={change: cases[10].family if change == "family" else "其他业务"}
            )
            engine.cases = tuple(cases)
        _, packet = engine._edit_request("M2", first, None)
    assert not any(g["historical_ids"] for g in packet["groups"])


@pytest.mark.asyncio
@pytest.mark.parametrize("harm", [True, False])
async def test_paired_continuation_full_replay_and_protection(tmp_path, harm):
    expected = {c.question: c.expected for c in study.base.dev_cases()}
    fresh = {r["question"] for r in study.probes()}
    edits = []

    def respond(request):
        body = json.loads(request.content)
        assert str(request.url) == study.base.ENDPOINT and "authorization" not in request.headers
        system, user = [m["content"] for m in body["messages"]]
        if user in fresh:
            assert (tmp_path / "frozen.json").exists() and "expected" not in system
            answer = {"route": "desk", "count": 1}
        elif user in expected:
            answer = expected[user].copy()
            if "有误" in system and answer["route"] == "register" and answer["count"] == 1:
                answer["route"] = "desk"
        else:
            packet = json.loads(user)
            assert {c["question"] for c in packet["cases"]} == expected.keys()
            assert all(q not in user for q in fresh)
            edits.append(packet)
            if system == study.MEMORY_EDITOR:
                trail = packet["memory"]
                assert [r["attempt"] for r in trail] in (["C1"], ["C1", "M2"])
                if len(trail) > 1:
                    assert trail[-1]["regressed"] == ["D09"]
                    assert "D09" in packet["last_rejection"]["harm"]
                answer = {
                    "action": "patch",
                    "parent_hash": packet["parent_hash"],
                    "find": "其余交受理台。",
                    "replace": ("有误" if harm and len(trail) == 1 else "正确")
                    + "。其余交受理台。",
                    "evidence_ids": ["D09", "D11"],
                    "preserve_ids": ["D09"],
                    "prediction": "测试",
                }
            else:
                assert "memory" not in packet
                answer = {"action": "no_change", "reason": "对照"}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(answer)}}],
                "model": study.base.MODEL,
                "usage": {"prompt_tokens": 100, "completion_tokens": 25},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await study.conduct(tmp_path, client)
    assert result["dev"] == {"P0": 8, "E1": 11, "R3": 11, "E3": 11, "M3": 12}
    assert len(edits) == (6 if harm else 5)
    assert result["new"]["unique"] == 3 and result["per_stage"]["V"]["requests"] == 36
    assert result["usage"]["requests"] == (66 if harm else 53)
    assert digest(await study.conduct(tmp_path)) == digest(result)
    rec = tmp_path / "receipt-001.json"
    rec.write_text(canonical({**load(rec), "content": "changed"}))
    with pytest.raises(study.StopSearch):
        await study.conduct(tmp_path)


@pytest.mark.asyncio
async def test_budget_and_stages_reject_before_any_request(tmp_path):
    wire = study.BudgetWire(tmp_path, object())
    wire.spent = study.MICRO - 1
    with pytest.raises(study.StopSearch, match="CNY"):
        await wire.batch("D", "R2", "g05_edit", [study.messages("a", "b")])
    wire.spent = 0
    wire.counts["edit"] = 6
    with pytest.raises(study.StopSearch, match="request cap"):
        await wire.batch("D", "E2", "g05_edit", [study.messages("a", "b")])
    with pytest.raises(study.StopSearch):
        await wire.batch("T", "frozen", "g05_answer", [study.messages("a", "b")])
    assert not list(tmp_path.iterdir())


def test_no_default_paid_action(capsys):
    study.main([])
    assert json.loads(capsys.readouterr().out)["external_requests"] == 0
    with pytest.raises(SystemExit):
        study.main(["--live", "bad"])
    with pytest.raises(SystemExit):
        study.main(["--live", "bad", "--confirm-138-requests-1-cny"])


@pytest.mark.asyncio
async def test_portable_replay_of_77_receipts(tmp_path):
    """Rebuild all editor requests and rescore all target replies without the local run directory."""
    archive = load(study.base.ROOT / "docs/checkpoints/2026-12-22/g05a-memory.json")
    seal = "de2f7d6c258fd45339c2840890adc7ad460a529b45cfaafbc05172619185f845"
    assert digest(archive["result"]) == seal == archive["seal"]["sha256"]
    assert digest(archive["receipts"]) == archive["result"]["ledger"]
    assert digest(archive["protocol"]) == archive["result"]["protocol"]
    assert digest(archive["frozen"]) == archive["result"]["frozen"]
    assert len(archive["receipts"]) == 77

    def write(name, value):
        (tmp_path / (name + ".json")).write_text(canonical(value), encoding="utf-8")

    fields = ("arm", "body", "input_bound", "n", "reserve", "role", "stage")
    schedule = []
    for i, rec in enumerate(archive["receipts"], 1):
        assert rec["n"] == i
        write(f"attempt-{i:03}", {k: rec[k] for k in fields})
        write(f"receipt-{i:03}", rec)
        if rec["stage"] == "V":
            schedule.append(rec["body"])
    write("schedule", schedule)
    write("frozen", archive["frozen"])
    wire = study.BudgetWire(tmp_path, None)
    run = await study.Continuation(wire).run()
    assert digest(run) == archive["development_hash"]
    assert run["versions"] == archive["frozen"]
    memory = next(e for e in run["attempts"] if e["slot"] == "M2")
    packet = json.loads(memory["messages"][1]["content"])
    assert {k: packet[k] for k in ("memory", "groups")} == archive["memory_request"]
    assert memory["comparison"]["fixed"] == ["D11"]
    assert memory["comparison"]["regressed"] == []
    assert await study.assess(wire, run["versions"]) == archive["result"]["new"]
    assert wire.rows == archive["receipts"]
    assert study.base.usage(wire.rows) == archive["result"]["usage"]
