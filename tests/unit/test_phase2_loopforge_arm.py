"""Exercise the real LoopRunner with the Phase 2 shared scorer boundary."""

import json
from pathlib import Path

import pytest

from packages.loop_core.llm_client import LLMResponse, LLMUsage
from phase2.loopforge_arm import run_loopforge

ORIGINAL = "Starting mail extraction instructions."
LOCAL_REPAIR = "Extract the email fields with verified supporting evidence."


class _Reflection:
    total_usage = LLMUsage()

    def __init__(self):
        self.seen_failures = []

    async def reflect(self, current_prompt, optimization_goal, failures, metrics):
        self.seen_failures.extend(failures)
        return LLMResponse(content="{}", parsed={})

    async def mutate(self, current_prompt, goal, reflection, strategy, object_type):
        prompt = LOCAL_REPAIR if strategy == "local_repair" else "Rewrite all instructions from scratch."
        return LLMResponse(content="{}", parsed={"content": prompt})


def _case(case_id: str) -> dict:
    return {
        "case_id": case_id,
        "mail": {"subject": case_id, "body": "Synthetic message", "split": "development"},
        "expected": {"category": "interview_invitation"},
    }


@pytest.mark.parametrize("regresses_at_gate", [False, True])
def test_loopforge_arm_runs_native_selection_and_gate(tmp_path: Path, regresses_at_gate: bool):
    train = [_case(f"train-{index}") for index in range(4)]
    validation = [_case(f"validation-{index}") for index in range(2)]
    gate = [_case("dev-gate")]
    reflection = _Reflection()
    evaluations: list[tuple[str, str]] = []

    def evaluate(prompt: str, case: dict) -> dict:
        case_id = case["case_id"]
        evaluations.append((prompt, case_id))
        if prompt == LOCAL_REPAIR:
            score = 0.0 if regresses_at_gate and case_id == "dev-gate" else 1.0
        else:
            score = 0.25 if prompt == ORIGINAL else 0.0
        prediction = {"category": "interview_invitation" if score == 1.0 else "other"}
        return {
            "score": score,
            "prediction": prediction,
            "raw_prediction": prediction,
            "feedback": "example feedback",
            "latency_ms": 0.5,
            "input_tokens": None,
            "output_tokens": None,
            "error": None,
        }

    outcome = run_loopforge(
        seed_prompt=ORIGINAL,
        train=train,
        validation=validation,
        gate=gate,
        evaluate=evaluate,
        reflection=reflection,
        run_dir=tmp_path,
        seed=0,
    )

    assert outcome["status"] == "completed"
    assert outcome["prompt"] == (ORIGINAL if regresses_at_gate else LOCAL_REPAIR)
    assert len(outcome["candidates"]) == 2
    assert {item["strategy"] for item in outcome["candidates"]} == {"local_repair", "global_rewrite"}
    assert outcome["report"]["locked_test_passed"] == (not regresses_at_gate)
    assert len(evaluations) == 20
    assert [item for item in evaluations if item[1] == "dev-gate"] == [
        (ORIGINAL, "dev-gate"),
        (LOCAL_REPAIR, "dev-gate"),
    ]
    assert len(reflection.seen_failures) == 4
    for failure in reflection.seen_failures:
        assert "train-" in failure["question"]
        assert "candidate_output" not in failure["expected"]


@pytest.mark.parametrize(("category", "quote", "allows_change"), [
    ("prompt_gap", "Example Ltd", True),
    ("prompt_gap", "Gold Only Ltd", False),
    ("missing_evidence", "", False),
    ("label_conflict", "Example Ltd", False),
    ("execution_issue", "", False),
    ("uncertain", "", False),
])
def test_native_evidence_gate_uses_visible_input_and_partial_errors(tmp_path, category, quote, allows_change):
    from packages.loop_core.llm_client import LLMClient, LLMConfig

    calls = []

    class Reflector(LLMClient):

        async def chat(self, messages, *, tag, **kwargs):
            calls.append(tag)
            if tag == "mutate":
                return LLMResponse("{}", parsed={"content": LOCAL_REPAIR})
            assert tag == "reflect"
            batch = json.loads(messages[1]["content"].split("Failed Cases:\n")[1].split("\n\nMetrics:")[0])
            assert len(batch) == 1
            assert batch[0]["question"] == "Invitation from Example Ltd"
            assert batch[0]["scores"]["accuracy"] == 0.8
            return LLMResponse("{}", parsed={"diagnoses": [{
                "test_case_id": batch[0]["test_case_id"], "category": category,
                "cause": "missed explicit hiring organization", "input_quote": quote,
                "action": "inspect the invitation title", "risk": "mistaking a platform for a company",
            }]})

    reflection = Reflector(LLMConfig())
    subjects = {
        "train": "Invitation from Example Ltd",
        "val": "Interview scheduling at Northwind Studio",
        "gate": "Harbor Press invites you to a final interview",
    }
    result = run_loopforge(
        seed_prompt=ORIGINAL, train=[_case("train")], validation=[_case("val")], gate=[_case("gate")],
        evaluate=lambda prompt, case: {"prediction": {}, "score": 0.8 if prompt == ORIGINAL else 1.0},
        reflection=reflection, run_dir=tmp_path, seed=1, max_candidates=1,
        visible_input=lambda case: subjects[case["case_id"]],
    )
    assert result["status"] == "completed"
    assert ("mutate" in calls) == allows_change
    assert result["prompt"] == (LOCAL_REPAIR if allows_change else ORIGINAL)
