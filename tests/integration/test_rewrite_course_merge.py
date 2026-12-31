"""Request-level checks on the course Rewrite-04 relapse."""

import asyncio
import socket

import pytest

from packages.benchmark import rewrite_course_merge as audit
from packages.benchmark.materials import load


@pytest.fixture(scope="module")
def report():
    pytest.importorskip("skillopt")

    def block(*args, **kwargs):
        raise AssertionError("unexpected network access")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(socket.socket, "connect", block)
        result = asyncio.run(audit.diagnose())
    assert result == load(audit.REPORT)
    assert result["offline_replayed"] == 366
    return result


def test_disjoint_evidence(report):
    c = report["contrast"]
    assert set(c) == {"D03", "D17", "D19", "D21", "D22", "D24"}
    assert {k: v["receipt"] for k, v in c.items() if v["ordinary"]} == {"D17": 320, "D24": 319}
    for item in c.values():
        assert item["expected"] == (item["receipt"] == 318) == (item["ordinary"] == 0)
        assert item["working"] is False and item["candidate"] is True
    assert [report[k] for k in ("working_correct", "candidate_correct")] == [20, 22]
    assert report["step5_summary_in_failure_input"]


def test_proposal_precedes_merge(report):
    groups = report["reflection"]
    assert [v["proposals"] for v in groups.values()] == [2, 4, 4, 0]
    assert "视为实际占用保留席" in groups["318"]["items"][0]["instruction"]
    assert "不等同于保留席资格或普通录取占席" in groups["320"]["items"][0]["instruction"]
    assert "不等同于保留席资格或普通录取占席" in report["success_merge"]["instruction"]
    picked = report["final_merge"][-1]
    assert picked["source_type"] == "success" and picked["support_count"] == 16
    assert "保留席资格者录取占席即构成实际占用" in picked["instruction"]
    assert all(not x["questions"] for x in report["calls"] if x["receipt"] >= 322)


def test_warning_did_not_reach_ranking(report):
    assert "冲突风险" in report["risk"] and not report["risk_forwarded"]
    assert report["budget"] == 3 and report["choice"] == [4, 3, 2]
    assert [x["receipt"] for x in report["calls"] if x["has_history"]] == [
        318,
        319,
        320,
        321,
        324,
        326,
    ]
    assert any("录取占席即实际占用" in line for line in report["written"])


def test_existing_basis_is_local_to_each_failure_batch(report):
    old, new = report["isolated_feedback_preview"]
    assert all(
        x["matched_original_trajectories"] and x["offline_only_no_new_response"] for x in (old, new)
    )
    assert "普通余席=4−3=1" in old["example_reasons"]["D24"]
    assert "实际占用保留席=否" in old["example_reasons"]["D17"]
    assert set(new["example_reasons"]) == {"D03", "D19", "D21", "D22"}
    assert all("实际占用保留席=是" in text for text in new["example_reasons"].values())
