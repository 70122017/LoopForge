"""A baseline is a read-only observation at a point in time, never a new model run."""

import json
import socket
from ast import literal_eval
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from packages.evaluation.comparison import Candidate, Case, EvaluationResult, Plan
from packages.evaluation.iteration_baseline import baseline
from scripts.iteration_baseline import archive_baselines


def _plan(repeats=1):
    return Plan(
        (
            Case("example", "development", "a", "pair", "a-input", "ref", "g"),
            Case("example", "development", "b", "pair", "b-input", "ref", "g"),
            Case("example", "validation", "secret-id", "secret-group", "v-input", "ref", "g"),
        ),
        (Candidate("original", {"example": "body"}),),
        repeats,
        {"model": "test", "tools": [], "permissions": [], "requests": 50, "micro_cny": 200},
    )


def _results(plan):
    return [
        EvaluationResult(key, contract, True, trace=str(i), answer_sha="ref", grader_sha="g")
        for i, (key, contract) in enumerate(plan.expected())
    ]


def test_no_prefetch_and_no_guess_about_repeat_stability():
    plan = _plan()
    before = baseline(plan, [], budget_preview={"requests": 30})
    assert before["budget_preview"] == {"requests": 30} and before["actual_usage"] is None
    assert before["development"]["missing"] == 2
    assert before["validation"]["headroom"] == "unmeasured"
    assert before["validation"]["wrong"] is None
    assert before["validation"]["mixed_cases"] is None
    after = baseline(plan, _results(plan), actual_usage={"calls": 3})
    assert after["actual_usage"] == {"calls": 3}
    dev = after["development"]
    assert dev["status"] == "measured" and dev["headroom"] == "no_observed_error"
    assert dev["observed_cases"] == dev["passed"] == 2 and dev["observed_families"] == 1
    assert dev["mixed_cases"] is None and dev["repeated_errors"] is None
    assert "secret" not in json.dumps(after)


def test_partial_repeats_only_count_distinct_physical_observations():
    plan = _plan(3)
    a, a2, _, b, b2, _, v, v2, _ = _results(plan)
    rows = [a, replace(a2, passed=False), replace(b, passed=False), replace(b2, passed=False)]
    result = baseline(plan, [*rows, v, replace(v2, trace=v.trace)])
    dev = result["development"]
    assert dev["status"] == "partial" and dev["headroom"] == "errors_observed"
    assert (dev["planned_trials"], dev["valid"], dev["missing"]) == (6, 4, 2)
    assert (dev["wrong"], dev["repeated_cases"], dev["mixed_cases"]) == (3, 2, 1)
    assert dev["repeated_errors"] == 1
    assert result["validation"]["mixed_cases"] is None
    assert result["validation"]["issues"]["duplicate_trace"] == 2
    assert baseline(plan, [v, replace(v2, trace=None)])["validation"]["mixed_cases"] is None


def test_mismatch_duplicate_and_request_failure_are_not_business_errors():
    plan = _plan(2)
    a, a2, b, b2, v, v2 = _results(plan)
    result = baseline(
        plan,
        [
            a,
            a,
            replace(a2, answer_sha="other"),
            replace(b, grader_sha="other"),
            replace(b2, contract="other"),
            replace(v, status="failed", passed=False, reason="secret answer"),
            v2,
        ],
    )
    dev = result["development"]
    assert dev["status"] == "unmeasured" and dev["invalid"] == 4
    assert dev["issues"] == {
        "duplicate": 2,
        "answer_mismatch": 1,
        "grader_mismatch": 1,
        "contract_mismatch": 1,
    }
    valid = result["validation"]
    assert valid["invalid"] == 1 and valid["missing"] == 0 and valid["wrong"] == 0
    assert "secret" not in json.dumps(result)


def test_missing_family_evidence_is_not_inferred_and_locked_rows_are_out_of_scope():
    plan = _plan()
    a, b, v = plan.cases
    aliases = replace(plan, cases=(replace(a, family=" PAIR "), b, v))
    assert baseline(aliases, _results(aliases))["development"]["observed_families"] == 1
    unknown = replace(plan, cases=(replace(a, family="unknown"), b, v))
    dev = baseline(unknown, _results(unknown))["development"]
    assert dev["planned_families"] is None and dev["observed_families"] is None
    with pytest.raises(ValueError, match="original"):
        baseline(replace(plan, cases=(a, b, replace(v, partition="locked_test"))), [])


def test_archive_checks_as_of_request_context_before_scoring():
    from scripts.iteration_selection import receipts, v3

    record = receipts(v3.v.ARCHIVE)
    name, task = next(iter(record["plan"]["tasks"].items()))
    seed = record["results"][name]["official"]["receipts"][0]
    seed["request_sha256"] = "wrong"
    before = archive_baselines(record, v3.v.ARMS)[name]["official"]
    assert before["validation"]["invalid"] == 1
    task["settings"]["target"][1] += 1
    after = archive_baselines(record, v3.v.ARMS)[name]["official"]
    assert after["development"]["valid"] == after["validation"]["valid"] == 0


def test_archive_stops_at_first_editor_and_does_not_bill_shared_replies_twice():
    from packages.benchmark import skillopt_candidates as pool
    from scripts.iteration_selection import receipts

    record = receipts(pool.SOURCE)
    result = archive_baselines(record, pool.ARMS)
    for arms in result.values():
        a, b = arms["official"], arms["direct"]
        assert a["development"] == b["development"]
        assert a["validation"] == b["validation"]
        dev = a["development"]
        assert (dev["planned_cases"], dev["observed_cases"], dev["missing"]) == (64, 16, 48)
        assert dev["observed_families"] <= dev["planned_families"] == 16
        assert a["validation"]["valid"] == 12
        assert a["actual_usage"]["requests"] == 28 and b["actual_usage"]["requests"] == 0
        assert a["budget_preview"]["requests"] == 600
        assert a["development"]["mixed_cases"] is None
    for arms in record["results"].values():
        for key in pool.ARMS:
            rows = arms[key]["receipts"]
            first_edit = next(i for i, row in enumerate(rows) if row["role"] == "optimizer")
            rows[first_edit + 1 :] = [rows[0]]
    assert result == archive_baselines(record, pool.ARMS)


def test_historical_audit_includes_only_original_pre_edit_evidence(monkeypatch):
    from scripts import iteration_selection as audit

    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("network during replay"))
    baselines = audit.audit()["baselines"]
    for label, arms in (("matched", audit.pool.ARMS), ("v3", audit.v3.v.ARMS)):
        assert len(baselines[label]) == 2
        for observations in baselines[label].values():
            assert set(observations) == set(arms)
            for original in observations.values():
                assert original["development"]["observed_cases"] == 16
                assert original["validation"]["valid"] == 12


def test_paused_purchase_summary_only_no_holdout_or_raw_session_access():
    # The local aggregate is optional. Never fall back to the packet or individual answers.
    path = Path("benchmark_runs/codex-contract-amendments-01/ab-interim-audit.json")
    if not path.is_file():
        pytest.skip("local interim summary unavailable")
    audit = json.loads(path.read_text())
    assert set(audit["groups"]) == {"direct", "skillopt_off"}
    assert audit["references"].startswith("14 training and validation questions")
    sessions = audit["sessions"]
    calls = Counter()
    for tag, count in audit["training_dispatches"].items():
        _, purpose = literal_eval(tag)
        calls[purpose] += count
    assert (calls["development"], calls["validation"]) == (104, 54)
    assert sum(calls.values()) == sessions["completed"] == sessions["attempts"] == 170
    observed = 0
    for arm in audit["groups"].values():
        rows = arm["panels"]
        assert {row[1]: row[3] for row in rows[:2]} == {"development": 8, "validation": 6}
        assert rows[0][2] == rows[1][2] and not any(arm["raw_progress"])
        assert all(size == hits for _, _, _, size, hits in rows)
        observed += sum(row[3] for row in rows)
    # The direct lane reuses its seed in three later rounds. SkillOpt also
    # repeats the same text independently, so distinct hashes are not calls.
    direct = audit["groups"]["direct"]["panels"]
    seed = direct[0][2]
    cached = sum(n for _, part, body, n, _ in direct[2:] if part == "development" and body == seed)
    assert (observed, cached, sessions["shared_reuses"]) == (196, 24, 14)
    assert (
        observed - cached - sessions["shared_reuses"]
        == calls["development"] + calls["validation"]
        == 158
    )
    assert audit["claims"]["test_cases_opened"] == 0
    assert audit["claims"]["retained_repair_rate"] is None
    assert sessions["unused_reserve"] == sessions["reserved"] == 120
