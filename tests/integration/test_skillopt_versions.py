"""Offline checks of staged SkillOpt comparisons and receipt isolation."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import pytest

from packages.benchmark import skillopt_versions as suite
from packages.benchmark.skillopt_refund import StopSearch
from packages.benchmark.skillopt_version_review import check_run, offline
from packages.optimizers import OptimizerPlan
from packages.optimizers.skillopt_measurements import history_sample


def test_opt_in_and_single_factor():
    original = OptimizerPlan(engine="skillopt")
    assert original.repeat_mode == "off" and not original.history_probes
    with pytest.raises(ValueError, match="逐建议"):
        OptimizerPlan(engine="skillopt", repeat_mode="feedback")
    with pytest.raises(ValueError, match="动态开发"):
        OptimizerPlan(engine="skillopt", verify_suggestions=True, history_probes=True)
    for stage, key in [("v1", "update_mode"), ("v2", "repeat_mode"), ("v3", "history")]:
        spec = suite.Comparison(stage)
        a, b = map(spec.options, spec.VERSIONS)
        assert {k for k in a if a[k] != b[k]} == {key}
        assert a["gate_appendix"] and b["gate_appendix"]


def test_history_quotas_and_exclusions():
    ids = list(range(16))
    schedule = SimpleNamespace(
        previous=[SimpleNamespace(id=i) for i in ids],
        repairs={(i, "/a") for i in range(9)},
        relapsed={(i, "/a") for i in range(3)},
        positions={i: i for i in ids},
        retained=None,
        failed_retained=set(range(11, 16)),
    )
    data = SimpleNamespace(values=dict.fromkeys(ids, True))
    draw = history_sample(schedule, data, data, 2)
    assert draw == history_sample(schedule, data, data, 2)
    assert len(dict(draw)) == 8
    assert Counter(dict(draw).values()) == Counter(repaired=4, recurred=2, stable=2)
    assert all(k < 11 for k, _ in draw)
    assert all((k < 3) == (kind == "recurred") for k, kind in draw)


@pytest.mark.parametrize("task", ["rental", "airing"])
def test_no_holdout_reuse(task):
    pytest.importorskip("skillopt")
    seen = set()
    for variant in range(4):
        cases = suite.joint.task(task, variant=variant)["cases"]
        common = {k: c for k, c in cases.items() if not k.startswith("T")}
        if variant == 0:
            base = common
        assert common == base and len(base) == 76
        facts = {
            tuple(sorted(suite.joint.prior.numbers(c["question"])))
            for k, c in cases.items()
            if k.startswith("T")
        }
        assert len(facts) == 32 and not seen & facts
        seen.update(facts)


@pytest.mark.skipif(
    not (suite.joint.runtime.ARCHIVE.is_file() and offline.INSPECT.is_file()),
    reason="requires pinned SkillOpt and Inspect AI",
)
def test_v3_replay_and_tamper_detection(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    root = tmp_path / "sim"
    exp = suite.Comparison("v3", suite.PATCH)
    report = asyncio.run(suite.self_check(root, exp.stage, exp.editor))
    scores = report["measurements"]["repeat"]
    assert report["mode"] == "mock" and scores["epochs"] == 3 and len(scores["samples"]) == 128
    for name, item in report["measurements"]["paths"].items():
        assert item["repeat_feedback_steps"] == [2, 3, 4]
        if name.endswith("/change"):
            assert item["history_feedback_steps"] == [2, 3, 4]
            assert item["history_draws"]["recurred"] > 0
        else:
            assert not item["history_feedback_steps"] and "history" not in item["calls"]
    record = suite.joint.review.base.collect(root, exp.VERSIONS)
    run = record["results"]["rental"]["change"]

    def verify():
        check_run(
            run, record["plan"]["tasks"]["rental"], exp.options("change"), "test", [{}, {}, {}]
        )

    verify()
    row = next(r for r in run["receipts"] if r.get("observation") == "repeat_candidate")
    trace = run["trace"]
    history = trace["attempts"][1]["verification"]["history_sample"]
    future = trace["dataloader"]["batches"][3]["positions"][0]
    trial = next(
        t for t in trace["attempts"][1]["verification"]["trials"] if t["status"] == "measured"
    )
    for obj, key, value, reason in [
        (trace["attempts"][0], "edit_statuses", [], "patch status count drift"),
        (row, "request_sha256", "wrong", "repeat request changed"),
        (row, "case", "V01", "non-development probe"),
        (history, f"D{future + 1}", "stable", "future or current history"),
        (trial, "earlier_development", {}, "history grade changed"),
        (
            trace["attempts"][1]["combination_review"],
            "repeated_development",
            {},
            "repeat feedback drift",
        ),
    ]:
        with monkeypatch.context() as mp:
            mp.setitem(obj, key, value)
            with pytest.raises(StopSearch, match=reason):
                verify()
