"""Exercise the pilot request limits without making any network calls."""

import json

import httpx

from phase2.model import (
    MAX_EXTRACTION_OUTPUT_TOKENS,
    MAX_REFLECTION_OUTPUT_TOKENS,
    DeepSeekPilot,
)


def test_response_limits_leave_room_for_rewrites_and_reject_truncation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOPFORGE_GEPA_MODEL_API_KEY", "synthetic-credential")
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "length", "message": {"content": "partial"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 23},
        })

    pilot = DeepSeekPilot(tmp_path / ".env")
    pilot.client.close()
    pilot.client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        messages = [{"role": "user", "content": "Synthetic example"}]
        prediction, counts = pilot.complete("original:holdout", messages, json_mode=True)
        rewrite, _ = pilot.complete("gepa:reflection", messages, json_mode=False)
    finally:
        pilot.close()
    assert prediction == rewrite == ""
    assert counts == {"prompt_tokens": 12, "completion_tokens": 23}
    assert [body["max_tokens"] for body in sent] == [
        MAX_EXTRACTION_OUTPUT_TOKENS, MAX_REFLECTION_OUTPUT_TOKENS,
    ]
    assert all(entry["finish_reason"] == "length" and entry["error"] for entry in pilot.ledger)
