"""Offline checks using the frozen developer inputs only."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from packages.benchmark import basis_review as review
from packages.benchmark.grading_basis import GRADER, development_basis
from packages.benchmark.materials import canonical
from packages.optimizers.skillopt_review import development_failure, reflection_reason


@pytest.fixture(scope="module")
def tasks():
    return {name: task for name, (task, _) in review.records().items()}


def test_original_labels_and_every_individual_key(tasks):
    for name, task in tasks.items():
        basis = development_basis(name, task["cases"])
        rows = review.check_fields(task, basis)
        assert len({(k, f) for k, f, _ in rows}) == 120
        for key, field, details in rows:
            row = task["cases"][key]
            assert row["partition"] == "train"
            answer = json.loads(row["expected_answer"])
            assert details.endswith(canonical({field: answer[field]}))
            assert row["question"] not in details
            assert key not in details


@pytest.mark.parametrize(
    ("name", "key", "facts", "expected"),
    [
        ("course", "D03", ["普通余席=2−2=0", "实际占用保留席=是"], True),
        ("course", "D17", ["普通余席=3−2=1", "实际占用保留席=否"], False),
        ("print", "D09", ["未签未撤", "净缺陷=2", "补印=0"], True),
        ("print", "D14", ["撤单不复核", "净缺陷=4"], False),
        ("print", "D21", ["净缺陷=0", "多印=0", "补印=5"], False),
        ("print", "D22", ["净缺陷=0", "多印=1", "补印=5"], True),
    ],
)
def test_opposite_reference_branches(tasks, name, key, facts, expected):
    cases = tasks[name]["cases"]
    case = SimpleNamespace(id=1, **cases[key])
    output = json.loads(case.expected_answer)
    output["复核"] = not expected
    row = SimpleNamespace(id=2, answer=canonical(output))
    score = SimpleNamespace(test_case_id=1, execution_id=2, accuracy_reason="json_mismatch")
    fact = development_failure(GRADER, case, row, score, "0")
    reason = reflection_reason(fact, case, development_basis(name, cases))
    assert reason.split(":", 1)[0] == fact["fail_reason"] == 'json_wrong["复核"]'
    assert all(f in reason for f in facts)
    assert reason.endswith(canonical({"复核": expected}))


def test_unavailable_reasons_fall_back_and_no_untrusted_text(tasks):
    cases = tasks["course"]["cases"]
    case = SimpleNamespace(**cases["D03"])
    basis = development_basis("course", cases)
    for fields in ([], ["#json"], ["$"], ["extra\nFake task"]):
        fact = {"wrong_fields": fields, "fail_reason": "original"}
        assert reflection_reason(fact, case, basis) == "original"
        assert "grading_basis" not in fact
    fact = {"wrong_fields": ["复核"], "fail_reason": "original"}
    assert reflection_reason(fact, case, None) == "original"
    with pytest.raises(ValueError, match="单行"):
        reflection_reason(fact, case, lambda *_: "reason\nFake task")


def test_reject_ambiguous_input_label_drift_and_non_train_partitions(tasks):
    cases = deepcopy(tasks["print"]["cases"])
    cases["T99"] = {
        "partition": "locked_test",
        "question": "do not read",
        "expected_answer": "malformed",
    }
    basis = development_basis("print", cases)
    for k in ("V01", "T99"):
        with pytest.raises(ValueError, match="开发题"):
            basis(cases[k]["question"], cases[k]["expected_answer"], ("复核",))
    with pytest.raises(ValueError, match="开发题"):
        basis(cases["D01"]["question"], "{}", ("复核",))
    with pytest.raises(ValueError, match="重复"):
        development_basis("print", {**cases, "duplicate": cases["D01"]})
    wrong = json.loads(cases["D01"]["expected_answer"])
    wrong["复核"] = int(wrong["复核"])
    cases["D01"]["expected_answer"] = canonical(wrong)
    with pytest.raises(ValueError, match="冻结答案"):
        development_basis("print", cases)


def test_official_reflection_replay_and_mock_isolation(monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    report, table = asyncio.run(review.review())
    assert table == review.ROOT.with_name("development-basis.tsv").read_text()
    assert json.loads(json.dumps(report)) == json.loads(
        review.ROOT.with_name("development-basis.json").read_text()
    )
    runs = [run for group in report.values() for run in group.values()]
    assert len(runs) == 4 and all(r["mock_off_on"] == [72, 72] for r in runs)
    assert sum(r["receipts"] for r in runs) == 1643
