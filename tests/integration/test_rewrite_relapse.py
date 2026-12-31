"""Check real archived development outcomes without contacting a model."""

import asyncio
import socket

import pytest

from packages.benchmark import rewrite_relapse as audit
from packages.benchmark.materials import load


@pytest.fixture(scope="module")
def report():
    pytest.importorskip("skillopt")

    def deny(*args, **kwargs):
        raise AssertionError("offline only")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(socket.socket, "connect", deny)
        data = asyncio.run(audit.diagnose())
    assert data == load(audit.REPORT)
    return data


def test_observable_repairs_and_later_selections(report):
    for name, expected in (("course", (74, 10, 12, 4, 8)), ("print", (93, 6, 6, 3, 5))):
        counts = report["rewrite_totals"][name]
        assert (
            tuple(
                counts[k]
                for k in ("observable", "relapsed", "events", "relapse_steps", "follow_steps")
            )
            == expected
        )
    assert report["paths"]["2p"]["summary"]["observable"] == 0
    for path in report["paths"].values():
        exposed = set(path["repair_with_followup"])
        assert {e["key"] for e in path["events"]} <= exposed
        for e in path["events"]:
            field = e["key"].split("/")[1]
            assert e["candidate"]["value"][field] != e["expected"]
            assert (e["working"]["value"][field] != e["expected"]) == e["working_already_wrong"]
            assert e["isolated_field_explanation"].startswith("判分依据：")


def test_old_control_reaches_failure_even_when_success(report):
    rows = report["paths"]["1p"]["events"]
    (d22,) = [r for r in rows if r["key"] == "D22/复核"]
    assert d22["analyst"] == 116 and d22["visible_to_failure"] == [114, 115]
    assert d22["same_case_reason"] is None
    assert "多印=1" in d22["isolated_field_explanation"]
    assert not rows[-1]["visible_to_failure"]
    assert all(not e["visible_to_failure"] for e in report["paths"]["4c"]["events"])


def test_separate_merge_conflicts_and_document_execution(report):
    steps = {
        k + str(s["step"]): s["review"]
        for k, p in report["paths"].items()
        for s in p["history"]
        if "review" in s
    }
    assert {k for k, v in steps.items() if v["merge_review"] == "mixed"} == {"1c2", "4c6"}
    assert "does not change seat counting" in steps["1c2"]["proposals"][-1]["instructions"]["1"]
    assert "保留席资格者录取占席即" in steps["4c6"]["proposals"][-1]["instructions"]["4"]
    assert not steps["1p6"]["relevant_selected"]
    assert steps["4p2"]["merge_review"] == "rule_present"
    assert not any(
        e["working_already_wrong"]
        for k, p in report["paths"].items()
        if k[0].isdigit()
        for e in p["events"]
    )


def test_repeated_errors_and_recovery(report):
    d17 = [e for e in report["paths"]["4c"]["events"] if e["key"] == "D17/复核"]
    assert [(x["step"], x["first_recovery"]) for x in d17] == [(3, 5), (6, None)]
    assert all(e["still_wrong"] for e in d17)
    assert all(not e["still_wrong"] for e in report["paths"]["4p"]["events"])


def test_patch_observations_are_separate(report):
    paths = report["paths"]
    assert [paths[k]["summary"]["relapsed"] for k in ("plainc", "basisc", "plainp", "basisp")] == [
        0,
        2,
        0,
        5,
    ]
    assert sum(paths[k]["summary"]["working_wrong"] for k in ("basisc", "basisp")) == 4
    assert sum(p["summary"]["requests"] for p in paths.values()) == 4579
