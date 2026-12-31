"""Run upstream 0.2.0 in its isolated worker. All model requests go to MockTransport."""

import json
import re
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from packages.evaluation.graders import Grader
from packages.optimizers import OptimizerPlan
from packages.optimizers.skillopt_batches import DevelopmentBatches
from packages.optimizers.skillopt_decisions import CURRENT
from tests.integration.test_web_skillopt import payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414

MODE = "rewrite_from_suggestions"


def body_for(n=7, size=2, rounds=4, validation=3, locked=2, **opts):
    body = payload("skill", rounds=rounds, train_batch_size=size, skill_update_mode=MODE, **opts)
    body["optimizer_seed"] = 17
    body["grader"] = {"kind": "json"}
    body["test_cases"] = [
        {
            "partition": part,
            "family_id": f"{part}-{i}",
            "question": f"{part}-row-{i}",
            "expected_answer": json.dumps({"id": i, "check": True}),
        }
        for part, count in (("train", n), ("validation", validation), ("locked_test", locked))
        for i in range(1, count + 1)
    ]
    return body


def simulate(site, body):
    _, _, models, execute = site
    step = 1
    focus = []

    def respond(model, system, user):
        nonlocal step
        if model == "target":
            part, _, num = user.split("-")
            i = int(num)
            m = re.search(r"Version (\d+)", system)
            v = int(m[1]) if m else 0
            if part == "train":
                ok = v != 0
                if v in (2, 3) and focus and i == focus[0]:
                    ok = False
            else:
                ok = i <= [0, 1, 0, 2, 3][v]
            return json.dumps({"id": i, "check": ok})
        assert "validation-row" not in user + system and "locked_test-row" not in user + system
        one = {"type": "clarify", "instruction": f"change {step}"}
        if "Trajectories" in user:
            if not focus:
                focus.extend(map(int, re.findall(r"train-row-(\d+)", user)))
            return json.dumps({"patch": {"revise_suggestions": [one]}})
        if "## Selected Revise Suggestions" in user:
            text = f"Version {step}"
            if CURRENT in user or not body["optimizer"].get("verify_suggestions"):
                step += 1
            return json.dumps({"new_skill": text})
        if "0-based indices" in user:
            return json.dumps({"selected_indices": [0]})
        return json.dumps({"revise_suggestions": [one]})

    models.respond = respond
    _, summary, report = execute(body)
    assert "candidate_comparison" in report, summary
    return report["candidate_comparison"]["search"], models.requests, focus


@pytest.mark.parametrize("sar", [False, True])
def test_native_batches_reject_repair_and_recurrence(site, sar):
    trace, requests, focus = simulate(site, body_for(verify_suggestions=True, skill_aware=sar))
    steps = trace["attempts"]
    assert trace["training_complete"]
    assert [a["decision"] for a in steps] == [
        "accepted",
        "insufficient_gain",
        "accepted",
        "accepted",
    ]
    assert steps[2]["parent_candidate_id"] == steps[0]["candidate_id"]
    assert trace["selection"] == "skillopt.evaluate_gate:hard"
    batches = trace["dataloader"]["batches"]
    assert [len(b["positions"]) for b in batches] == [2, 2, 2, 1]
    assert sorted(p for b in batches for p in b["positions"]) == list(range(7))
    assert trace["proposal_verification"]["batches"] == [
        [f"D{i + 1}" for i in b["positions"]] for b in batches
    ]
    seen = []
    for a, b in zip(steps, batches, strict=True):
        assert a["cross_batch"]["case_ids"] == seen
        seen += b["case_ids"]
        q = a["verification"]
        assert q["merged"]["development"]["total"] == len(b["positions"])
        assert q["seen_development"]["total"] == len(seen)
        assert all(len(v["answers"]) == len(b["positions"]) for v in q["trials"])
        assert a["working_development"]["total"] == len(b["positions"])
    assert steps[1]["cross_batch"]["vs_working"]["regressed"] == [focus[0]]
    assert steps[2]["combination_feedback"]["working"]["still_regressed"] == []
    assert steps[2]["combination_feedback"]["candidate"]["still_regressed"] == [f"D{focus[0]}"]
    assert steps[3]["cross_batch"]["vs_last_accepted"]["fixed"] == [focus[0]]
    assert trace["dataloader"]["accepted_recurrence"]["relapsed"] == [
        [focus[0], "$"],
        [focus[0], "/check"],
    ]
    recurrence = trace["dataloader"]["accepted_recurrence"]
    assert recurrence["relapsed"] == recurrence["recovered_by_final"]
    assert recurrence["still_wrong"] == []
    assert len(recurrence["observed_repairs"]) == 12
    assert [focus[0], "/check"] in steps[2]["cross_batch"]["final_retained"]["correct"]
    assert not any("locked_test-" in str(r) for r in requests if r["model"] == "optimizer")


def test_insufficient_rounds_rejected_before_any_calls(site):
    client, _, models, _ = site
    response = client.post("/api/optimization/run", json=body_for(rounds=3))
    assert "最大轮数不足" in response.text
    assert not models.requests


def test_batch_scope():
    schedule = DevelopmentBatches(
        [SimpleNamespace(id=i, expected_answer="yes") for i in range(4)], 2
    )
    grader = Grader(kind="exact")
    schedule.advance([3, 1], grader)
    for positions in [[1, 0], [2, 2], [0, -1], [2, 4], [False, 2], [0], None]:
        with pytest.raises(ValueError):
            schedule.advance(positions, grader)
    for size in [0, -1, True, "2"]:
        with pytest.raises(ValidationError):
            OptimizerPlan(engine="skillopt", train_batch_size=size)
    with pytest.raises(ValidationError):
        OptimizerPlan(engine="gepa", train_batch_size=2)


def test_64_distinct_trajectories_and_cumulative_regression(site):
    pytest.importorskip("skillopt")
    from skillopt.datasets.base import SplitDataLoader

    b = body_for(n=64, size=16, validation=12, locked=32, verify_suggestions=True, skill_aware=True)
    trace, requests, _ = simulate(site, b)
    assert trace["training_complete"] and trace["upstream"]["steps"] == 4

    class Ref(SplitDataLoader):
        @property
        def train_items(self):
            return list(range(64))

    expected = Ref().plan_train_epoch(
        epoch=1, steps_per_epoch=4, accumulation=1, batch_size=16, seed=17
    )
    assert [x["positions"] for x in trace["dataloader"]["batches"]] == [b.payload for b in expected]
    # Check real outgoing reflection payloads, not just the trace.
    trajectories = []
    for req in requests:
        if req["model"] != "optimizer":
            continue
        user = req["messages"][1]["content"]
        trajectories.extend(map(int, re.findall(r"### Trajectory \d+ \(id=(\d+)\)", user)))
    assert sorted(trajectories) == list(range(64))
    for i, step in enumerate(trace["attempts"], 1):
        assert set(trajectories[(i - 1) * 16 : i * 16]) == set(expected[i - 1].payload)
        assert step["verification"]["merged"]["development"]["total"] == 16
        assert step["verification"]["seen_development"]["total"] == i * 16
        assert len(step["cross_batch"]["case_ids"]) == (i - 1) * 16
        assert len(step["development_execution_ids"]) == 16
    for step in trace["attempts"]:
        measured = [
            r
            for r in trace["batches"]
            if r["partition"] == "train"
            and r["candidate_id"] == step["candidate_id"]
            and r["round"] == step["round"]
        ]
        assert len(measured) == 1
        assert len(measured[0]["case_ids"]) == 16 * step["round"]


def test_budget_does_not_unlock_after_first_accept(site):
    trace, requests, _ = simulate(site, body_for(max_target_calls=11))
    assert trace["attempts"][0]["decision"] == "accepted"
    assert not trace["training_complete"] and not trace["acceptance_eligible"]
    assert trace["interruption"]["kind"] == "budget_exhausted"
    assert "locked_test-row" not in str(requests)
    assert sum(r["model"] == "target" for r in requests) == 10


def test_patch_uses_loader_and_short_final_batch(site):
    _, _, _, execute = site
    b = payload("skill", rounds=3, train_batch_size=3)
    _, _, report = execute(b)
    trace = report["candidate_comparison"]["search"]
    assert trace["training_complete"] and trace["upstream"]["steps"] == 2
    assert [len(batch["case_ids"]) for batch in trace["dataloader"]["batches"]] == [3, 1]
    assert trace["attempts"][0]["decision"] == "accepted"
    assert trace["attempts"][1]["decision"] == "skip_no_patches"
    assert trace["dataloader"]["accepted_recurrence"]["observed_repairs"] == []


def test_rejected_only_losses_not_counted_as_relapse(site):
    trace, _, _ = simulate(site, body_for(n=4, size=2, rounds=2, verify_suggestions=True))
    assert trace["attempts"][1]["cross_batch"]["previous_repairs_missing"]
    recurrence = trace["dataloader"]["accepted_recurrence"]
    assert recurrence["observed_repairs"] == recurrence["relapsed"] == []


def test_sar_working_refresh_keeps_original_and_batch_separate(site):
    _, _, models, execute = site

    def respond(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            return json.dumps({"id": n, "check": "Check width." in system})
        assert "locked_test-row" not in user and "validation-row" not in user
        if "Trajectories" in user:
            return json.dumps(
                {"patch": {"revise_suggestions": []}, "appendix_notes": ["Check width."]}
            )
        raise AssertionError(user[:120])

    models.respond = respond
    _, _, report = execute(body_for(n=4, rounds=2, skill_aware=True))
    trace = report["candidate_comparison"]["search"]
    assert trace["training_complete"] and not trace["acceptance_eligible"]
    first, second = trace["attempts"]
    assert second["parent_version_id"] == first["appendix_version_id"]
    train = [b for b in trace["batches"] if b["partition"] == "train"]
    assert [b["scores"] for b in train] == [[0, 0], [0, 0], [1, 1, 1, 1]]
    assert train[1]["version_id"] == first["parent_version_id"]
    assert train[2]["version_id"] == second["parent_version_id"]
    assert second["development_execution_ids"] == train[2]["execution_ids"][-2:]
    assert "locked_test-row" not in str(models.requests)
