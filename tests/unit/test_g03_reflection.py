import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from packages.optimizers import OptimizerPlan
from packages.optimizers.official_gepa import COMPONENT, Attempt, _Adapter
from packages.optimizers.reflection import add_contrasts


def sample(text, score, answer="ignored"):
    return {"Inputs": text, "Feedback": {"score": score, "reference": answer}}


def test_nearest_success_by_question_only_and_stable_ties():
    rows = [
        sample("Sales revenue growth in 2024", 0),
        sample("Sales revenue growth per quarter", 1),
        sample("Sales revenue growth in 2023", 1, "different"),
        sample("Sales revenue growth in 2022", 1),
    ]
    pairs = add_contrasts(rows, [7, 8, 9, 10])
    assert pairs == [{"failure_id": 7, "success_id": 9, "similarity": 1}]
    assert "correct Example 3" in rows[0]["Feedback"]["Contrast"]
    assert all("Contrast" not in row["Feedback"] for row in rows[1:])


def test_chinese_matching_skips_unrelated_positive_despite_identical_report():
    def record(q):
        return json.dumps({"pre_text": ["repeated operating income data"] * 3, "question": q})

    rows = [
        sample(record("本期销售收入同比下降8%"), 0),
        sample(record("每股股息是多少"), 1),
        sample(record("本期销售收入同比上升4%"), 1),
    ]
    pairs = add_contrasts(rows, [1, 2, 3])
    assert pairs[0]["success_id"] == 3
    assert "correct Example 3" in rows[0]["Feedback"]["Contrast"]


@pytest.mark.parametrize(
    "other,score,ident",
    [
        ("asset turnover", 1, 9),
        ("sales revenue growth", 0, 9),
        ("sales revenue growth", 1, 8),
        ("sales revenue growth", 0.5, 9),
    ],
)
def test_no_fabricated_success_or_fallback_to_unrelated_samples(other, score, ident):
    rows = [sample("sales revenue growth", 0), sample(other, score)]
    pairs = add_contrasts(rows, [8, ident])
    assert pairs[0]["success_id"] is None and pairs[0]["similarity"] is None
    assert all("Contrast" not in row["Feedback"] for row in rows)


@pytest.mark.parametrize(
    "settings",
    [
        {"engine": "legacy"},
        {"engine": "gepa", "selection": "current_best"},
        {"engine": "gepa", "defer_locked": True},
    ],
)
def test_contrasts_do_not_change_legacy_or_g02(settings):
    with pytest.raises(ValidationError):
        OptimizerPlan(**settings, reflection="contrastive")
    assert OptimizerPlan(**settings).reflection == "standard"


@pytest.mark.parametrize("wrong", ["parent", "batch", "validation", "round"])
def test_only_current_parent_training_batch_can_be_used(wrong):
    pytest.importorskip("gepa")
    events = SimpleNamespace(attempts=[Attempt(1)])
    adapter = _Adapter(
        events,
        {2: ("sales rate", "a"), 3: ("sales rate", "b")},
        [4, 5],
        lambda *_: (["x", "b"], [0, 1]),
        "goal",
        "contrastive",
    )
    candidate = {COMPONENT: "first"}
    batch = adapter.evaluate([2, 3], candidate, capture_traces=True)
    if wrong == "parent":
        candidate = {COMPONENT: "other"}
    elif wrong == "batch":
        adapter.evaluate([3, 2], candidate, capture_traces=True)
    elif wrong == "round":
        events.attempts.append(Attempt(2))
    else:
        batch = adapter.evaluate([4, 5], candidate)
    with pytest.raises(ValueError, match="parent training batch"):
        adapter.make_reflective_dataset(candidate, batch, [COMPONENT])
    assert adapter.feedback_error is not None


def test_demo_is_offline_and_matches_checkpoint(monkeypatch):
    pytest.importorskip("gepa")
    from pathlib import Path

    from apps.api.app.api.routes import optimization
    from packages.benchmark.g03_offline import compare

    def deny(*args, **kwargs):
        pytest.fail("the exercise must not access the site database, model keys or network")

    for attr in ("SessionLocal", "register_secret", "clear_run_secrets", "_run_in_background"):
        monkeypatch.setattr(optimization, attr, deny)
    monkeypatch.setattr("packages.loop_core.runner.resolve_model_api_key", deny)
    monkeypatch.setattr("packages.loop_core.llm_client.LLMClient.chat", deny)
    monkeypatch.setattr("socket.socket.connect", deny)
    data = asyncio.run(compare())
    archive = Path(__file__).resolve().parents[2] / "docs/checkpoints/2026-12-21/g03-offline.json"
    assert data == json.loads(archive.read_text())
    left, right = data["standard"], data["contrastive"]
    assert left["target_calls"] == right["target_calls"] == 22
    assert left["reflection_calls"] == right["reflection_calls"] == 2
    assert left["reflection_input_units"] < right["reflection_input_units"]
    for a, b in zip(left["rounds"], right["rounds"], strict=True):
        assert a["positions"] == b["positions"]
        assert a["parent"] == b["parent"] and a["pool_index"] == b["pool_index"]
        assert not a["pairs"]
        for pair in b["pairs"]:
            assert pair["failure_position"] in b["positions"]
            assert pair["success_position"] is None or pair["success_position"] in b["positions"]
    assert [r["validation_regressed"] for r in right["rounds"]] == [1, 0]
    assert [r["regression_passed"] for r in right["rounds"]] == [False, True]
    assert sum(p["success_position"] is None for r in right["rounds"] for p in r["pairs"]) == 1


def test_coverage_never_borrows_from_later_rounds_or_another_version():
    from packages.benchmark.g03_coverage import coverage

    questions = {i: f"revenue growth rate {i}" for i in range(1, 6)}
    ids = [[1], [2], [3], [2], [4], [5]]
    parents = [None, None, 7, None, None, 7]
    batches = [
        {
            "round": n,
            "case_ids": batch,
            "candidate_id": parent,
            "scores": [int(n == 2)],
            "partition": "train",
        }
        for n, (batch, parent) in enumerate(zip(ids, parents, strict=True), 1)
    ]
    result = coverage(batches, questions, ids, parents)
    assert result["any_neighbor_ignoring_scores"] == result["misses"] == 5
    # The sole correct observation is from another version in round 3,
    # repeated (now wrong) in round 4 and therefore stale from then on.
    assert result["same_batch"] == result["with_history"] == 0
    batches[3]["case_ids"] = [5]
    ids[3] = [5]
    result = coverage(batches, questions, ids, parents)
    assert [r["round"] for r in result["rounds"] if r["with_history"]] == [4, 5]
    batches[1]["partition"] = "validation"
    with pytest.raises(ValueError, match="partition"):
        coverage(batches, questions, ids, parents)
