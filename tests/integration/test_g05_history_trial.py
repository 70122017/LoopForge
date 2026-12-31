"""No credentials or real model calls. Only historical D and the new paired fixtures."""

import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import g05_history_trial as s
from packages.benchmark.materials import canonical, digest, load


@pytest.mark.asyncio
async def test_screen_and_literal_rules():
    screen = await s.history.screen()
    assert screen["eligible"] == ["custody"] and len(screen["tasks"]) == 5
    assert screen["tasks"]["venue"]["regressed"] == ["D10"]
    assert screen["tasks"]["custody"]["fixed"] == ["D07", "D09", "D10"]
    assert screen["tasks"]["custody"]["remaining"] == ["D11"]
    assert len(screen["controls"]) == 8
    audit = s.history.rule_audit()
    assert audit["all_states"] == 192 and audit["active_account_changes"] == 16
    assert [r["total_mismatches"] for r in audit["versions"].values()] == [8, 4, 3]
    assert audit["versions"]["old_M3"]["active_errors"] == {
        "desk->register": 1,
        "register->desk": 2,
    }


def test_pairs_disjoint_from_development_and_differ_in_only_one_fact():
    probes = s.probes()
    assert len(probes) == len({s.history.signature(r["facts"]) for r in probes}) == 24
    assert not {s.history.signature(r["facts"]) for r in probes} & {
        s.history.signature(json.loads(c.question)) for c in s.base.dev_cases()
    }
    assert Counter(r["source"] for r in probes) == {f"pair-{i:02}": 2 for i in range(1, 13)}
    for a, b in zip(probes[::2], probes[1::2], strict=True):
        fields = [k for k in a["facts"] if a["facts"][k] != b["facts"][k]]
        assert len(fields) == 1
        for r in (a, b):
            assert all(str(v) in r["question"] for v in r["facts"].values())
    assert [s.history.route(r["facts"]) for r in probes] == [
        "desk",
        "register",
        "register",
        "desk",
        "desk",
        "desk",
        "desk",
        "desk",
        "desk",
        "reconcile",
        "reconcile",
        "desk",
        "desk",
        "desk",
        "risk",
        "close",
        "close",
        "risk",
        "desk",
        "risk",
        "risk",
        "desk",
        "desk",
        "close",
    ]


def simulate(path, mode):
    p0, e1 = s.previous.seed()[2].values()
    cases = {c.question: c for c in s.base.dev_cases()}
    validation = {r["question"]: r for r in s.probes()}
    calls = []

    def serve(req):
        assert str(req.url) == s.base.ENDPOINT and "authorization" not in req.headers
        body = json.loads(req.content)
        calls.append(body)
        sys, user = [m["content"] for m in body["messages"]]
        if user in cases:
            case = cases[user]
            if len(calls) <= 24:
                v = {p0.text: p0, e1.text: e1}[sys]
                reply = v.rows[case.ident]["actual"].copy()
                if mode == "no_error" and case.ident == "D11" and v is e1:
                    reply = case.expected
                if mode == "original_drift" and case.ident == "D09" and v is p0:
                    reply = case.expected
                if mode == "lost_control" and case.ident == "D01" and v is e1:
                    reply["route"] = "desk"
            else:
                assert mode == "different" and not (path / "frozen.json").exists()
                reply = case.expected
        elif user in validation:
            assert (path / "frozen.json").is_file() and load(path / "recheck.json")["passed"]
            assert sys in {v["text"] for v in load(path / "frozen.json").values()}
            assert body == {**s.base.TARGET, "messages": s.messages(sys, user)}
            r = validation[user]
            status = {p0.text: "P0", e1.text: "E1"}.get(sys, "reference")
            reply = {"route": s.history.route(r["facts"], status), "count": r["facts"]["批数"]}
        else:
            assert (
                sys == s.SHARED_EDITOR
                and body["temperature"] == s.base.EDIT_SETTINGS["temperature"]
            )
            assert (path / "recheck.json").exists() and not (path / "frozen.json").exists()
            packet = json.loads(user)
            assert {c["question"] for c in packet["cases"]} == set(cases)
            assert not any(q in user for q in validation)
            if "history" in packet and mode == "different":
                reply = {
                    "action": "patch",
                    "parent_hash": packet["parent_hash"],
                    "find": "款项未入账且正本核验通过",
                    "replace": "双人复核完成且正本核验通过",
                    "evidence_ids": ["D11", "D09"],
                    "preserve_ids": ["D09"],
                    "prediction": "测试复核条件",
                }
            else:
                reply = {"action": "no_change", "reason": "测试"}
        return httpx.Response(
            200,
            json={
                "model": s.base.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(reply)}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 32},
            },
        )

    return calls, httpx.MockTransport(serve)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["no_error", "original_drift", "lost_control", "same", "different"]
)
async def test_gate_and_isolation(tmp_path, mode):
    calls, transport = simulate(tmp_path, mode)
    async with httpx.AsyncClient(transport=transport) as client:
        r = await s.conduct(tmp_path, client)
    assert r == await s.conduct(tmp_path)
    assert len(calls) == r["usage"]["requests"] <= 222
    if mode not in ("same", "different"):
        assert len(calls) == 24 and not r["gate"]
        assert not (tmp_path / "frozen.json").exists() and r["validation"] is None
        assert not r["editor_calls"]
        return
    assert r["gate"] and r["common_input"] == (await s.history.screen())["fork"]["shared_hash"]
    assert r["validation"]["unique"] == (2 if mode == "same" else 3)
    assert len(calls) == (78 if mode == "same" else 113)
    assert r["validation"]["correct"]["B"] == 21
    assert r["history_effect_pp"] == (None if mode == "same" else 12.5)
    assert r["editor_calls"] == (6 if mode == "same" else 5)
    if mode == "different":
        assert r["validation"]["pairs"]["E-D"]["delta"]["fixed"] == ["Q01", "Q03", "Q07"]
    a = tmp_path / "receipt-001.json"
    a.write_text(canonical({**load(a), "content": "tampered"}))
    with pytest.raises(s.StopSearch):
        await s.conduct(tmp_path)


@pytest.mark.asyncio
async def test_budget_and_material_guards(tmp_path):
    wire = s.Wire(tmp_path, object())
    job = [s.messages("test", "x")]
    with pytest.raises(s.StopSearch, match="unplanned"):
        await wire.batch("D", "repeat", "g05_answer", job)
    with pytest.raises(s.StopSearch, match="recheck only"):
        await wire.batch("V", "frozen", "g05_answer", job)
    wire.allowed = {digest(job[0])}
    wire.spent = 999999
    with pytest.raises(s.StopSearch, match="CNY"):
        await wire.batch("D", "repeat", "g05_answer", job)
    wire.spent = 0
    wire.counts["check"] = 24
    with pytest.raises(s.StopSearch, match="request cap"):
        await wire.batch("D", "repeat", "g05_answer", job)
    wire.phase = "validation"
    with pytest.raises(s.StopSearch, match="frozen only"):
        await wire.batch("V", "frozen", "g05_edit", job)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_archived_trial_from_portable_receipts(tmp_path):
    data = load(s.history.CHECKPOINTS / "2026-12-22/g05a-history.json")
    assert digest(data) == "4514e9f43284db2f196048b0aeb4ca190fd6a0e759a6268e85be6b9f3a554f38"
    assert data["probes"] == s.probes()
    assert data["historical_rule_audit"] == s.history.rule_audit()

    def save(name, obj):
        (tmp_path / (name + ".json")).write_text(canonical(obj), encoding="utf-8")

    for part in ("protocol", "recheck", "development", "frozen", "result", "seal"):
        save(part, data[part])
    schedule = []
    for n, r in enumerate(data["receipts"], 1):
        assert n == r["n"]
        save(
            f"attempt-{n:03}",
            {k: r[k] for k in ("n", "stage", "arm", "role", "body", "input_bound", "reserve")},
        )
        save(f"receipt-{n:03}", r)
        if r["stage"] == "V":
            schedule.append(r["body"])
    save("schedule", schedule)
    result = await s.conduct(tmp_path)
    assert result["usage"]["requests"] == 185 and result["editor_calls"] == 5
    assert len(schedule) == 96 and result["validation"]["unique"] == 4
    assert result["common_input"] == data["protocol"]["screen"]["fork"]["shared_hash"]
    assert data["recheck"]["changed"] == {"P0": [], "E1": []}
    assert result["dev_correct"] == dict(zip("ABCDE", [8, 11, 11, 12, 12], strict=True))
    val = result["validation"]
    frozen = data["frozen"]
    assert val["correct"] == dict(zip("ABCDE", [21, 23, 23, 22, 22], strict=True))
    assert frozen["B"]["hash"] == frozen["C"]["hash"]
    assert frozen["D"]["hash"] != frozen["E"]["hash"]
    assert val["sheets"][frozen["D"]["hash"]] == val["sheets"][frozen["E"]["hash"]]
    assert val["wrong"]["D"] == val["wrong"]["E"] == ["Q02", "Q03"]
    assert [k for k, v in val["keys"].items() if v["route"] == "register"] == ["Q02", "Q03"]
    assert val["pairs"]["E-B"]["delta"]["regressed"] == ["Q02"]
    assert val["pairs"]["E-B"]["delta"]["fixed"] == []
    assert result["history_effect_pp"] == 0 and result["status"] == "different_deliveries"
    assert {k: len(v) for k, v in val["complete_pairs"].items()} == dict(
        zip("ABCDE", [9, 11, 11, 10, 10], strict=True)
    )
    steps = {r["slot"]: r for r in data["development"]["attempts"]}
    assert steps["M2"]["comparison"]["regressed"] == ["D09"]
    assert steps["M3"]["comparison"]["fixed"] == ["D11"]
    # Distinguish literal written rules from the behavior actually measured on the model.
    m2, m3 = (json.loads(steps[k]["response"])["replace"] for k in ("M2", "M3"))
    assert (
        m2.replace("勾稽相符且复核双人完成且款项已入账", "款项已入账且勾稽相符且复核双人完成") == m3
    )
    assert "款项未入账且正本核验通过则交登记岗" in m3
    assert "入口为服务专席" in frozen["D"]["text"] and "入口为运营平台" in frozen["D"]["text"]
    q2 = data["probes"][1]["facts"]
    assert q2["正本"] == "核验通过" and q2["款项"] == "未入账" and q2["入口"] == "托管柜面"
    assert val["sheets"][frozen["E"]["hash"]]["Q02"]["actual"]["route"] == "desk"
