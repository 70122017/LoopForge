"""Read only archived receipts. No calls to a model or a website."""

import csv
import json

import pytest

from packages.benchmark.skillopt_retrospective import OUT, audit, compare, path_record, rescore


@pytest.fixture(scope="module")
def review():
    return audit()


def test_correctness_gain_does_not_mask_loss_inside_a_wrong_answer():
    before = {"a": (False, {"/fee"}), "b": (False, {"/fee"})}
    after = {"a": (True, {"/fee", "/type"}), "b": (False, {"/type"})}
    assert compare(before, after) == {"net": 1, "fixed": 1, "hurt": 0, "lost": 1, "clean": False}
    with pytest.raises(ValueError, match="not paired"):
        compare(before, {"a": after["a"]})


def test_archive_totals_and_output(review):
    rows, summary = review
    assert summary == json.loads((OUT / "summary.json").read_text())
    with (OUT / "paths.tsv").open(encoding="utf-8-sig") as f:
        actual = list(csv.DictReader(f, delimiter="\t"))
    assert [{k: v for k, v in r.items() if v} for r in actual] == [
        {k: str(v) for k, v in r.items() if str(v)} for r in rows
    ]
    assert summary["test_answers_total"] == 4908
    counts = summary["all"]
    assert counts["validation_answers"] == 7156
    assert counts["status"] == {"incomplete": 22, "not_tested": 8, "no_selection": 4, "paired": 55}
    assert counts["v_final"]["clean"] == 27
    assert counts["clean_validation_failed_on_test"] == 23
    assert counts["final"]["clean"] == 4
    assert {r["task"] for r in rows if r.get("final_clean")} == {"course"}
    assert all("final" not in r for r in rows if r["status"] != "paired")


def test_second_round_requires_matching_text_and_prior_selection(review):
    rows, s = review
    data = {(r["study"], r["task"], r["arm"]): r for r in rows}
    assert "after2_net" not in data["basis-01", "course", "basis"]
    plain = data["basis-01", "course", "plain"]
    assert (plain["r2_source"], plain["after2_net"]) == ("plain-first", 8)
    explicit = data["appendix-skill-01", "rental", "on"]
    assert (explicit["r2_explicit"], explicit["after2_net"], explicit["after2_lost"]) == (
        True,
        4,
        4,
    )
    late = data["paired-skill-01", "airing", "C"]
    assert not late["r2_has_selection"] and late["after2_net"] == 1
    assert s["all"]["after2"]["n"] == 14
    assert s["all"]["r2_first_later"] == 2
    assert s["all"]["r2_unmeasured"] == 19
    assert s["all"]["r2_still_same"] == 20


def test_bad_evidence_rejected():
    run = {
        "trace": {"attempts": [{"decision": "rejected", "round": 1, "parent_candidate_id": 999}]}
    }
    with pytest.raises(ValueError, match="parent mismatch"):
        path_record("", "", "", "", run, {}, {}, {})
    with pytest.raises(ValueError, match="scores without receipts"):
        rescore({}, {"receipts": [], "rows": {"x": 1}}, {})
