"""A warning on a tested sample is different from a regression outside it."""

import pytest

from packages.benchmark.skillopt_refund import StopSearch
from packages.benchmark.skillopt_v3_review import history_step


def test_coverage_and_previous_repairs():
    entry = {"earlier_development": {"lost_checks": [["D1", "$"], ["D1", "/a"]]}}
    step = {
        "round": 3,
        "decision": "insufficient_gain",
        "verification": {
            "history_sample": {"D1": "repaired"},
            "trials": [entry],
            "pool_evidence": [entry, {"earlier_development": {"lost_checks": []}}],
        },
        "ranking": {"selected_indices": [1]},
        "cross_batch": {
            "case_ids": [1, 2, 3],
            "previous_repairs": [[1, "$"], [2, "/a"], [3, "$"]],
            "working_repairs_missing": [[3, "$"]],
            "vs_working": {
                "regressed": [1, 2],
                "remaining": [1, 2, 3],
                "fixed": [],
                "lost_checks": [
                    {"case_id": 1, "fields": ["$", "/a", "#keys"]},
                    {"case_id": 2, "fields": ["/a"]},
                ],
            },
        },
    }
    result = history_step(step)
    assert result["父稿历史正确题"] == 2
    for unit in ("整题", "字段"):
        assert result[unit + "历史损失"] == 2
        assert result[unit + "损失在抽样内"] == 1
        assert result[unit + "损失曾在原始试稿出现"] == 1
        assert result[unit + "损失曾在选中试稿出现"] == 0
        assert result[unit + "此前修复且父稿正确"] == 1
        assert result[unit + "其中本轮又丢失"] == 1
    step["verification"]["history_sample"] = {}
    with pytest.raises(StopSearch, match="unsampled warning"):
        history_step(step)
