"""All HTTP traffic in these tests is synthetic. No external provider or private partitions."""

import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import g05_wording as w
from packages.benchmark.materials import canonical, digest, load


def test_roundtrip_and_frozen_envelope():
    cfg, texts = w.freeze()
    assert cfg["audit"]["states"] == 768
    assert cfg["audit"]["disagreements_vs_M"] == dict.fromkeys(w.ARMS, 0)
    assert cfg["L"] == load(w.ARCHIVE)["protocol"]["probe_hash"]
    assert cfg["editable_chars"] == {"M": 90, "steps": 119, "table": 144, "json": 217}
    for style in w.wording.STYLES:
        changed = texts[style].replace("双人完成", "未完成")
        with pytest.raises(w.StopSearch, match="conditions"):
            w.equivalent({**texts, style: changed})
        with pytest.raises(w.StopSearch, match="envelope"):
            w.equivalent({**texts, style: texts[style] + "另有例外"})
        with pytest.raises(ValueError):
            w.wording.parse(w.region(texts[style])[:-1], w.study.ACTIONS, style)
    original = w.region(texts["json"])
    with pytest.raises(ValueError, match="Duplicate"):
        w.wording.parse(
            original.replace('{"状态":', '{"状态":"有效","状态":'), w.study.ACTIONS, "json"
        )
    obj = json.loads(original)
    obj["按顺序首次命中"].reverse()
    with pytest.raises(w.StopSearch, match="priority"):
        w.equivalent(
            {
                **texts,
                "json": w.base.TASK.render(
                    json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                ),
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "chosen"),
    [
        ("all_gain", "steps"),
        ("M_perfect", None),
        ("unstable", None),
        ("lost_count", None),
        ("only_table", "table"),
    ],
)
async def test_predeclared_gate_replay_and_scope(tmp_path, scenario, chosen, monkeypatch):
    checked = w.base.checked

    def development_only(name):
        assert name in ("D.json", "D-keys.json")
        return checked(name)

    monkeypatch.setattr(w.base, "checked", development_only)
    config, texts = w.freeze()
    labels = {text: name for name, text in texts.items()}
    dev = {c.question: c for c in w.base.dev_cases()}
    fresh = {r["question"]: r for r in w.previous.probes()}
    calls = Counter()
    route = w.policy.route

    def local_grade(facts):
        assert chosen and calls.total() == 192
        return route(facts)

    monkeypatch.setattr(w.policy, "route", local_grade)

    def mock(request):
        assert str(request.url) == w.base.ENDPOINT
        body = json.loads(request.content)
        system, user = [m["content"] for m in body["messages"]]
        arm = labels[system]
        assert body == {**w.base.TARGET, "messages": w.messages(system, user)}
        calls[arm, user] += 1
        if user in dev:
            assert calls.total() <= 144
            case = dev[user]
            answer = case.expected.copy()
            if case.ident == "D11" and (
                (arm == "M" and scenario != "M_perfect")
                or (scenario == "unstable" and calls[arm, user] == 2)
                or (scenario == "only_table" and arm != "table")
            ):
                answer["route"] = "desk"
            if (
                scenario == "lost_count"
                and arm != "M"
                and case.ident == "D09"
                and calls[arm, user] == 3
            ):
                answer["count"] += 1
        else:
            assert calls.total() > 144 and chosen and arm in ("M", chosen)
            assert load(tmp_path / "development.json")["winner"] == chosen
            facts = fresh[user]["facts"]
            answer = {"route": route(facts), "count": facts["批数"]}
        return httpx.Response(
            200,
            json={
                "model": w.base.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(answer)}}],
                "usage": {"prompt_tokens": 270, "completion_tokens": 10},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        result = await w.conduct(tmp_path, client, expected=digest(config))
    assert calls.total() == (192 if chosen else 144)
    assert all(calls[a, q] == 3 for a in w.ARMS for q in dev)
    assert result["winner"] == chosen
    if chosen:
        assert all(calls[a, q] == 1 for a in ("M", chosen) for q in fresh)
        assert result["validation"]["complete_pairs"] == {"M": 12, chosen: 12}
        assert result["validation"]["paired"]["groups"] == 12
    else:
        assert result["validation"] is None and not (tmp_path / "schedule-V.json").exists()
    assert await w.conduct(tmp_path) == result
    rec = tmp_path / "receipt-001.json"
    rec.write_text(canonical(load(rec) | {"content": "tampered"}))
    with pytest.raises(w.StopSearch):
        await w.conduct(tmp_path)


@pytest.mark.asyncio
async def test_fail_closed_before_network(tmp_path):
    wire = w.Wire(tmp_path, object())
    msg = w.messages("s", "q")
    wire.pending = [digest(msg)]
    for stage, role, m in [
        ("V", "g05_answer", msg),
        ("T", "g05_answer", msg),
        ("D", "g05_edit", msg),
        ("D", "g05_answer", w.messages("s", "other")),
    ]:
        with pytest.raises(w.StopSearch, match="outside"):
            await wire.batch(stage, "frozen", role, [m])
    wire.spent = w.MICRO - 1
    with pytest.raises(w.StopSearch, match="CNY"):
        await wire.batch("D", "frozen", "g05_answer", [msg])
    wire.counts["D"] = 144
    with pytest.raises(w.StopSearch, match="request cap"):
        await wire.batch("D", "frozen", "g05_answer", [msg])
    with pytest.raises(w.StopSearch, match="protocol changed"):
        await w.conduct(tmp_path, object(), expected="changed")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_replay_frozen_receipts_and_distinguish_rewording_from_new_conditions():
    from packages.benchmark import g05_wording_audit as audit

    record = load(audit.CHECKPOINT)
    assert digest(record) == "784fedd9d9038903eea0ea74afe86157f2d83f39cb615dc74859159f127b81f6"
    reviewed = await audit.replay(record)
    assert reviewed["usage"]["requests"] == 192
    assert reviewed["winner"] == "steps"
    assert reviewed["dev"] == {"M": [11, 12, 11], **dict.fromkeys(w.wording.STYLES, [12] * 3)}
    assert record["result"]["D11"] == {"M": 1, "steps": 3, "table": 3, "json": 3}
    validation = record["result"]["validation"]
    assert validation["correct"] == {"M": 22, "steps": 24}
    assert validation["paired"]["delta"]["fixed"] == ["L07", "L08"]
    assert not validation["paired"]["delta"]["critical_losses"]
    overlap = reviewed["overlap"]
    assert overlap["improved_sources"] == ["pair-04"]
    for i in validation["paired"]["delta"]["fixed"]:
        assert overlap["matched_development"][i] == ["D11"]
    assert overlap["seen"]["correct"] == {"M": 5, "steps": 7}
    assert overlap["unseen"]["correct"] == {"M": 17, "steps": 17}
    assert overlap["unseen"]["distinct_combinations"] == 13
    record["posthoc_business_overlap"]["unseen"]["correct"]["M"] = 15
    with pytest.raises(w.StopSearch, match="post-hoc audit mismatch"):
        await audit.replay(record)
