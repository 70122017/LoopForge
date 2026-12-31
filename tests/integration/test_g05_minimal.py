"""G05a-5. No external calls, independent of the local run directory."""

import json
from dataclasses import replace

import httpx
import pytest

from packages.benchmark import g05_minimal as s
from packages.benchmark import g05_minimal_trial as t
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_minimal import propose


@pytest.mark.asyncio
async def test_historical_witness_and_control_ablation():
    result = await s.offline()
    assert result == load(t.policy.CHECKPOINTS / "2026-12-22/g05a-minimal-offline.json")
    assert result["external_requests"] == 0
    report = result["custody"]
    d = report["decision"]
    assert [(row["id"], row["before"], row["after"]) for row in d["steps"]] == [
        ("D11", 43, 7),
        ("D09", 7, 4),
        ("D05", 4, 1),
    ]
    assert d["removed"] == ["款项", "未入账"] and d["added"] == ["复核", "双人完成"]
    assert d["projected_fixes"] == ["D11"] and "D09" in d["patch"]["preserve_ids"]
    assert report["candidate_text"] == report["parent_text"].replace(
        "变更且款项未入账", "变更且复核双人完成"
    )
    assert report["channel_variants"]["candidate"] == 36
    assert report["channel_variants"]["parent"] == 33
    assert report["channel_variants"]["lost"] == []
    assert len(report["without_control"]) == 10
    assert [i for i, r in report["without_control"].items() if not r["same_edit"]] == ["D05"]
    assert report["without_control"]["D05"]["survivors"] == 4
    assert report["without_control"]["D05"]["reason"] == "ambiguous"


@pytest.mark.asyncio
async def test_original_and_controlled_public_cases():
    result = await s.offline()
    assert [r["decision"]["reason"] for r in result["originals"].values()] == [
        "missing_branch",
        "missing_branch",
        "no_supported_group",
    ]
    assert all(x["parent"] == x["kept"] for x in result["originals"].values())
    p, skill = result["controlled_faults"].values()
    assert p["public_regression"] == [6, 8, 8] and skill["public_regression"] == [7, 9, 9]
    assert skill["kept"].startswith("---\nname: review\n---\n")
    for v in (p, skill):
        assert v["development"] == [9, 12, 12]
        assert v["decision"]["safe_after_controls"] == 3 and v["decision"]["survivors"] == 1
        assert v["regression_changes"]["regressed"] == []


@pytest.mark.asyncio
async def test_public_labels_are_not_used_for_repair():
    f = s.public.read_suite().tasks[1]
    a = await s.public_check(f, s.FAULTS[f.name])
    source, attrs, _ = f.regression[0]
    f.regression[0] = (source, attrs, "停止")
    b = await s.public_check(f, s.FAULTS[f.name])
    assert a["decision"] == b["decision"] and a["kept"] == b["kept"]
    assert a["public_regression"] != b["public_regression"]


@pytest.mark.asyncio
async def test_refuses_unknown_fields_execution_drift_and_unverified_evidence():
    engine = await s.custody_input()
    assert propose(**(engine | {"groups": None}))["reason"] == "no_supported_group"
    assert propose(**(engine | {"extract": lambda _: {}}))["reason"] == "unknown_facts"
    parent = engine["parent"]
    with pytest.raises(ValueError, match="stale"):
        propose(**(engine | {"parent": replace(parent, text=parent.text + "x")}))
    with pytest.raises(ValueError, match="renderer|unsupported"):
        propose(**(engine | {"render": lambda _: parent.region}))
    parent.rows["D11"]["actual"]["route"] = "register"
    assert propose(**engine)["reason"] == "execution_mismatch"


@pytest.mark.asyncio
async def test_no_silent_fallback_to_a_regressing_singleton():
    engine = await s.custody_input()
    c = engine["cases"][8]
    # A new protected reversal has exactly the properties of the currently missed case.
    new = engine["cases"][10].model_copy(
        update={
            "ident": "Z01",
            "family": "extra",
            "expected": c.expected | {"route": "desk", "count": 8},
        }
    )
    engine["cases"] = (*engine["cases"], new)
    engine["parent"].rows["Z01"] = s.grade(canonical(new.expected), new.expected)
    d = propose(**engine)
    assert d["reason"] == "no_safe_edit" and d["patch"] is None


def test_probe_pairing_and_grading():
    rows = t.probes()
    assert len(rows) == 24
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        assert a["source"] == b["source"]
        assert sum(v != b["facts"][k] for k, v in a["facts"].items()) == 1
        for r in (a, b):
            assert all(str(v) in r["question"] for v in r["facts"].values())
    assert [t.policy.route(r["facts"]) for r in rows] == [
        *(["register"] * 8),
        "desk",
        "register",
        "register",
        "desk",
        "desk",
        "register",
        "register",
        "desk",
        "reconcile",
        "desk",
        "desk",
        "reconcile",
        "risk",
        "close",
        "close",
        "desk",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["gain", "tie", "regress"])
async def test_live_schedule_gate_and_local_replay(tmp_path, mode):
    calls = []
    _, texts = await t.freeze()
    development = {c.question: c for c in s.base.dev_cases()}
    fresh = {r["question"]: r for r in t.probes()}

    def respond(request):
        body = json.loads(request.content)
        assert str(request.url) == s.base.ENDPOINT and "authorization" not in request.headers
        system, user = [m["content"] for m in body["messages"]]
        assert system in texts.values() and body == {
            **s.base.TARGET,
            "messages": t.messages(system, user),
        }
        calls.append(body)
        if user in development:
            assert len(calls) <= 24 and system != texts["D"]
            c = development[user]
            reply = c.expected.copy()
            if c.ident == "D11" and (system == texts["B"] or mode == "tie"):
                reply["route"] = "desk"
            if c.ident == "D09" and mode == "regress" and system == texts["M"]:
                reply["route"] = "desk"
        else:
            assert len(calls) > 24 and mode == "gain" and (tmp_path / "development.json").is_file()
            attrs = fresh[user]["facts"]
            reply = {"route": t.policy.route(attrs), "count": attrs["批数"]}
        return httpx.Response(
            200,
            json={
                "model": s.base.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(reply)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await t.conduct(tmp_path, client)
    assert len(calls) == len({digest(c) for c in calls}) == (96 if mode == "gain" else 24)
    assert result == await t.conduct(tmp_path)
    if mode == "gain":
        assert result["validation"]["complete_pairs"]["M"] == 12
    else:
        assert result["validation"] is None and not (tmp_path / "schedule-V.json").exists()
    first = tmp_path / "receipt-001.json"
    first.write_text(canonical(load(first) | {"content": "tampered"}))
    with pytest.raises(s.base.StopSearch):
        await t.conduct(tmp_path)


@pytest.mark.asyncio
async def test_only_planned_answers_within_budget(tmp_path):
    wire = t.Wire(tmp_path, object())
    job = [t.messages("system", "test")]
    wire.pending = [digest(job[0])]
    for stage, role in [("V", "g05_answer"), ("T", "g05_answer"), ("D", "g05_edit")]:
        with pytest.raises(t.StopSearch, match="outside"):
            await wire.batch(stage, "frozen", role, job)
    wire.spent = t.MICRO - 1
    with pytest.raises(t.StopSearch, match="CNY"):
        await wire.batch("D", "frozen", "g05_answer", job)
    wire.counts["D"] = 24
    with pytest.raises(t.StopSearch, match="request cap"):
        await wire.batch("D", "frozen", "g05_answer", job)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_reconstruct_frozen_trial_and_audit_literal_execution_gap(tmp_path):
    from itertools import product

    a = load(t.policy.CHECKPOINTS / "2026-12-22/g05a-minimal.json")
    assert digest(a) == "b6c4b4ed969ddb8fbe9e20c49b25eff9d96513b50ed9c3945c47364f15b923cd"

    def save(name, value):
        (tmp_path / (name + ".json")).write_text(canonical(value), encoding="utf-8")

    for part in ("protocol", "frozen", "development", "result", "seal"):
        save(part, a[part])
    jobs = []
    for i, c in enumerate(t.base.dev_cases()):
        for k in "BM" if i % 2 == 0 else "MB":
            jobs.append(t.messages(a["frozen"][k], c.question))
    save("schedule-D", [digest(m) for m in jobs])
    for n, (r, job) in enumerate(zip(a["receipts"], jobs, strict=True), 1):
        assert r["n"] == n and r["stage"] == "D" and r["role"] == "g05_answer"
        assert digest({**t.base.TARGET, "messages": job}) == r["body"]
        save(
            f"attempt-{n:03}",
            {k: r[k] for k in ("n", "stage", "arm", "role", "body", "input_bound", "reserve")},
        )
        save(f"receipt-{n:03}", r)
    result = await t.conduct(tmp_path)
    assert result["usage"]["requests"] == 24 and result["validation"] is None
    assert result["gate"]["reason"] == "no_gain" and result["gate"]["still_wrong"] == ["D11"]
    assert a["development"]["rows"]["B"] == a["development"]["rows"]["M"]
    fields = t.base.VOCAB.facts
    for k, n in [("B", 16), ("M", 0)]:
        block = a["frozen"][k].removeprefix(t.base.TASK.prefix).removesuffix(t.base.TASK.suffix)
        rules = s.parse_custody(block)
        states = [dict(zip(fields, vals, strict=True)) for vals in product(*fields.values())]
        audit = a["posthoc_route_only"][k]
        assert len(states) == audit["domain_size"] == 768
        assert (
            sum(rules.decide(row) != t.policy.route(row) for row in states)
            == n
            == audit["disagreements_with_policy"]
        )
        differences = []
        for c in t.base.dev_cases():
            literal = rules.decide(json.loads(c.question))
            observed = a["development"]["rows"][k][c.ident]["actual"]["route"]
            if literal != observed:
                differences.append(
                    {
                        "case": c.ident,
                        "expected": c.expected["route"],
                        "literal": literal,
                        "observed": observed,
                    }
                )
        assert differences == audit["literal_vs_response"]
    assert a["posthoc_route_only"]["M"]["literal_vs_response"] == [
        {"case": "D11", "expected": "register", "literal": "register", "observed": "desk"}
    ]
