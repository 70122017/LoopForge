"""Public, already scored answers and adversarial reference shapes. No model calls."""

import csv
from pathlib import Path

from packages.evaluation.business_risk import Risk, paired_risk
from packages.evaluation.comparison import TrialKey
from packages.evaluation.iteration_grading import load_grader, observation
from packages.evaluation.skill_bundle import encode

GRADER = load_grader({"kind": "strict_json"})
ARCHIVE = (
    Path(__file__).resolve().parents[2] / "docs/checkpoints/2026-12-28/gepa-skill-v3-01/paired.tsv"
)


def pair(expected, old, new, index=1):
    before, after = (
        observation(
            TrialKey("demo", "locked_test", str(index), 1, version),
            "replay",
            GRADER,
            answer,
            expected,
        )
        for answer, version in [(old, "orig"), (new, "winner")]
    )
    protected = GRADER.passed_checks(old, expected) - GRADER.passed_checks(new, expected)
    return expected, old, new, before, after, protected


def test_reference_receipts():
    with ARCHIVE.open(encoding="utf-8-sig") as src:
        records = list(csv.DictReader(src, delimiter="\t"))
    config = {
        "critical_fields": ["处理"],
        "risk_rules": [{"field": "发运", "kind": "high", "priority": "critical", "name": "超发"}],
    }
    result = paired_risk(
        config,
        (
            pair(row["参考答案"], row["原稿回答"], row["SkillOpt回答"], index)
            for index, row in enumerate(records, 1)
        ),
    )
    pairs = result["pairs"]
    assert (len(pairs), sum(p["before"] for p in pairs), sum(p["after"] for p in pairs)) == (
        128,
        34,
        37,
    )
    assert (result["fixed"], result["harmed"]) == (6, 3)
    assert sum(bool(p["protected"]) and not p["before"] and not p["after"] for p in pairs) == 15
    assert result["risks"][0]["applicable"] == 64
    idx = next(
        i
        for i, x in enumerate(records)
        if (x["业务"], x["题号"], x["遍次"]) == ("rental", "T07", "1")
    )
    sample = pairs[idx]
    assert not sample["before"] and not sample["after"]
    assert sample["critical"] == ["处理"]
    assert sample["hits"][0]["before"] and sample["hits"][0]["after"]
    assert "题面" not in encode(result) and records[idx]["题面"] not in encode(result)


def test_direction_requires_numeric_reference_and_paired_answers():
    cfg = {
        "critical_fields": [],
        "risk_rules": [{"field": "fee", "kind": "high", "name": "fee-high", "priority": "watch"}],
    }
    expected = '{"fee":"n/a"}'
    result = paired_risk(cfg, [pair(expected, expected, expected)])
    assert result["risks"][0]["unmeasured"] == 1
    assert result["critical_losses"] is None
    assert paired_risk(cfg, [pair(expected, expected, None)]) == {"status": "unmeasured"}
    assert paired_risk(cfg, []) == {"status": "unmeasured"}


def test_condition_uses_typed_reference_not_number_rendering():
    rule = Risk(
        name="换算", kind="low", priority="watch", field="fee", where="factor", equals="0.00001"
    )
    assert rule.applies({"fee": 1, "factor": 1e-5})
    assert not rule.applies({"fee": 1, "factor": "0.00001"})
    assert not rule.applies({"fee": 1, "factor": True})
