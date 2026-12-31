"""Real GEPA engine, scripted model boundary. No live providers or sealed examples."""

import json
import socket
from dataclasses import replace

import pytest

from packages.evaluation.comparison import EvaluationResult, Plan, TrialKey, review
from packages.evaluation.graders import Grader
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers.gepa_skill import run_offline
from scripts.gepa_skill_v1 import AREA, BIN, SKILL, answer, examples, scripted_writer, simulate

pytest.importorskip("gepa")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("network attempted")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)


def run(**overrides):
    params = {
        "business": "warehouse",
        "skill": SKILL,
        "examples": examples(),
        "grader": Grader(kind="json"),
        "answer": answer,
        "rewrite": scripted_writer(),
        "width": 2,
        "rounds": 2,
        "max_targets": 46,
        "max_rewrites": 4,
    }
    return run_offline(**(params | overrides))


def test_pareto_siblings_lineage_and_p0():
    result = simulate(2)
    first, second = result.rounds
    assert result.pool == ["seed", "1-0", "1-1", "2-0", "2-1"]
    assert first.parent == "seed" and second.parent in first.proposals
    assert result.best_id in second.proposals
    assert result.calls == {"target": 46, "optimizer": 4}
    assert result.stop == "max_rounds"
    for step in result.rounds:
        assert len(step.prompts) == 2 and len(set(step.prompts)) == 1
        assert list(step.decisions.values()) == ["selected", "selected"]
        for key in step.proposals:
            assert result.drafts[key].parent == step.parent
            assert result.drafts[key].body.startswith(result.drafts[step.parent].body)
        assert len(step.development.valid) == 18 and not step.development.issues
        assert len(step.development.plan.comparisons) == 3
    pair = first.development.summary()["comparisons"][-1]
    assert (pair["fixed_fields"], pair["harmed_fields"]) == (3, 3)
    assert len(result.validation.plan.comparisons) == 10
    val = result.validation
    plan = replace(val.plan, comparisons=(("2-1", "1-0"),))
    assert review(plan, val.observations).summary()["comparisons"][0]["harmed"] == 1
    assert not review(plan, val.observations[:-1]).summary()["complete"]
    assert json.dumps(result.report(), sort_keys=True) == json.dumps(
        simulate(2).report(), sort_keys=True
    )


def test_single_proposal():
    result = simulate(1)
    assert result.pool == ["seed", "1-0", "2-0"]
    assert result.calls == {"target": 30, "optimizer": 2}
    assert result.rounds[1].parent == "1-0"


def test_only_development_feedback_reaches_reflection():
    rows = examples()
    rows[-1] = replace(
        rows[-1], question="VAL_QUESTION:7", expected='{"area":"VAL_SECRET","bin":"007"}'
    )
    prompts = []
    writer = scripted_writer()

    def reflect(prompt):
        prompts.append(prompt)
        return writer(prompt)

    result = run(examples=rows, rewrite=reflect)
    assert len(prompts) == 4
    for step, prompt in zip(result.rounds, prompts[::2], strict=True):
        assert result.drafts[step.parent].body in prompt
        assert "VAL_SECRET" not in prompt and "VAL_QUESTION" not in prompt
        assert all(e.question in prompt and e.expected in prompt for e in rows[:6])
        assert "## fields" in prompt and "wrong_value" in prompt
    assert "VAL_SECRET" not in json.dumps(result.report())


@pytest.mark.parametrize(
    ("other", "decision", "calls"),
    [(AREA, "duplicate:1-0", 22), ("same", "rejected", 22), (BIN, "selected", 24)],
)
def test_same_parent_proposals(other, decision, calls):
    edits = iter([AREA, other])
    result = run(rounds=1, rewrite=lambda _: SKILL + "\n" + next(edits))
    step = result.rounds[0]
    assert step.decisions == {"1-0": "selected", "1-1": decision}
    assert len(step.development.valid) == 18
    assert result.calls == {"target": calls, "optimizer": 2}
    assert ("1-1" in result.pool) == (decision == "selected")


def test_no_gain_does_not_enter_validation():
    result = run(rewrite=lambda _: SKILL)
    assert result.pool == ["seed"]
    assert result.calls == {"target": 38, "optimizer": 4}
    assert all(set(r.decisions.values()) == {"rejected"} for r in result.rounds)


@pytest.mark.parametrize(
    ("targets", "rewrites", "steps", "stop"),
    [
        (23, 4, 0, "max_target_calls"),
        (24, 4, 1, "max_target_calls"),
        (45, 4, 1, "max_target_calls"),
        (46, 1, 0, "max_optimizer_calls"),
        (46, 3, 1, "max_optimizer_calls"),
    ],
)
def test_preflight_no_partial_round(targets, rewrites, steps, stop):
    result = run(max_targets=targets, max_rewrites=rewrites)
    assert len(result.rounds) == steps and result.stop == stop
    assert result.calls["target"] == 2 + 22 * steps
    assert result.calls.get("optimizer", 0) == 2 * steps


def test_seed_must_fit():
    with pytest.raises(ResourceBudgetExhausted):
        run(max_targets=1, answer=lambda *_: pytest.fail("unexpected answer"))


@pytest.mark.parametrize("failure", ["answer", "rewrite", "empty"])
def test_no_fallback_or_partial_result(failure):
    calls = []

    def fail(*args):
        calls.append(args)
        if failure == "empty":
            return " "
        raise ValueError("script failure")

    with pytest.raises(ValueError, match="script failure|empty skill proposal"):
        run(**{"answer" if failure == "answer" else "rewrite": fail})
    assert len(calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"partition": "locked_test"},
        {"id": "case-0"},
        {"family": "warehouse-A"},
        {"question": "a:105"},
        {"expected": "bad json"},
    ],
)
def test_reject_before_answer(changes):
    rows = examples()
    rows[-1] = replace(rows[-1], **changes)
    with pytest.raises(ValueError):
        run(examples=rows, answer=lambda *_: pytest.fail("unexpected answer"))


def test_markdown_survives_official_extraction():
    body = SKILL + "\n" + AREA + '\n```json\n{"area":"A","bin":"004"}\n```\n' + BIN
    result = run(rounds=1, rewrite=lambda _: body)
    assert result.drafts["1-0"].body == result.drafts["1-1"].body == body


def test_cannot_substitute_old_parent_answers():
    first, second = run(rewrite=lambda _: SKILL).rounds
    rows = [r for r in second.development.observations if r.key.candidate != "seed"]
    rows.extend(r for r in first.development.observations if r.key.candidate == "seed")
    checked = review(second.development.plan, rows)
    assert len(checked.issues) == 6 and len(checked.valid) == 12


def test_only_second_sibling_selected():
    proposals = iter([SKILL, SKILL + "\n" + BIN])
    result = run(rounds=1, rewrite=lambda _: next(proposals))
    assert result.pool == ["seed", "1-1"] and result.best_id == "1-1"
    assert result.rounds[0].decisions == {"1-0": "rejected", "1-1": "selected"}


def test_interrupted_second_sibling_cannot_be_reported():
    calls = []

    def interrupted(body, question):
        calls.append((body, question))
        if BIN in body:
            raise ValueError("interrupted second proposal")
        return answer(body, question)

    with pytest.raises(ValueError, match="interrupted second proposal"):
        run(answer=interrupted)
    assert len(calls) == 15


def test_serialized_receipts_rebuild_p0_metrics():
    saved = json.loads(json.dumps(simulate(2).report(), sort_keys=True))
    groups = [step["development"] for step in saved["rounds"]] + [saved["validation"]]
    for group in groups:
        plan = Plan.from_dict(group.pop("plan"))
        rows = []
        for entry in group.pop("observations"):
            key = TrialKey(**entry.pop("key"))
            rows.append(EvaluationResult(key=key, **entry))
        assert review(plan, rows).summary() == group
    assert sum(g["valid"] for g in groups) == saved["calls"]["target"]
