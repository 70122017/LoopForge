"""One paired experiment. Never call providers from these checks."""

import asyncio
from copy import deepcopy

import httpx
import pytest

from packages.benchmark import failure_study, sar_study
from packages.benchmark import rewrite_review as review
from packages.benchmark import rewrite_study as study
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import digest

PLAN = "29f43de08f11971ab7c4cd384138208b081222f9bc780de19028b453a618cc98"


def test_fixed_comparison():
    p = study.protocol()
    assert digest(p) == PLAN
    assert p["skill_aware"] and not p["failure_only"] and not p["slow"]
    assert p["max_requests"] == 2344 and p["max_micro"] == 15000000
    for n, t in p["tasks"].items():
        previous = failure_study.protocol()["tasks"][n]
        assert sar_study.training_task(t) == sar_study.training_task(previous)
        assert t["audit"]["families"] == {"train": 6, "validation": 4, "locked_test": 10}
        assert {r["question"] for k, r in t["cases"].items() if k.startswith("T")}.isdisjoint(
            r["question"] for r in previous["cases"].values()
        )


def test_current_plan_does_not_infer_locks_from_skill():
    current = study.protocol(native=True)
    assert current["experiment"] == "rewrite-04"
    assert all(task["protected"] == [] for task in current["tasks"].values())
    assert study.protocol_for(current) == current
    previous = study.protocol(native=True, archived_native=True)
    assert previous["experiment"] == "rewrite-03"
    assert all(
        task["protected"] == [task["seed"].splitlines()[-1]] for task in previous["tasks"].values()
    )
    assert study.protocol_for(previous) == previous


def test_scoped_plan_and_followup():
    scoped = study.protocol(scoped=True)
    assert scoped.pop("experiment") == "rewrite-02"
    assert scoped.pop("appendix_protocol") == "scoped_sar_v2"
    assert digest(scoped) == PLAN
    a, b, c = {"D01": ["a", "b", "c"]}, {"D01": ["c"]}, {"D01": ["a"]}
    assert review.followup([a, b])["repairs_with_followup"] == []
    assert review.followup([a, b, c]) == {
        "repairs_with_followup": ["D01/a", "D01/b"],
        "relapsed": ["D01/a"],
        "relapsed_still_wrong": ["D01/a"],
        "repeated_still_wrong": [],
    }


@pytest.mark.parametrize("options", [{}, {"scoped": True}, {"native": True}])
def test_freeze_replay_and_audit(tmp_path, monkeypatch, options):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("unexpected provider")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    send = study.Trial.simulate

    def simulate(self, request, idx):
        if self.frozen:
            assert (tmp_path / "freeze.json").is_file()
            assert all(
                (tmp_path / n / a / "search.json").is_file()
                for n in ["print", "course"]
                for a in study.ARMS
            )
        else:
            assert all(not k.startswith("T") for k in self.p["cases"])
        return send(self, request, idx)

    monkeypatch.setattr(study.Trial, "simulate", simulate)
    asyncio.run(study.conduct(tmp_path, study.protocol(**options), "offline", "mock"))
    record = review.collect(tmp_path)
    report = review.audit(record)
    for g in report["businesses"].values():
        assert g["screen"]["open_test"] and g["acceptance"]["paired"]
        assert g["development"]["rewrite"]["rewrite_usage"]["calls"] == 6
        assert not g["development"]["patch"]["rewrite_usage"]
        assert g["acceptance"]["acceptance"]["requests"] == 40 * len(set(g["versions"].values()))
    asyncio.run(review.replay(record))
    pair = record["results"]["print"]
    runs = deepcopy(pair["search"])
    runs["rewrite"]["trace"]["training_complete"] = False
    assert not study.freeze(record["plan"]["tasks"]["print"], runs)["screen"]["open_test"]
    pair["test"]["receipts"][0]["request_sha256"] = "modified"
    with pytest.raises(StopSearch):
        review.audit(record)


def test_real_training_receipts_are_sealed_and_reproducible():
    import gzip
    import json

    record = json.loads(gzip.decompress((study.EVIDENCE / "receipts.json.gz").read_bytes()))
    report = review.audit(record)
    assert digest(report) == digest(study.load(study.EVIDENCE / "summary.json"))
    assert report["total"]["requests"] == 1391
    assert report["total"]["retries"] == 3
    assert report["total"]["micro"] == 4932082
    for name, group in report["businesses"].items():
        assert not group["screen"]["open_test"]
        assert "acceptance" not in group
        assert len(record["plan"]["tasks"][name]["cases"]) == 40
        assert not record["results"][name]["test"]["receipts"]
    course = report["businesses"]["course"]["development"]["rewrite"]
    assert course["development_accepted"] == [14, 13, 19, 22]
    assert course["steps"][-1]["official_action"] is None
    printing = report["businesses"]["print"]["development"]
    assert printing["patch"]["steps"][-1]["official_action"] == "reject"
    assert printing["patch"]["steps"][-1]["decision"] == "unsafe_edit"
    assert printing["rewrite"]["steps"][2]["decision"] == "skip_no_rewrite"
    assert printing["rewrite"]["development_accepted"] == [5, 10, 15, 16]


def test_post_fix_frozen_paths_and_protection_causes():
    """Examine historical responses in memory only. Never submit edited probes."""
    import gzip
    import json

    from packages.optimizers import skillopt_appendix as sar
    from packages.optimizers import skillopt_review as review_checks

    path = study.EVIDENCE.with_name("rewrite-02")
    record = json.loads(gzip.decompress((path / "receipts.json.gz").read_bytes()))
    assert digest(review.audit(record)) == digest(study.load(path / "summary.json"))
    for name, group in record["results"].items():
        assert not group["frozen"]["screen"]["open_test"]
        assert not group["test"]["receipts"]
        assert all(i.startswith(("D", "V")) for i in record["plan"]["tasks"][name]["cases"])
        assert all(
            not r.get("case", "") or r["case"].startswith(("D", "V"))
            for run in group["search"].values()
            for r in run["receipts"]
        )

    run = record["results"]["course"]["search"]["patch"]
    step = run["trace"]["attempts"][-1]
    assert step["round"] == 5 and step["upstream_action"] == "reject"
    assert step["decision"] == "insufficient_gain" and run["retained"] == 3
    assert step["interruption"]["stage"] == "appendix_flush"
    task = record["plan"]["tasks"]["course"]
    notes = step["appendix_checks"][-1]["added"]
    assert len(notes) == 6
    for note in notes:
        if "写入正文" in note:
            assert note in run["receipts"][327]["content"]
            with pytest.raises(sar.UnsafeEdit):
                sar.check_note(note, task["seed"], task["protected"])
            note = note.replace("写入正文", "放进正文")
        sar.check_note(note, task["seed"], task["protected"])
    assert sum("写入正文" in note for note in notes) == 1

    run = record["results"]["print"]["search"]["rewrite"]
    step = run["trace"]["attempts"][-1]
    assert step["round"] == 2 and step["interruption"]["official_action"] is None
    assert step["interruption"]["stage"] == "rewrite_result" and run["retained"] == 1
    task = record["plan"]["tasks"]["print"]
    text = json.loads(run["receipts"][119]["content"])["new_skill"]
    body = sar.regions(text).body
    assert body.count("末两项是布尔值。") == 1
    with pytest.raises(sar.UnsafeEdit):
        review_checks.check_protected(task["seed"], body, task["protected"])
    review_checks.check_protected(
        task["seed"], body.replace("末两项是布尔值。", "末两项为布尔值。"), task["protected"]
    )
