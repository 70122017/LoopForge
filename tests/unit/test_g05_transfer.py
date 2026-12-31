"""Verify the one-use, precommitted schedule without network access."""

import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import g05_transfer as trial
from packages.benchmark.materials import canonical, digest


def test_independent_new_answers_and_identical_repeats():
    config, cases, jobs = trial.plan()
    assert config["target"]["temperature"] == 0
    assert len(jobs) == 144
    assert len({key for _, _, _, key in jobs}) == 100
    for arm in trial.ARMS:
        records = [(ident, key) for ident, a, _, key in jobs if a == arm]
        assert len(records) == len({i for i, _ in records}) == 36
        assert len({k for i, k in records if cases[i][0] == "D10"}) == 1
    for position in range(4):
        order = [a for i, a, _, _ in jobs[position::4] if cases[i][0] == "D10"]
        assert Counter(order) == dict.fromkeys(trial.ARMS, 3)


@pytest.mark.asyncio
async def test_one_shot_no_labels_correctness_vs_consistency_and_seals(tmp_path):
    config, cases, jobs = trial.plan()
    seen = []
    root = tmp_path / "study"

    def respond(request):
        ident, arm, msg, key = jobs[len(seen)]
        body = json.loads(request.content)
        assert request.url == trial.ENDPOINT and digest(body) == key
        assert body["messages"] == msg and msg[1] == {"role": "user", "content": cases[ident][1]}
        assert "authorization" not in request.headers
        seen.append(key)
        answer = cases[ident][2].copy()
        if arm == "P0" and cases[ident][0] == "D10":
            answer["route"] = "dispatch"
        if (arm, ident) in {("P0", "E01"), ("A2", "C01")}:
            answer["count"] += 1
        return httpx.Response(
            200,
            json={
                "model": trial.TARGET["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": canonical(answer)}}],
                "usage": {"prompt_tokens": 210, "completion_tokens": 10},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(trial.StopSearch):
            await trial.study(http, root, "bad")
        assert not seen and not root.exists()
        out = await trial.study(http, root, digest(config))
        with pytest.raises(FileExistsError):
            await trial.study(http, root, digest(config))
    assert trial.verify(root) == out
    assert len(seen) == 144 and out["usage"]["requests"] == 144
    assert out["arms"]["P0"]["d10_correct"] == 0 and out["arms"]["P0"]["d10_modal_count"] == 12
    assert out["arms"]["P0"]["fresh_correct"] == 23
    assert out["paired_new_only"]["A2_vs_P0"] == {"fixed": ["E01"], "regressed": ["C01"]}
    raw = root / "answers.jsonl"
    raw.write_text(raw.read_text().replace('"arm":"P0"', '"arm":"C1"', 1))
    with pytest.raises(trial.StopSearch):
        trial.verify(root)


@pytest.mark.asyncio
async def test_incomplete_series_stops_without_retry_or_score(tmp_path):
    root = tmp_path / "study"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(500))
    ) as http:
        with pytest.raises(trial.StopSearch):
            await trial.study(http, root, digest(trial.plan()[0]))
    assert len(list(root.glob("attempt-*.json"))) == 1
    assert not (root / "summary.json").exists()
