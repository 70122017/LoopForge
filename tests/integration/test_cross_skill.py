"""Full official worker, isolated DB and simulated model only."""

import asyncio
import json

import httpx
import pytest

from packages.benchmark import cross_skill as exp


@pytest.mark.parametrize("name", ["stock", "media"])
def test_cross(tmp_path, monkeypatch, name):
    pytest.importorskip("skillopt")
    p = exp.plan(name)
    by_q = {x["question"]: i for i, x in p["cases"].items()}
    assert len(by_q) == 48
    first = p["seed"].splitlines()[0]

    async def mock(self, req):
        system, user = [m["content"] for m in json.loads(req.content)["messages"]]
        if user in by_q:
            i = by_q[user]
            assert i.startswith("T") == (tmp_path / "freeze.json").exists()
            answer = (
                p["cases"][i]["expected_answer"]
                if system != p["seed"] or i[-1] in "02468"
                else "{}"
            )
        else:
            assert not any(q in user for q, i in by_q.items() if not i.startswith("D"))
            if system == p["editor"]:
                answer = exp.canonical({"prompt": "示例说明\n" + p["seed"]})
            elif "## Failed Trajectories" in user:
                answer = exp.canonical(
                    {
                        "patch": {
                            "edits": [
                                {"op": "replace", "target": first, "content": first + "请核实。"}
                            ]
                        }
                    }
                )
            elif "## Successful Trajectories" in user:
                answer = '{"patch":{"edits":[]}}'
            elif "update-size controller" in system:
                answer = '{"learning_rate":1}'
            elif "selected_indices" in system + user:
                answer = '{"selected_indices":[0]}'
            else:
                answer = exp.canonical(
                    {"edits": [{"op": "replace", "target": first, "content": first + "请核实。"}]}
                )
        return httpx.Response(
            200,
            request=req,
            json={
                "model": exp.MODEL,
                "usage": {"prompt_tokens": 300, "completion_tokens": 80},
                "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    got = asyncio.run(exp.conduct(tmp_path, p, "mock"))
    assert got["totals"] == {"original": 12, "direct": 24, "skillopt": 24}
    assert got["delivery"] == {"direct": True, "skillopt": True}
    assert got["costs"]["shared"]["calls"] == 24
    replay = tmp_path / "offline"
    replay.mkdir()

    async def forbid(*args):
        raise AssertionError("external request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    check = asyncio.run(exp.conduct(replay, p, "offline", got["receipts"]))
    assert exp.digest(check) == exp.digest(got)


def test_archived_cross_business_receipts():
    """Audit all physical calls, including continuations, without contacting a model."""
    import collections

    trials = [
        ("stock", 0, "c293f806a8c5dac36b30dd8f0354895d2df8fc14bd30d3eac04ff1efc77375bd"),
        ("media", 0, "6151752d9e41ca7e6b15a7514adac2f1b60002787fdbb3a7a409109f587527be"),
        ("media-official", 28, "e29e08e943a0565a3460fbcdf78352b1e7b51b80326d84f4cefa90539ada3461"),
        ("media-final", 56, "062ad1ff7f05f73f48bbeadabb8f94d5ac03c12a6fe4e828889a9b73c45e873b"),
    ]
    previous = None
    physical = []
    all_holdout = set()
    for name, prefix, h in trials:
        r = exp.load(exp.ARCHIVE / f"cross-{name}.json")
        assert exp.digest(r) == h
        questions = {c["question"]: i for i, c in r["plan"]["cases"].items()}
        holdout = {q for q, i in questions.items() if i.startswith("T")}
        assert len(holdout) == 24 and not holdout & all_holdout
        all_holdout.update(holdout)
        if prefix:
            assert previous is not None
            assert r["receipts"][:prefix] == previous["receipts"][:prefix]
            assert r["direct"] == previous["direct"]
        previous = r
        physical.extend(r["receipts"][prefix:])
        seen = set()
        for row in r["receipts"]:
            s, q = [m["content"] for m in row["messages"]]
            if row["role"] == "optimizer":
                assert not any(k in q + s for k, i in questions.items() if not i.startswith("D"))
                assert row["n"] <= r["cutoff"]
            else:
                assert (q in holdout) == (row["n"] > r["cutoff"])
                if q in holdout:
                    assert s in r["frozen"].values() and (s, q) not in seen
                    seen.add((s, q))
                    for arm, t in r["frozen"].items():
                        if s == t:
                            i = questions[q]
                            assert (
                                exp.score(
                                    exp.Grader(kind="json"), r["plan"]["cases"][i], row["content"]
                                )
                                == r["acceptance"][arm][i]
                            )
        assert len(seen) == 24 * len(set(r["frozen"].values()))
        assert max(r["costs"][a]["micro_cny"] for a in ("site", "direct")) <= 325300
    assert len(physical) == 459 and exp.usage(physical)["micro_cny"] == 758194
    assert all(
        x not in exp.canonical(row["messages"])
        for row in physical
        if row["role"] == "optimizer"
        for x in all_holdout
    )
    assert collections.Counter(x["role"] for x in physical) == {"optimizer": 27, "target": 432}


def test_archived_site_replays_both_media_edits(tmp_path, monkeypatch):
    """Use the original wire protocol, no acceptance data and no new model calls."""
    pytest.importorskip("skillopt")

    async def forbid(*args):
        raise AssertionError("external request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    archived = exp.load(exp.ARCHIVE / "cross-media-final.json")
    receipts = archived["receipts"][:80]
    meter = exp.TrialMeter(tmp_path, exp.plan("media"), receipts)
    meter.begin_search("site")
    engine = exp.create_engine("sqlite://")
    try:
        exp.Base.metadata.create_all(engine)
        site = asyncio.run(
            exp.search(exp.sessionmaker(bind=engine), meter, "offline", archive_adapter=True)
        )
    finally:
        engine.dispose()
    assert len(meter.receipts) == len(receipts) == 80
    for k in ("trace", "stop", "retained", "versions", "tokens"):
        assert site[k] == archived["site"][k]
    first, second = site["trace"]["attempts"]
    assert "applied_insert_after_fallback_append" in first["edit_statuses"]
    assert first["decision"] == second["decision"] == "accepted"
    assert second["parent_candidate_id"] == first["candidate_id"]
    assert site["retained"] == second["candidate_id"]
