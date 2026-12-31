"""Verify the retrospective comparison without changing optimizer choices."""

import socket

import pytest

from scripts import iteration_benchmarks as study


@pytest.fixture(scope="module")
def data():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", lambda *_: pytest.fail("unexpected network"))
        return study.report()


def test_paper_averages_within_each_table(data):
    gepa = data["published"]["GEPA"]
    assert gepa["GEPA"]["mean"] == 65.22
    assert gepa["MIPROv2"]["gap_to_method_pp"] == 6.55
    skill = data["published"]["SkillOpt"]
    assert skill["no_skill"]["gap_to_method_pp"] == 23.517
    assert skill["human"]["gap_to_method_pp"] == 8.633
    assert skill["GEPA"]["gap_to_method_pp"] == 8.883


def test_gepa_same_inputs_and_repeated_outputs_are_separate(data):
    runs = data["v3"]
    for name in ("airing-double", "rental-double"):
        assert runs[name]["identical_input_pairs_at_steps"] == [1, 2, 3, 4]
        assert len(runs[name]["proposals"]) == 8 and runs[name]["distinct_requests"] == 4
    assert runs["rental-double"]["copies"] == 0
    for business, copies, admitted in [("airing", 9, 3), ("rental", 2, 0)]:
        rows = [r for arm in ("single", "double") for r in runs[business + "-" + arm]["proposals"]]
        assert len(rows) == 12 and sum(r["copy"] for r in rows) == copies
        assert sum(r["copy"] and r["admitted"] for r in rows) == admitted
        assert all(r["admitted"] == (r["dev_net"] > 0) for r in rows)
    assert not any(
        r["admitted"] and not r["copy"]
        for arm in ["airing-single", "airing-double"]
        for r in runs[arm]["proposals"]
    )


def test_diagnostic_is_separate_from_v3(data):
    r = data["v3_refused"]
    assert r["refused"] == {"D": 20, "V": 5, "T": 10}
    assert r["reserved"] == {"D": 10, "V": 0, "T": 9}
    assert list(r["development_seen"].values()) == [10] * 4
    assert {arm: len(keys) for arm, keys in r["development_quota_errors"].items()} == {
        "direct": 7,
        "official": 8,
        "single": 8,
        "double": 8,
    }
    assert r["seed_test_quota_delta"] == {-1: 18}
    q = data["diagnostic_refused_reserved"]
    assert len(q["questions"]) == 7 and len(q["trials"]) == 8
    assert set(q["trials"].values()) == {14} and sum(q["quota_correct"].values()) == 0


def test_quota_check_rejects_inconsistent_reference():
    text = "额度12次，已播9次，冻结4次，已播和冻结重复1次，冻结内本单占1次；"
    study.quota_check(text, {"扣次": 0, "余次": 1})
    with pytest.raises(ValueError, match="quota reference"):
        study.quota_check(text, {"扣次": 0, "余次": 0})
