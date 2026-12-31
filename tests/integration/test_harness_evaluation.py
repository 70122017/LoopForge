"""Offline archive and fixture checks. No subprocesses, model calls or credentials."""

import json
from dataclasses import replace

import pytest

from packages.evaluation.comparison import review
from packages.evaluation.harness import classify_tools, combine
from scripts import harness_evaluation as h


def test_archive_is_not_a_complete_model_comparison():
    checked, summary = h.evaluate()
    assert not summary["complete"] and not summary["complete_live_comparison"]
    assert summary["planned"] == 64 and summary["valid"] == 32
    assert {i["key"]["candidate"] for i in checked.issues} == {"A", "B"}
    a, b, c, d = summary["candidates"].values()
    assert a["success_rate"] is None and b["success_rate"] is None
    assert (c["passed"], d["passed"]) == (9, 13)
    assert (c["correct_fields"], d["correct_fields"]) == (26, 42)
    assert "routing" not in c
    assert d["routing"]["accuracy"] == 15 / 16
    assert d["routing"]["false_trigger"] == 1
    assert d["tools"]["recovery_rate"] is None
    assert d["micro_cny_per_success"] == 355506 / 13
    assert c["file"] == {"last_write": 16}
    assert [pair["comparable"] for pair in summary["comparisons"]] == [0, 16, 0, 0]
    diff = summary["comparisons"][1]
    assert (diff["fixed"], diff["harmed"], diff["fixed_fields"], diff["harmed_fields"]) == (
        4,
        0,
        19,
        3,
    )
    assert sum(len(r["harmed_fields"]) for r in summary["pairs"]) == 3


def test_identical_business_inputs_and_no_oracle(tmp_path):
    source, plan, tasks, gold = h.prepare("simulation")
    assert len(list(plan.expected())) == 64 and plan.deduplicated()[1] == {}
    for business, spec in h.suite.CASES.items():
        folder = tmp_path / business
        name = h.suite.build(folder, business, "B", snapshot=True)
        for uid, *_ in spec["cases"]:
            task = tasks[business, uid]
            assert (
                folder / name / "evals/files" / uid / "request.json"
            ).read_bytes() == task.input_json.encode()
            assert (folder / name / "SKILL.md").read_text() == task.skill
            a, b = (task.payload(arm, "test", 768) for arm in "AB")
            assert "tools" not in a and "tools" not in b
            assert a["messages"] == b["messages"][1:]
            assert b["messages"][0]["content"] == task.skill
            assert json.dumps(gold[business, uid], ensure_ascii=False) not in str(b)
            assert a["messages"][0]["content"].endswith(task.input_json)
    ledger = h.gateway.Ledger(tmp_path / "ledger")
    answers = h.direct(plan, tasks, ledger, h.scripted)
    calls, _ = h.report.ledger(ledger.path)
    rows = h.read_direct(plan, tasks, gold, answers, calls)
    assert len(rows) == ledger.count == 32 and all(r.passed for r in rows)
    with pytest.raises(ValueError, match="file plan"):
        combine(plan, rows, review(replace(source, repeats=1), []), {})
    answers[0]["call"]["input"] += 1
    with pytest.raises(ValueError, match="ledger mismatch"):
        h.read_direct(plan, tasks, gold, answers, calls)
    answers[0]["mode"] = "archive"
    with pytest.raises(ValueError, match="unexpected text"):
        h.read_direct(plan, tasks, gold, answers, calls)


@pytest.mark.parametrize(
    "answer",
    [
        '{"未修复台数":11.0}',
        '{"未修复台数":true}',
        '{"未修复台数":11,"额外":0}',
        '{"未修复台数":0,"未修复台数":11}',
        "[]",
        "not json",
        " " * 4097,
    ],
)
def test_text_uses_file_types_and_limits(answer):
    _, plan, tasks, gold = h.prepare("simulation")
    k, contract = next((k, t) for k, t in plan.expected() if k.case == "r03" and k.candidate == "A")
    obs = h.score_direct(k, contract, tasks["rental", "r03"], answer, gold["rental", "r03"])
    assert obs.status == "scored" and not obs.passed


def test_recovery_corresponds_to_same_action():
    event = {"tool": "read", "allowed": True, "file": "input/r01/request.json", "success": False}
    events = [event, dict(event, file="result.json", success=True)]
    assert classify_tools(events, "r01")["recovered"] == 0
    events += [
        dict(event, success=True),
        dict(event, tool="write", file="result.json", success=True),
    ]
    assert classify_tools(events, "r01") == {
        "actions": 4,
        "allowed_successes": 3,
        "read_before_write": True,
        "recovery_opportunities": 1,
        "recovered": 1,
    }
    assert not classify_tools(events[::-1], "r01")["read_before_write"]


def test_archive_cannot_be_backfilled():
    source, plan, _, _ = h.prepare("archive")
    with pytest.raises(ValueError, match="archive only"):
        combine(plan, [object()], review(source, []), {})


def test_timeout_does_not_become_wrong_business_answer(tmp_path):
    _, plan, tasks, gold = h.prepare("simulation")
    ledger = h.gateway.Ledger(tmp_path / "ledger")

    def first_timeout(payload):
        if ledger.count == 1:
            raise TimeoutError
        return h.scripted(payload)

    answers = h.direct(plan, tasks, ledger, first_timeout)
    calls, _ = h.report.ledger(ledger.path)
    rows = h.read_direct(plan, tasks, gold, answers, calls)
    assert rows[0].usage["reserved_micro_cny"] > 0
    assert rows[0].status == "failed" and rows[0].passed is None
    assert len(review(plan, rows).valid) == 31


def test_fixture_cannot_run_under_live_plan(tmp_path):
    _, plan, tasks, _ = h.prepare("live")
    with pytest.raises(ValueError, match="provider mode"):
        h.run_matrix(tmp_path, plan, tasks, h.scripted)


SIM = h.BASE / "harness-matrix-01/simulation"


def test_end_to_end_fixture_reproduces_all_four_arms():
    results, summary = h.evaluate(SIM)
    assert summary == h.load(SIM / "summary.json")
    assert len(results.valid) == 64 and not results.issues
    assert summary["complete"] and not summary["complete_live_comparison"]
    assert [x["comparable"] for x in summary["comparisons"]] == [16] * 4
    assert summary["usage"]["micro_cny"] == 0
    for arm in "CD":
        stats = summary["candidates"][arm]
        assert stats["file"] == {"verified_write": 16}
        assert stats["tools"]["read_before_write"] == 16
    for arm in "ABC":
        assert "routing" not in summary["candidates"][arm]
    assert h.evaluate()[1] == h.load(SIM.parent / "archive/summary.json")


def test_cannot_mix_live_and_simulated_files():
    source, plan, _, _ = h.prepare("live")
    with pytest.raises(ValueError, match="incompatible evidence"):
        h.file_results(source, plan, h.load(SIM / "agent.json"), h.load(SIM / "replies.json"))


def test_file_without_snapshot_is_incomplete():
    source, plan, _, _ = h.prepare("simulation")
    replies = h.load(SIM / "replies.json")
    next(iter(replies.values()))["file_sha256"] = None
    files, tools = h.file_results(source, plan, h.load(SIM / "agent.json"), replies)
    results, summary = combine(plan, [], files, tools)
    assert len(results.valid) == 31 and not summary["complete"]
    assert sum(i.get("reason") == "missing_file_digest" for i in results.issues) == 1


def test_modified_evidence_fails_before_scoring(tmp_path):
    import shutil

    folder = tmp_path / "copy"
    shutil.copytree(SIM, folder)
    (folder / "answers.json").write_text("[]")
    with pytest.raises(ValueError, match="evidence drift"):
        h.evaluate(folder)
