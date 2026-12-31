"""No paid provider, grade changes, holdout replay, or changes to official selection."""

import asyncio

import httpx
import pytest

from packages.benchmark import minibatch_appendix as audit
from packages.benchmark.materials import load

pytest.importorskip("skillopt")


@pytest.fixture(scope="module")
def report():
    def deny(*args, **kwargs):
        raise AssertionError("unexpected outbound HTTP")

    with pytest.MonkeyPatch.context() as block:
        block.setattr(httpx.HTTPTransport, "handle_request", deny)
        block.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
        result = asyncio.run(audit.diagnose())
    assert result == load(audit.REPORT)
    return result


def test_working_vs_retained(report):
    small, large = (report["history"][arm] for arm in ("m8", "m24"))
    assert [s["notes_after"] for s in small] == [3, 10, 19, 26, 34, 36]
    assert [s["notes_in_best"] for s in small] == [0] * 6
    assert [s["notes_after"] for s in large] == [2, 5, 6, 8, 8, 12]
    assert [s["notes_in_best"] for s in large] == [0, 0, 5, 5, 5, 5]
    assert [s["step"] for s in large if s["cached"]] == [6]
    bad = report["isolated"]["target"]
    correction = report["isolated"]["counter_note"]
    assert large[0]["origins"][0]["receipt"] == 42
    assert large[0]["origins"][0]["source"] == "success"
    assert bad in large[0]["added"] and correction in large[1]["added"]
    assert large[1]["action"] == "reject" and large[1]["origins"][0]["receipt"] == 110
    assert large[2]["action"] == "accept_new_best"
    assert [len(x["skipped"]) for x in large] == [0, 1, 1, 1, 1, 2]
    for event in large[1:]:
        assert any(x["target"] == "- " + bad and x["op"] == "replace" for x in event["skipped"])
    assert report["isolated"]["direct_patch"] == dict.fromkeys(
        ("replace", "insert_after", "delete"), "skipped_protected_region"
    )


def test_first_changed_request_and_notes_only_trigger(report):
    start = report["first_consolidation"]
    assert start["m24"] == {
        "0": None,
        "1": 1,
        "2": 2,
        "3": 2,
        "4": 2,
        "5": 3,
        "8": 6,
        "12": None,
        "36": None,
    }
    assert start["m8"]["2"] == 1
    assert start["m8"]["3"] == start["m8"]["4"] == 2
    c = report["isolated"]["compression"]
    assert all(
        c[k]["calls"] == 0 for k in ("equal_threshold", "disabled", "no_incoming", "one_left")
    )
    assert c["duplicate_only"]["calls"] == 1


def test_helper_and_trainer_enforce_different_length_rules(report):
    trial = report["isolated"]
    bad, correction = trial["target"], trial["counter_note"]
    cases = trial["compression"]
    orig = cases["disabled"]["written"]
    for label in ["same_length_correction", "empty", "longer", "exception", "invalid"]:
        assert cases[label]["calls"] == 1 and not cases[label]["adopted"]
        assert cases[label]["written"] == orig
    equal = cases["same_length_correction"]
    assert bad not in equal["helper"] and len(set(equal["helper"])) == len(orig)
    assert cases["drop_wrong"]["written"] == orig[1:]
    assert cases["drop_correction"]["written"] == orig[:-1]
    assert correction not in cases["drop_correction"]["written"]
    assert bad in cases["drop_correction"]["written"]
    assert bad in cases["reintroduced"]["written"]


def test_full_trainer_does_not_retroactively_promote_compaction(report):
    runs = report["synthetic"]
    for mode in ("reject", "promote"):
        flow = runs[mode]
        assert flow["candidate_notes"] == [["obsolete"], ["revised"]]
        assert flow["after_flush"] == [["revised"], ["revised"]]
        assert len(flow["compactor_requests"]) == 1
        assert "fixture" not in flow["compactor_requests"][0]
    assert runs["reject"]["winning_notes"] == ["obsolete"]
    assert runs["promote"]["winning_notes"] == ["revised"]


def test_rewrite_can_edit_remove_clear_and_receive_old_notes_again(report):
    runs = report["synthetic"]
    assert runs["revise"]["winning_notes"] == ["revised", "other"]
    assert runs["remove"]["winning_notes"] == ["other"]
    assert not runs["clear"]["winning_block"] and not runs["clear"]["winning_notes"]
    assert runs["readd"]["winning_notes"] == ["revised", "other"]
    assert runs["readd"]["after_flush"] == [["revised", "other", "obsolete"]]
