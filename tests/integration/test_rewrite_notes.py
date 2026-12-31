"""Pin distinctions between suggestions, accepted versions and later working copies."""

import socket

import pytest

from packages.benchmark import rewrite_notes as audit


@pytest.fixture(scope="module")
def report():
    pytest.importorskip("skillopt")

    def block(*args, **kwargs):
        raise AssertionError("offline review attempted network access")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(socket.socket, "connect", block)
        result = audit.audit()
    assert result == audit.load(audit.REPORT)
    return result


def test_scope_and_dispositions(report):
    runs = report["runs"]
    assert len(runs) == 8 and sum(len(p["steps"]) for p in runs.values()) == 43
    assert all(len(p["development_reference"]) == 24 for p in runs.values())
    counts = report["counts"]
    assert (counts["with_old_notes"], counts["with_flagged_old_notes"]) == (32, 13)
    assert (
        counts["supported_seen"],
        counts["supported_verbatim"],
        counts["supported_paraphrase"],
    ) == (31, 24, 7)
    assert (counts["conflict_seen"], counts["conflict_verbatim"]) == (10, 9)
    for k in ("3p", "3c"):
        blocked = runs[k]["steps"][-1]
        assert blocked["block_absent"] and blocked["official"] is None
        assert blocked["candidate_development"] is None and blocked["after_flush"] is None


def test_same_step_reintroduced_conflict_but_not_wrong_answers(report):
    r = report["runs"]["2c"]
    steps = r["steps"]
    s = steps[1]
    assert s["rewrite_receipt"] == 124 and s["retained"] == s["candidate"]
    assert 2 in s["removed"] and 8 in s["candidate"] and 12 not in s["candidate"]
    assert 12 in s["after_flush"] == steps[2]["working"]
    assert any(
        x["receipt"] == 118 and x["side"] == "success" and r["notes"][11]["text"] in x["notes"]
        for x in s["reflections"]
    )
    fields = {"D07/通知", "D08/通知", "D11/通知"}
    assert fields <= set(s["development"]["wrong"])
    assert all(
        not fields.intersection(row["wrong"])
        for step in steps[1:]
        for row in (step["candidate_development"], step["development"])
        if row != s["development"]
    )
    assert all(step["retained_id"] == 2 and 12 not in step["retained"] for step in steps[1:])


def test_rejected_corrections_never_entered_lineage(report):
    steps = report["runs"]["2c"]["steps"]
    for n in (3, 5, 6):
        s = steps[n - 1]
        assert s["official"] == "reject" and {9, 12} <= set(s["removed"])
        assert {9, 12} <= set(s["after_flush"])
        assert 9 in s["retained"] and s["retained_id"] == 2
        assert set(s["candidate_development"]["wrong"]) & {
            f"D{i}/复核" for i in (12, 17, 19, 22, 24)
        } == {"D17/复核", "D24/复核"}
    assert steps[3]["cache"] and steps[3]["development"] == steps[2]["development"]


def test_accepted_answer_relapse_and_new_explicit_error(report):
    r = report["runs"]["4c"]
    accepted = [s for s in r["steps"] if s["official"] == "accept_new_best"]
    assert [s["step"] for s in accepted] == [1, 2, 3, 5, 6]
    for case in ("D17", "D24"):
        assert r["development_reference"][case]["复核"] is False
        assert [case + "/复核" in s["candidate_development"]["wrong"] for s in accepted] == [
            True,
            False,
            True,
            False,
            True,
        ]
    last = accepted[-1]
    assert len(last["meaning_retained"]) == 7
    assert 17 in last["retained"] and 17 not in last["working"]
    assert "保留席资格者录取占席即" in last["selected"][0]["instruction"]


def test_print_kept_both_useful_and_wrong_notes(report):
    p = report["runs"]["1p"]
    last = p["steps"][-1]
    assert last["working"] == last["candidate"] == last["retained"]
    assert len(last["retained"]) == 22
    assert p["notes"][1]["review"] == "supported"
    assert p["notes"][5]["counterexample"] == "D13"
    assert set(last["candidate_development"]["wrong"]) >= {"D13/复核", "D14/复核", "D22/复核"}
