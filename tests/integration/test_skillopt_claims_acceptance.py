"""Independent checks of the frozen three-way comparison. No live requests."""

import json
from collections import Counter
from itertools import permutations

import httpx
import pytest

from packages.benchmark import skillopt_claims_acceptance as trial
from packages.benchmark.materials import canonical, digest, load
from tests.public_rehearsal import claims


@pytest.fixture(autouse=True)
def prior_validation(monkeypatch):
    # Only the early study's unused comparison list is private. Keep both actual scored
    # cohorts, their original hashes, frozen versions and acceptance receipts unchanged.
    private = trial.search.claims.DATA.parent / "g05_claims" / "validation.json"
    monkeypatch.setattr(
        trial, "load", lambda path: claims("validation") if path == private else load(path)
    )


def test_frozen_schedule_and_scope(tmp_path):
    plan, cases, jobs = trial.prepare()
    assert digest(plan) == "767608d5d001cde3001d64c643c3e93bd9f0c9a8977b08aa213e4cd8ce0e5e06"
    assert len(cases) == 48 and len(jobs) == 144
    assert len({(i, a) for i, a, _ in jobs}) == 144
    assert Counter(c["group"] for c in cases.values()) == {
        "received": 12,
        "pending": 12,
        "other": 24,
    }
    rows = load(trial.DATA)
    for g in ("received", "pending", "other"):
        order = Counter(
            tuple(a for j, a, _ in jobs if j == i) for i, c in cases.items() if c["group"] == g
        )
        assert order == {p: 4 if g == "other" else 2 for p in permutations(trial.ARMS)}
    for i, a, payload in jobs:
        system, user = payload["messages"]
        assert user == {"role": "user", "content": rows[int(i[1:]) - 1][1]}
        assert digest(system["content"].encode()) == plan["texts"][a]
        assert cases[i]["expected"] not in canonical(payload)
        expected = json.loads(cases[i]["expected"])
        assert type(expected["amount"]) is int and f"{expected['amount']}元" in user["content"]
        assert type(expected["urgent"]) is type(expected["notify"]) is bool
    meter = trial.AcceptanceMeter(tmp_path, plan["schedule"])
    i, a, request = jobs[0]
    assert meter.check_scope(a, "target", i, request) == a
    with pytest.raises(trial.StopSearch):
        meter.check_scope(a, "target", i, jobs[1][-1])
    with pytest.raises(trial.StopSearch):
        meter.check_scope(a, "optimizer", i, request)


@pytest.mark.asyncio
async def test_once_per_version_and_field_loss_veto(tmp_path, monkeypatch):
    plan, cases, jobs = trial.prepare()
    seen = []

    async def simulated(self, request):
        ident, arm, expected = jobs[len(seen)]
        assert str(request.url) == trial.ENDPOINT and json.loads(request.content) == expected
        seen.append((ident, arm))
        output = json.loads(cases[ident]["expected"])
        if ident == "H01" and arm != "round2":
            output["notify"] = not output["notify"]
        if ident == "H02":
            output["amount"] += 1
            if arm == "round2":
                output["urgent"] = not output["urgent"]
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 99, "completion_tokens": 12},
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(output)}}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulated)
    record = await trial.conduct(tmp_path, plan, key="offline")
    result = await trial.review(record)
    assert len(seen) == len(set(seen)) == 144
    diff = result["round2_vs_round1"]
    assert diff["fixed"] == ["H01"] and not diff["regressed"]
    assert diff["lost_checks"] == {"H02": ["/urgent"]} and not diff["passed"]


@pytest.mark.asyncio
async def test_acceptance_replays_and_rescores_every_answer(monkeypatch):
    async def offline(*args, **kwargs):
        pytest.fail("an acceptance replay must not send requests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    record = load(trial.ARCHIVE)
    assert digest(record) == "6bf1005ce98e27f9e9653a6371bd70eda3166bda13a62aa5207050ea86c2ea1d"
    result = await trial.review(record)
    assert result["correct"] == {"original": 24, "round1": 35, "round2": 46}
    assert result["round2_vs_round1"] == {
        "fixed": [f"H{i:02}" for i in range(1, 13)],
        "regressed": ["H43"],
        "lost_checks": {"H43": ["$", "/route"]},
        "passed": False,
    }
    assert result["remaining"]["round2"] == ["H20", "H43"]
    assert not result["round2_vs_original"]["passed"]
    plan, cases, jobs = trial.prepare()
    answers = record["receipts"]
    assert len(answers) == plan["max_calls"] == 144
    assert (
        sum(2 * r["input"] + 8 * r["output"] for r in answers)
        == record["peak_uncached_micro_cny"]
        <= 500000
    )
    good = {a: set() for a in trial.ARMS}
    fields = {a: set() for a in trial.ARMS}
    for n, (r, (i, a, req)) in enumerate(zip(answers, jobs, strict=True), 1):
        assert (r["n"], r["case"], r["arm"], r["request_sha256"]) == (n, i, a, digest(req))
        assert r["model"] == "deepseek-flash" and r["role"] == "target"
        y = json.loads(r["content"])
        ref = json.loads(cases[i]["expected"])
        if canonical(y) == canonical(ref):
            good[a].add(i)
        for k, v in ref.items():
            if canonical(y.get(k)) == canonical(v):
                fields[a].add((i, "/" + k))
    for a in trial.ARMS:
        assert result["correct"][a] == len(good[a])
        assert set(result["remaining"][a]) == cases.keys() - good[a]
    for a, b in (("round1", "original"), ("round2", "original"), ("round2", "round1")):
        diff = result[f"{a}_vs_{b}"]
        assert diff["fixed"] == sorted(good[a] - good[b])
        assert diff["regressed"] == sorted(good[b] - good[a])
        assert fields[b] - fields[a] == {
            (i, k) for i, keys in diff["lost_checks"].items() for k in keys if k.startswith("/")
        }


@pytest.mark.asyncio
async def test_autonomous_frozen_comparison_is_independent_and_never_reselects(monkeypatch):
    async def offline(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    record = load(trial.NEW_ARCHIVE)
    assert digest(record) == "efba228e8386ed54ef5d7eb9a77e2c012b9a37d9560a24214a05473a9c0b752b"
    result = await trial.review(record)
    plan, cases, jobs = trial.prepare(autonomous=True)
    assert plan["retained_before_test"] == "round1"
    assert len(cases) == 24 and len(jobs) == len(record["receipts"]) == 72
    source = load(trial.search.AUTONOMOUS)
    assert not any(q[1] in canonical(source) for q in load(trial.NEW_DATA))
    assert source["result"]["selected"] == 1
    assert record["peak_uncached_micro_cny"] == 74574
    assert result["correct"] == {"original": 11, "round1": 23, "round2": 24}
    assert result["round2_vs_round1"] == {
        "fixed": ["H06"],
        "regressed": [],
        "lost_checks": {},
        "passed": True,
    }
    assert not result["round1_vs_original"]["passed"]
    assert result["round1_vs_original"]["lost_checks"] == {"H06": ["/urgent"]}
    assert result["round2_vs_original"]["passed"]
    correct = {arm: set() for arm in trial.ARMS}
    for row, (ident, arm, request) in zip(record["receipts"], jobs, strict=True):
        assert (row["case"], row["arm"], row["request_sha256"]) == (ident, arm, digest(request))
        assert cases[ident]["expected"] not in canonical(request)
        value = json.loads(row["content"])
        if canonical(value) == cases[ident]["expected"]:
            correct[arm].add(ident)
        if ident == "H06":
            assert value["urgent"] == (arm != "round1") and value["notify"] == (arm == "original")
    assert {k: len(v) for k, v in correct.items()} == result["correct"]
    assert correct["round2"] - correct["round1"] == {"H06"}
