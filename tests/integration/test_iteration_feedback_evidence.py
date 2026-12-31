"""Only the archived wire payload can establish what reached an editor request."""

import csv
import json
import socket
from collections import Counter

import pytest

from packages.benchmark.skillopt_refund import StopSearch
from scripts import iteration_selection as audit


@pytest.fixture(scope="module")
def report():
    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket.socket, "connect", lambda *_: pytest.fail("network during audit"))
        return audit.audit()


def test_reflections_merge_and_rewrite_have_distinct_sources(report):
    rounds = [r for r in report["feedback"] if r["arm"] == "official"]
    messages = [m for r in rounds for m in r["messages"]]
    assert Counter(m["reflection"] for m in messages if m["stage"] == "analyst") == {
        "failure": 30,
        "success": 16,
    }
    for stage, count in (("merge", 220), ("rewrite", 50)):
        inputs = [i for m in messages if m["stage"] == stage for i in m["instruction_inputs"]]
        assert len(inputs) == count
        assert all(i["matching_requests"] for i in inputs)
        assert any(len(i["matching_requests"]) > 1 for i in inputs)
    (skipped,) = [r for r in rounds if not r["stage_requests"]["rewrite"]]
    assert (skipped["cohort"], skipped["business"], skipped["round"]) == ("v3", "airing", 3)


def test_identifiers_summaries_and_bad_replies_do_not_become_complete_examples(report, tmp_path):
    calls = {
        m["request"]: m
        for r in report["feedback"]
        if (r["arm"], r["business"], r["cohort"]) == ("official", "rental", "matched")
        for m in r["messages"]
    }
    assert "D12" in calls[29]["examples"] and calls[29]["reflection"] == "failure"
    assert calls[31]["reflection"] == "success"
    assert calls[97]["response_issue"] == "invalid_json"
    assert {n for i in calls[100]["instruction_inputs"] for n in i["matching_requests"]} == {98, 99}
    assert calls[186]["examples"] == []
    assert "D12" in calls[186]["mentioned_ids"]
    assert calls[186]["history_fields"]["D12"] == [["处理", "排队"]]
    assert calls[183]["history_fields"] == {}
    dest = tmp_path / "export"
    audit.export(dest, report)
    with (dest / "feedback.tsv").open(encoding="utf-8-sig") as f:
        row = next(
            r
            for r in csv.DictReader(f, delimiter="\t")
            if r["cohort"] == "matched"
            and r["business"] == "rental"
            and r["arm"] == "official"
            and r["request"] == "186"
        )
    assert not row["full_questions"] and "D12" in row["mentioned_ids"]
    with (dest / "feedback.tsv").open(encoding="utf-8-sig") as f:
        exported = next(
            r for r in csv.DictReader(f, delimiter="\t") if r["reflection"] == "failure"
        )
    assert all(
        check["actual"] == "verified"
        for check in json.loads(exported["trajectory_checks"]).values()
    )


def test_archived_reflection_checks_each_trajectory_against_its_parent(report):
    total = 0
    for row in report["feedback"]:
        for message in row["messages"]:
            checks = message["trajectory_checks"]
            if message["stage"] != "analyst":
                assert checks is None
                continue
            assert sorted(checks) == message["examples"]
            for check in checks.values():
                assert check == {
                    "question": "verified",
                    "reference": "verified",
                    "actual": "verified",
                    "failure_reason": "verified"
                    if message["reflection"] == "failure"
                    else "not_applicable",
                }
                total += 1
    assert total == 256


def test_each_case_needs_its_own_evidence_and_exact_pre_edit_receipt():
    record = audit.receipts(audit.pool.SOURCE)
    run = record["results"]["rental"]["official"]
    task = record["plan"]["tasks"]["rental"]
    row = next(r for r in run["receipts"] if r["n"] == 29)
    prompt = row["editor_input"]["messages"][-1]
    # Move evidence into another trajectory. Neither a question elsewhere nor
    # the model's literal answer without its matching receipt is sufficient.
    blocks = prompt["content"].split("### Trajectory ")
    first = blocks[1]
    reference = first.split("#### Hidden Reference\n")[1].splitlines()[0]
    blocks[1] = (
        first.replace(reference, "")
        .replace("[user] ", "[lost] ")
        .replace("json_wrong", "json_other")
        .replace("[assistant] ", "[assistant] wrong ")
    )
    blocks[2] += "#### Hidden Reference\n" + reference + "\n"
    prompt["content"] = "### Trajectory ".join(blocks)
    row["request_sha256"] = audit.digest(row["editor_input"])
    next(r for r in run["receipts"] if r.get("case") == "D02")["system_sha"] = "other version"
    checks = audit.feedback("matched", "rental", task, "official", run)[0]["messages"][0][
        "trajectory_checks"
    ]
    assert checks["D11"] == {
        "question": "mismatch",
        "reference": "mismatch",
        "actual": "mismatch",
        "failure_reason": "mismatch",
    }
    assert checks["D02"]["actual"] == checks["D02"]["failure_reason"] == "unknown"


def test_instruction_text_elsewhere_is_not_proof_of_a_selected_edit():
    text = "## Current Skill\nUse reference\n## Previous Steps in This Epoch\nUse reference"
    assert audit.instruction_inputs("rewrite", text, {}) is None
    assert (
        audit.instruction_inputs(
            "rewrite", text + "\n## Selected Revise Suggestions (1 total)\n[bad", {}
        )
        is None
    )
    payload = text + '\n## Selected Revise Suggestions (1 total)\n[{"instruction":"Use reference"}]'
    assert audit.instruction_inputs("rewrite", payload, {}) == [
        {"sha": audit.digest("Use reference"), "matching_requests": []}
    ]
    assert audit.instruction_inputs("rewrite", "## Selected Revise Suggestions\n{}", {}) is None


def test_cannot_use_an_unverified_prior_proposal():
    record = audit.receipts(audit.pool.SOURCE)
    run = record["results"]["rental"]["official"]
    task = record["plan"]["tasks"]["rental"]
    # A trace can mention a proposal even when the archived response lacks its text.
    run["trace"]["attempts"][0]["calls"][0]["proposals"][0]["instruction"] = "not in the reply"
    with pytest.raises(StopSearch, match="proposal"):
        audit.feedback("matched", "rental", task, "official", run)
