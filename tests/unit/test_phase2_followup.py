"""Check that the four-arm runner keeps final and regression predictions separate."""

import json
from pathlib import Path

import pytest

from phase2 import pilot
from phase2.model import SMOKE_MARKER


def test_four_arm_followup_has_separate_metrics_and_no_live_calls(tmp_path, monkeypatch):
    pytest.importorskip("gepa")
    zmail_root = Path(__file__).resolve().parents[3] / "z-mail-agent"
    prompt_source = zmail_root / "recruitment/prompts/understanding.md"
    if not prompt_source.is_file():
        pytest.skip("The read-only sibling z-mail-agent checkout is not present")

    monkeypatch.setattr(pilot, "ROOT", tmp_path)
    prior = tmp_path / "previous"
    pilot.run_pilot(zmail_root, prior, seed=0, live=False, manual_prompt=None)
    manifest_path = prior / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Stand in for a completed historical live run. This test is entirely offline.
    manifest["mode"] = "live"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    manual_fixture = tmp_path / "smoke-manual.md"
    manual_fixture.write_text(
        prompt_source.read_text(encoding="utf-8") + f"\n{SMOKE_MARKER}", encoding="utf-8"
    )
    output = tmp_path / "followup"
    result = pilot.run_pilot(
        zmail_root, output, seed=0, live=False, manual_prompt=manual_fixture, previous_run=prior,
    )
    assert result["requests"] == []
    assert result["request_limit"] == 74
    assert set(result["arms"]) == set(pilot.ARM_LABELS)
    for arm, details in result["arms"].items():
        assert details["status"] == "completed"
        assert details["metrics"]["cases"] == 6
        assert details["regression_metrics"]["cases"] == 4
        holdout = (output / f"{arm}-predictions.jsonl").read_text(encoding="utf-8").splitlines()
        regression = (output / f"{arm}-regression-predictions.jsonl").read_text(encoding="utf-8").splitlines()
        holdout_ids = {json.loads(line)["case_id"] for line in holdout}
        regression_ids = {json.loads(line)["case_id"] for line in regression}
        assert regression_ids == set(manifest["dataset"]["case_ids"]["holdout"])
        assert holdout_ids.isdisjoint(regression_ids)
