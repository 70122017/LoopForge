"""Plan validation and session accounting. All inputs and turns stay in temporary fixtures."""

import asyncio
import json
import socket

import pytest

from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers import skillopt_business
from scripts import codex_iteration, codex_probe
from tests.integration.test_codex_business import BODY, USAGE, answer, procurement, propose

DIRECT = {"id": "direct", "target": "skill", "engine": "direct", "progress_feedback": True}
ON = {"id": "skillopt_on", "target": "skill", "engine": "skillopt", "progress_feedback": True}
OFF = {**ON, "id": "skillopt_off", "progress_feedback": False}
ABC = [DIRECT, OFF, ON]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("real dispatch forbidden")

    monkeypatch.setattr(codex_probe, "answer", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def _pack(tmp_path, **changes):
    root = tmp_path / "fiction"
    _, spec = procurement(root)
    spec.update(changes)
    (root / "iteration.json").write_text(json.dumps(spec))
    return root


@pytest.mark.parametrize(
    ("changes", "required"),
    [
        ({"target_limit": 65}, "target_limit>=66"),  # 6 + 24 + 36 mandatory before candidates
        (
            {"edit_limit": 9},
            "edit_limit>=10",
        ),  # four ordinary reflections and three slow/meta pairs
        ({"acceptance_limit": 23, "acceptance_repeats": 2}, "acceptance_limit>=24"),
        ({"session_limit": 323}, "session_limit>=324"),  # reserve 240 + 66 + 10 + 8 direct edits
    ],
)
def test_default_plan_refuses_impossible_capacity_at_preview(tmp_path, changes, required):
    def forbidden(*args):
        pytest.fail("never start a turn for a rejected plan")

    root = _pack(tmp_path, **changes)
    with pytest.raises(ResourceBudgetExhausted, match=required):
        asyncio.run(codex_iteration.run(root, invoke=forbidden))


def test_reservations_do_not_force_the_worst_case(tmp_path):
    # Same text for all versions. Only the original and one acceptance panel are payable.
    root = _pack(
        tmp_path, arms=[DIRECT], target_limit=12, edit_limit=4, acceptance_limit=6, session_limit=22
    )
    calls = []

    def same(t, p):
        calls.append(t)
        value = answer(p) if t["case"] else json.dumps({"reasoning": "unchanged", "prompt": BODY})
        return str(t["n"]), USAGE, value

    plan = asyncio.run(codex_iteration.run(root, invoke=same))
    assert not calls
    costs = plan["budget_preview"]
    assert costs["minimum"]["total"] == 22
    assert costs["warnings"] and costs["acceptance"]["maximum"] == 24
    report = asyncio.run(codex_iteration.run(root, tmp_path / "out", plan["seal"], invoke=same))
    assert len(calls) == report["sessions"]["attempts"] == 22
    assert report["sessions"]["unused_reserve"] == 0


def test_dynamic_expense_stops_before_consuming_acceptance(tmp_path):
    root = _pack(tmp_path, arms=[DIRECT], acceptance_limit=24, session_limit=40)
    calls = []

    def distinct(t, p):
        calls.append(t)
        text = answer(p) if t["case"] else propose(t["round"], t["stage"], p)
        return str(t["n"]), USAGE, text

    plan = asyncio.run(codex_iteration.run(root, invoke=distinct))
    assert plan["budget_preview"]["minimum"]["including_reserve"] == 40
    assert "reference exceeds available training capacity" in plan["budget_preview"]["warnings"]
    out = tmp_path / "out"
    with pytest.raises(ResourceBudgetExhausted):
        asyncio.run(codex_iteration.run(root, out, plan["seal"], invoke=distinct))
    stopped = json.loads((out / "interrupted.json").read_text())
    assert len(calls) == stopped["sessions"]["attempts"] == 16
    assert stopped["sessions"]["unused_reserve"] == 24
    assert stopped["budget_exhausted"] and not stopped["acceptance_opened"]
    assert all(t["stage"] != "locked_test" for t in calls)
    assert not (out / "report.json").exists()


def _plan(train=8):
    return {
        "partitions": {"train": train, "validation": 6, "locked_test": 12},
        "rounds": skillopt_business.steps_for(train),
        "skillopt_training": skillopt_business.preview(train),
        "session_limit": 744,
        "per_lane": {"target": 160, "optimizer": 48},
        "distinct_seed_requests": train + 6,
        "acceptance": {
            "repeats": 1,
            "target": 120,
            "snapshots": ["original", "first", "second", "final"],
        },
    }


def test_three_arms_forecast_separates_shared_and_dynamic_counts():
    from scripts.iteration_budget import forecast

    costs = forecast(_plan(), ABC)
    skill = costs["lanes"]["skill"]
    assert skill["direct"]["minimum"] == {"target": 14, "optimizer": 4}
    for lane in ("skillopt_on", "skillopt_off"):
        assert skill[lane]["minimum"] == {"target": 86, "optimizer": 10}
        assert skill[lane]["ordinary_steps"] == skill[lane]["epochs"] == 4
        assert skill[lane]["slow_pair_answers"] == 48
        assert skill[lane]["meta_updates"] == 3
        assert skill[lane]["dynamic_validation_max"] == 48
    assert costs["minimum"]["training"] == 100
    assert costs["minimum"]["including_reserve"] == 220
    assert costs["minimum"]["total"] == 112
    assert costs["acceptance"] == {"minimum": 12, "maximum": 120, "reserved": 120}
    ref = costs["reference"]
    assert ref["shared_seed"] == 28
    assert ref["shared_beyond_seed"] == 17
    assert ref["training"] == 333
    assert ref["total"] == 441
    assert costs["limits"]["sessions_including_retries"] == 744
    assert costs["minimum"]["total"] < ref["total"] < costs["limits"]["sessions_including_retries"]


def test_model_payload_determines_cross_target_seed_sharing(tmp_path):
    root = _pack(tmp_path)
    normal = asyncio.run(codex_iteration.run(root))
    assert normal["distinct_seed_requests"] == 12
    cfg = root / "config.yaml"
    cfg.write_text(cfg.read_text().replace("grader: json", "grader: strict_json"))
    distinct = asyncio.run(codex_iteration.run(root))
    assert distinct["distinct_seed_requests"] == 24
    assert (
        distinct["budget_preview"]["minimum"]["training"]
        == normal["budget_preview"]["minimum"]["training"] + 12
    )


def test_two_direct_steps_cannot_create_three_distinct_nonoriginal_snapshots(tmp_path):
    root = _pack(tmp_path, arms=[DIRECT], rounds=2, acceptance_limit=18)
    costs = asyncio.run(codex_iteration.run(root))["budget_preview"]
    assert costs["acceptance"]["maximum"] == 18
    assert not costs["warnings"]


def test_multi_batch_counts_follow_pinned_recipe():
    from scripts.iteration_budget import forecast

    plan = _plan(train=41)
    plan["per_lane"]["target"] = 512
    costs = forecast(plan, [ON])
    s = costs["lanes"]["skill"]["skillopt_on"]
    assert s["ordinary_steps"] == 8
    assert s["minimum"] == {"target": 6 + 41 * 4 + 2 * 3 * 20, "optimizer": 4 * (5 + 1) + 6}
    assert costs["reference"]["shared_beyond_seed"] == 0


@pytest.mark.parametrize(
    "engine,total,charged_target,target_cap,optimizer_cap",
    [
        ("skillopt", 82, 66, 66, 10),
        # 6 validation + 6 parent + 6 proposal + 6 validation slots.
        # A perfect seed consumes only 12. Subsequent parent reads are cached.
        ("gepa", 18, 12, 24, 1),
    ],
)
def test_native_engine_can_finish_at_necessary_capacity(
    tmp_path, engine, total, charged_target, target_cap, optimizer_cap
):
    from tests.integration.test_codex_business import LINES

    arm = (
        ON
        if engine == "skillopt"
        else {"id": "gp", "engine": "gepa", "target": "prompt", "progress_feedback": True}
    )
    root = _pack(
        tmp_path,
        arms=[arm],
        target_limit=target_cap,
        edit_limit=optimizer_cap,
        session_limit=total,
        acceptance_limit=6,
    )
    calls = []

    def perfect(t, p):
        calls.append(t)
        text = (
            answer(p.replace(LINES[0], LINES[4]))
            if t["case"]
            else ('{"patch":{"edits":[]}}' if t["stage"] == "analyst" else "{}")
        )
        return str(t["n"]), USAGE, text

    plan = asyncio.run(codex_iteration.run(root, invoke=perfect))
    report = asyncio.run(codex_iteration.run(root, tmp_path / "out", plan["seal"], invoke=perfect))
    assert report["sessions"]["attempts"] == len(calls) == total
    cost = plan["budget_preview"]
    assert cost["minimum"]["total"] == total
    assert cost["lanes"][arm["target"]][arm["id"]]["required_target_capacity"] == target_cap
    assert cost["minimum"]["target"] == charged_target


def test_same_feedback_is_not_mistaken_for_a_pair():
    from scripts.iteration_budget import forecast

    two_on = [ON, {**ON, "id": "independent_repeat"}]
    costs = forecast(_plan(), two_on)
    assert costs["minimum"]["training"] == 2 * 96 - 14
    assert costs["reference"]["shared_beyond_seed"] == 0
    costs = forecast(_plan(), [*two_on, OFF])
    assert costs["minimum"]["training"] == 2 * 96 - 14
    assert costs["reference"]["shared_beyond_seed"] == 17


def test_gepa_requires_capacity_even_if_seed_may_pass_every_case(tmp_path, monkeypatch):
    from tests.integration.test_codex_business import LINES

    arm = {"id": "gp", "engine": "gepa", "target": "prompt", "progress_feedback": True}
    root = _pack(tmp_path, arms=[arm], target_limit=23)
    calls = []

    def perfect(t, p):
        calls.append(t)
        return str(t["n"]), USAGE, answer(p.replace(LINES[0], LINES[4]))

    # Even without preflight the uncached first parent still needs a full round.
    with monkeypatch.context() as legacy:
        legacy.setattr(codex_iteration, "forecast", lambda *_: {})
        plan = asyncio.run(codex_iteration.run(root, invoke=perfect))
        with pytest.raises(ValueError, match="incomplete GEPA search"):
            asyncio.run(
                codex_iteration.run(root, tmp_path / "legacy", plan["seal"], invoke=perfect)
            )
        assert len(calls) == 6  # seed validation only
    calls.clear()
    with pytest.raises(ResourceBudgetExhausted):
        asyncio.run(codex_iteration.run(root, invoke=perfect))
    assert not calls


@pytest.mark.parametrize("cap", [29, 30])
def test_gepa_old_capacity_boundary_reuses_the_perfect_parent(tmp_path, cap):
    from tests.integration.test_codex_business import LINES

    arm = {"id": "gp", "engine": "gepa", "target": "prompt", "progress_feedback": True}
    root = _pack(tmp_path, arms=[arm], target_limit=cap, acceptance_limit=6, session_limit=18)
    calls = []

    def perfect(t, p):
        calls.append(t)
        return str(t["n"]), USAGE, answer(p.replace(LINES[0], LINES[4]))

    plan = asyncio.run(codex_iteration.run(root, invoke=perfect))
    assert plan["budget_preview"]["lanes"]["prompt"]["gp"]["required_target_capacity"] == 24
    report = asyncio.run(codex_iteration.run(root, tmp_path / "out", plan["seal"], invoke=perfect))
    assert report["sessions"]["attempts"] == len(calls) == 18
    assert sum(c["stage"] == "locked_test" for c in calls) == 6
