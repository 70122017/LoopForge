"""Receipt checks only. No live inference."""

import asyncio

import httpx
import pytest

from packages.benchmark import sar_diagnosis as review
from packages.benchmark.materials import load
from packages.optimizers.skillopt_review import UnsafeEdit, check_protected, contract_change


def test_offline_replay_and_proposal_chain(monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    report = asyncio.run(review.diagnose())
    assert report == load(review.REPORT)
    assert sum(x["receipts"] for x in report.values()) == 1194
    sixth = report["course-sar"]["steps"][5]
    assert sixth["unscored_probe"]["applied"] == 3
    assert not sixth["unscored_probe"]["scored"]
    assert sixth["edits"]["ranked_indices"] == [3, 4]
    assert sixth["edits"]["analysts"][0]["exact_pool_matches"] == [[0], [1], [2]]
    assert all(len(s["review_errors"]) == 4 for s in report["course-sar"]["steps"])
    assert report["print-ordinary"]["steps"][0]["guard_probes"] == {
        "as_proposed": "inline_checklist",
        "separate_line": "allowed",
        "punctuation": "formatting_only",
        "renamed_key": "contract_text_changed",
        "type_change": "contract_text_changed",
        "permission": "protected_fragment_changed",
    }
    assert any(
        a.get("response_issue", {}).get("code") == "invalid_json"
        for a in report["print-sar"]["steps"][1]["edits"]["analysts"]
    )


def test_repaired_fields_and_relapses():
    states = [{"D01": ["a", "b"]}, {"D01": ["b"]}, {"D01": ["a"]}, {"D01": []}]
    assert review.error_history(states) == {
        "repeated": ["D01/b"],
        "resolved": ["D01/b"],
        "repaired": ["D01/a", "D01/b"],
        "relapsed": ["D01/a"],
    }


def test_permission_diagnostic_cannot_authorize_edit():
    old, new = "工具权限：禁止调用", "工具权限：允许调用"
    assert contract_change(old, new, []) == "permission_declaration_changed"
    with pytest.raises(UnsafeEdit):
        check_protected(old, new, [])


def test_official_failure_only_archived_fork(monkeypatch):
    pytest.importorskip("skillopt")
    from packages.benchmark import sar_failure_only

    async def forbid(*args, **kwargs):
        raise AssertionError("network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    result = asyncio.run(sar_failure_only.verify())
    assert result == load(sar_failure_only.REPORT)
    assert sum(len(v["matched_receipts"]) for v in result.values()) == 172
    assert sum(len(v["skipped_success_analysts"]) for v in result.values()) == 6
    assert sum(len(v["failed_analysts"]) for v in result.values()) == 9
    assert all(v["first_new_request"]["stage"] == "lr_autonomous" for v in result.values())


@pytest.mark.parametrize("arm", ["ordinary", "sar"])
def test_six_native_steps_with_failure_only(tmp_path, arm, monkeypatch):
    pytest.importorskip("skillopt")
    from packages.benchmark import sar_study

    async def forbid(*args, **kwargs):
        raise AssertionError("network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    task = sar_study.training_task(sar_study.protocol()["tasks"]["course"])
    meter = sar_study.Trial(tmp_path / arm, task, arm, "mock", asyncio.Semaphore(1))
    run = asyncio.run(
        sar_study.site.train(meter, "offline", single_epoch_sar=arm == "sar", failure_only=True)
    )
    trace = run["trace"]
    assert len(trace["attempts"]) == 6
    assert trace["failure_only"] and trace["edit_guidance"] == "explicit_only"
    assert all(
        c["source"] == "failure"
        for step in trace["attempts"]
        for c in step["calls"]
        if c["stage"] == "analyst"
    )
    assert all(
        not row.get("case", "").startswith("T")
        for row in run["receipts"]
        if row["role"] == "target"
    )
    assert trace["proposal_summary"]["accepted"] == 2
    assert trace["upstream"]["accepted"] == 2
