"""Separate shared V2 training examples from observations after the split."""

import json

import pytest

from packages.benchmark.skillopt_refund import StopSearch
from packages.benchmark.skillopt_v2_review import before_feedback


def test_same_inputs_can_change_before_the_first_feedback():
    expected = {"a": 1, "b": 2}
    case = {"question": "input", "expected_answer": json.dumps(expected)}
    task = {"cases": {"D01": case}}
    row = {
        "case": "D01",
        "role": "target",
        "step": 2,
        "content": json.dumps(expected),
        "request_sha256": "same",
    }
    stop = {"role": "optimizer", "step": 2}
    changed = {**row, "content": json.dumps({"a": 1, "b": 3})}
    data = {
        "control": {"receipts": [{}, row, stop, row]},
        "change": {"receipts": [{}, changed, stop, changed]},
    }
    assert list(before_feedback(task, data, 1).values()) == [1, 1, 1]
    changed["request_sha256"] = "different"
    with pytest.raises(StopSearch, match="unpaired second batch"):
        before_feedback(task, data, 1)
