import pytest

from phase2.official_arm import run_official_gepa


def sample_cases(prefix: str) -> list[dict]:
    return [
        {
            "case_id": f"{prefix}-{index}",
            "mail": {"subject": f"{prefix.upper()}_ONLY_{index}", "body": "Example invitation."},
            "expected": {},
        }
        for index in range(2)
    ]


def test_official_gepa_runs_with_train_only_feedback_and_hard_cap(tmp_path):
    pytest.importorskip("gepa")
    train = sample_cases("train")
    validation = sample_cases("validation")
    calls = []
    proposed_prompt = "Extract the job title exactly as written."

    def evaluate(prompt, case):
        calls.append((case["case_id"], prompt))
        score = 1.0 if prompt == proposed_prompt else 0.0
        return {"score": score, "prediction": {"category": "interview_invitation"},
                "feedback": "Find the original matching title."}

    def reflection(model_input):
        assert "TRAIN_ONLY_" in model_input
        assert "VALIDATION_ONLY_" not in model_input
        return f"```\n{proposed_prompt}\n```"

    result = run_official_gepa(
        seed_prompt="Extract facts.", train=train, validation=validation, evaluate=evaluate,
        reflection=reflection, run_dir=tmp_path / "gepa", max_evals=8, seed=0, max_iterations=1,
    )

    assert result["prompt"] == proposed_prompt
    assert result["metric_calls"] == len(calls) == 8
    assert result["iterations"] == 1
    assert result["reflection_calls"] == 1
    assert result["best_candidate_index"] == 1
    assert result["candidates"][1]["parent_indices"] == [0]
    assert result["proposals"][0]["accepted"] is True


def test_budget_too_small_for_next_iteration_stops_after_seed(tmp_path):
    pytest.importorskip("gepa")

    def reflection(_model_input):
        pytest.fail("GEPA started an iteration without enough remaining budget")

    result = run_official_gepa(
        seed_prompt="Extract facts.", train=sample_cases("train"),
        validation=sample_cases("validation"),
        evaluate=lambda _prompt, _case: {"score": 0.0, "feedback": "Try again."},
        reflection=reflection, run_dir=tmp_path / "gepa", max_evals=7, seed=0,
    )

    assert result["metric_calls"] == 2
    assert result["iterations"] == 0
    assert result["proposals"] == []
