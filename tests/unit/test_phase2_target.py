"""Checks for Phase 2's read-only extraction and shared scorer."""

import json
from pathlib import Path

import pytest

from phase2.target import MailExtractionTarget, summarize


@pytest.fixture(scope="module")
def target():
    root = Path(__file__).resolve().parents[3] / "z-mail-agent"
    if not root.is_dir():
        pytest.skip("The read-only sibling z-mail-agent checkout is not present")
    return MailExtractionTarget(root)


@pytest.fixture
def case():
    return {
        "case_id": "benchmark-fixture",
        "mail": {
            "source": "synthetic",
            "subject": "Application received",
            "body": "Fictional Corp received your application.",
            "sender_address": "no-reply@example.test",
            "received_at": "2026-01-02T01:30:00+00:00",
            "timezone": "Asia/Shanghai",
        },
        "expected": {
            "category": "application_received",
            "company": "Fictional Corp",
            "meeting_url": None,
            "requires_reply": False,
        },
    }


def test_phase2_target_freezes_time_and_keeps_raw_prediction(target, case):
    def complete(messages):
        assert messages[0]["content"].startswith("A candidate prompt.")
        assert "JSON Schema" in messages[0]["content"]
        assert "CURRENT_TIME: 2026-01-02T09:30:00+08:00" in messages[1]["content"]
        assert target.visible_input(case) == messages[1]["content"]
        assert "no-reply@example.test" not in messages[1]["content"]
        payload = json.dumps({
            "category": "application_received",
            "meeting_url": "https://example.test/invented",
            "requires_reply": True,
            "language": "en",
            "confidence": 1.0,
            "summary": "Application received",
        })
        return payload, {"prompt_tokens": 24, "completion_tokens": 12}

    result = target.evaluate("A candidate prompt.", case, complete)
    assert result["error"] is None
    assert result["raw_prediction"]["meeting_url"] == "https://example.test/invented"
    assert result["prediction"]["meeting_url"] is None
    assert result["prediction"]["company"] == "Fictional Corp"
    assert result["score"] == 1.0
    report = summarize([{**result, "case": case}])
    assert report["unsupported_nonempty_rate"] == 1.0
    assert report["field_micro_f1"] == 1.0
    assert report["input_tokens"] == 24


def test_phase2_invalid_json_counts_as_missing_predictions(target, case):
    result = target.evaluate(target.starting_prompt, case, lambda messages: ("broken JSON", None))
    metrics = summarize([{**result, "case": case}])

    assert result["score"] == 0.0
    assert metrics["failure_count"] == 1
    assert metrics["schema_pass_rate"] == 0.0
    assert metrics["category_macro_f1"] == 0.0
    assert metrics["field_micro_f1"] == 0.0
    assert metrics["missing_labeled_field_count"] == 2
