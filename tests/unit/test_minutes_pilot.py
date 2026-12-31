import json

import httpx
import pytest

from packages.benchmark import minutes_pilot as pilot
from packages.benchmark.minutes_plan import plan, trigger_scores


def test_preview_and_authorization(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot, "credentials", lambda: pytest.fail("credentials must not be read"))
    assert pilot.main([]) == 0
    with pytest.raises(SystemExit):
        pilot.main(["--live", "--out", str(tmp_path / "new")])
    assert pilot.estimate(12, 2048, 256) == pytest.approx(0.073728)
    jobs, keys = pilot.prepare()
    assert len(jobs) == 12 and len(keys) == 6
    for left, right in zip(jobs[::2], jobs[1::2]):
        assert left[0] == right[0] and {left[1], right[1]} == {"A", "B"}
        assert left[2]["messages"][1] == right[2]["messages"][1]
        assert left[2]["messages"][0] != right[2]["messages"][0]
        assert not any(s in str(left[2]) for s in ("expected", "dev01", "review_keys"))


def test_timeout_consumes_attempt_and_resume_only_sends_unseen(tmp_path):
    requests = []

    def handler(req):
        assert str(req.url) == pilot.ENDPOINT
        requests.append(req.content)
        if len(requests) == 11:
            raise httpx.ReadTimeout("hidden context")
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "reasoning_content": "hidden context",
                            "content": json.dumps(
                                {"initial_price": 286400, "agreed_price": None, "status": "initial"}
                            ),
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 20,
                    "completion_tokens": 25,
                },
            },
        )

    out = tmp_path / "trial"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        initial = pilot.evaluate(client, out, source="test", limit=12)
        assert initial["requests_attempted"] == 11
        summary = pilot.evaluate(client, out, source="test", limit=12, resume=True)
        with pytest.raises(ValueError):
            pilot.evaluate(client, out, source="test", limit=12, resume=True)
        with pytest.raises(FileExistsError):
            pilot.evaluate(client, out, source="test", limit=12)
    assert len(set(requests)) == len(requests) == 12
    assert summary["pairs"]["paired"] == 5 and summary["end_to_end"]["paired"] == 6
    assert summary["estimate_cny"] is None
    assert summary["known_estimate_cny"] == pytest.approx(11 * (80 * 2 + 20 * 0.04 + 25 * 8) / 1e6)
    assert "hidden context" not in (out / "results.jsonl").read_text()


def test_plan_and_unknown_loading():
    p = plan()
    assert p["quality_trials"] == 540 and p["trigger_trials_v1"] == 60
    assert p["external_requests"] == 0 and p["harness_cost_cny"] is None
    labels = {"a": True, "b": False, "c": True, "d": False, "e": True}
    result = trigger_scores(labels, {"a": True, "b": True, "c": False, "d": False})
    assert result == {
        "tp": 1,
        "fp": 1,
        "tn": 1,
        "fn": 1,
        "unknown": 1,
        "precision": 0.5,
        "recall": 0.5,
        "f1": 0.5,
    }
    assert trigger_scores(labels, {})["f1"] is None
    with pytest.raises(ValueError):
        trigger_scores(labels, {"a": "false"})
