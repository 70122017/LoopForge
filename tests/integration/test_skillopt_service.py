"""Audit the real after-sales run offline. No key, site database or network required."""

import json
from collections import Counter

import httpx
import pytest

from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_service import ARCHIVE, MODEL, ServiceMeter, plan
from packages.evaluation.graders import Grader
from tests.integration.test_web_skillopt import Models

pytest_plugins = ["tests.integration.test_web_skillopt"]
PLAN_HASH = "6aec26412b774a146c1cd1420d60e3b35e0cd922af3abcd102d3784338c9fe70"


def test_frozen_plan():
    p = plan()
    assert digest(p) == PLAN_HASH
    families = {}
    for case in p["body"]["test_cases"]:
        assert families.setdefault(case["family_id"], case["partition"]) == case["partition"]
        assert set(json.loads(case["expected_answer"])) == {"去向", "原因", "运费", "加急", "回访"}
    assert len(families) == 7


def test_receipts_and_grades(tmp_path):
    record = load(ARCHIVE)
    assert digest(record) == "4fee586442c123d5c04890f15762623529952cf82aa62e811a93bae7e683c1b2"
    assert record["plan"] == plan()
    receipts = record["receipts"]
    meter = ServiceMeter(tmp_path, record["plan"])
    report = record["report"]
    usage = report["resource_consumption"]
    counts = Counter(r["role"] for r in receipts)
    assert counts == {"target": usage["target_calls"], "optimizer": usage["optimizer_calls"]}
    assert sum(r["input"] + r["output"] for r in receipts) == usage["total_tokens"]
    assert sum(2 * r["input"] + 8 * r["output"] for r in receipts) == record["cost_micro_cny_upper"]
    # Count even the DNS failure and its full local reservation against the ceilings.
    assert len(receipts) + 1 <= meter.limit_calls
    assert record["cost_micro_cny_upper"] + 8740 <= meter.limit_micro_cny
    for i, r in enumerate(receipts, 1):
        assert r["n"] == i and r["model"] == MODEL
        temp, cap = record["plan"]["model_settings"][r["role"]]
        data = {
            "model": MODEL,
            "messages": r["messages"],
            "temperature": float(temp),
            "max_tokens": cap,
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
        }
        assert digest(data) == r["request_sha256"]
        meter.check_scope("service", r["role"], set(meter.questions), data)
    body = record["plan"]["body"]
    grader = Grader(**body["grader"])
    calls = iter(r for r in receipts if r["role"] == "target")
    texts = {None: body["prompt_content"], **{int(k): v for k, v in record["versions"].items()}}

    def grade_batch(key, split):
        scores = []
        fields = []
        for row in body["test_cases"]:
            if row["partition"] != split:
                continue
            r = next(calls)
            assert [m["content"] for m in r["messages"]] == [texts[key], row["question"]]
            scores.append(grader.grade(r["content"], row["expected_answer"])[0])
            fields.append(grader.passed_checks(r["content"], row["expected_answer"]))
        return scores, fields

    search = report["candidate_comparison"]["search"]
    observed = {}
    for batch in search["batches"]:
        scores, _ = grade_batch(batch["candidate_id"], batch["partition"])
        assert scores == batch["scores"]
        observed[batch["candidate_id"], batch["partition"]] = sum(scores)
    assert observed[None, "validation"] == 10
    retained = None
    analysis = [
        json.loads(r["messages"][1]["content"].split("\n\n", 1)[0])
        for r in receipts
        if r["role"] == "optimizer" and "## Failed Trajectories" in r["messages"][1]["content"]
    ]
    assert len(analysis) == len(search["attempts"])
    results = []
    for attempt in search["attempts"]:
        assert attempt["parent_candidate_id"] == retained
        assert analysis[attempt["round"] - 1]["previous_rejection"] == attempt.get(
            "feedback_received"
        )
        if attempt["decision"] == "accepted":
            assert attempt["upstream_action"] == "accept_new_best"
            retained = attempt["candidate_id"]
        results.append(
            (observed[attempt["candidate_id"], "validation"], observed[retained, "validation"])
        )
    assert results == [(10, 10), (11, 11), (14, 11), (10, 11)]
    assert analysis[3]["previous_rejection"]["counterexamples"][0]["case"] == "D1"
    summary = json.loads(report["summary"])
    if retained is not None:
        before, old = grade_batch(None, "locked_test")
        after, new = grade_batch(retained, "locked_test")
        assert sum(before) == sum(after) == 16
        assert old == new
        assert all(
            json.loads(a["content"]) == json.loads(b["content"])
            for a, b in zip(receipts[-48:-24], receipts[-24:], strict=True)
        )
        passed = sum(after) > sum(before) and all(a <= b for a, b in zip(old, new, strict=True))
        assert summary["locked_test_passed"] == passed
        assert report["recommended_candidate_id"] == (retained if passed else None)
    else:
        assert summary["locked_test_passed"] is None and not meter.locked
    assert next(calls, None) is None


def test_offline_website_replay(archived_site, monkeypatch):
    record = load(ARCHIVE)
    archive = record["report"]
    receipts = iter(record["receipts"])
    _, factory, _, execute = archived_site

    def replay(self, request):
        r = next(receipts)
        assert digest(json.loads(request.content)) == r["request_sha256"]
        return httpx.Response(
            200,
            json={
                "model": r["model"],
                "choices": [{"message": {"content": r["content"]}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": r["input"],
                    "completion_tokens": r["output"],
                    "prompt_cache_hit_tokens": r["cached"],
                },
            },
        )

    monkeypatch.setattr(Models, "__call__", replay)
    body = record["plan"]["body"]
    _, summary, report = execute(
        {**body, "optimizer": {**body["optimizer"], "skillopt_profile": "legacy"}}
    )
    assert next(receipts, None) is None
    for key in ("locked_test_passed", "recommendation"):
        assert summary[key] == json.loads(archive["summary"])[key]
    for key in ("stop_reason_detail", "recommended_content"):
        assert report[key] == archive[key]
    a, b = (r["candidate_comparison"]["search"] for r in (report, archive))
    for actual, original in zip(a["attempts"], b["attempts"], strict=True):
        for key in (
            "decision",
            "upstream_action",
            "edits",
            "edit_statuses",
            "lr_decision",
            "feedback_received",
        ):
            assert actual.get(key) == original.get(key)
    from apps.api.app.models import Candidate

    with factory() as db:
        assert [
            c.artifact_version.content for c in db.query(Candidate).order_by(Candidate.id)
        ] == list(record["versions"].values())


def test_official_service_continuation(monkeypatch):
    import asyncio

    from packages.benchmark import skillopt_service_continue as trial

    async def offline(*args, **kwargs):
        raise AssertionError("archive replay must never send a network request")

    pytest.importorskip("skillopt")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    trace, changed = asyncio.run(trial.audit())
    assert len(changed) == 21
    assert not set(changed).intersection({154, 156, 193, 195, 232, 234})
    assert trace["evidence_version"] == 1
    assert all(not a["pairs"] for a in trace["attempts"])
    dev = {b["candidate_id"]: b for b in trace["batches"] if b["partition"] == "train"}
    for batch in dev.values():
        for fact in batch["failures"]:
            i = int(fact["task_id"])
            assert fact["execution_id"] == batch["execution_ids"][i]
            assert fact["case_id"] == batch["case_ids"][i]
            assert not batch["scores"][i]
    assert [(f["task_id"], f["wrong_fields"]) for f in dev[3]["failures"]] == [
        ("0", ["加急"]),
        ("10", ["运费"]),
        ("11", ["运费"]),
    ]
    for step in trace["attempts"][3:5]:
        audit = step["history_audit"]
        assert not audit["missing_groups"]
        first, second = audit["patterns"]
        assert first["status"] == second["status"] == "count_mismatch"
        assert first["grader_key"] == 'json_wrong["加急"]' and "运费险" in first["pattern"]
        assert second["grader_key"] == 'json_wrong["运费"]' and "加急" in second["pattern"]
        assert (first["task_ids"], first["reported_count"]) == (["0"], 2)
        assert (second["task_ids"], second["reported_count"]) == (["10", "11"], 1)
    assert "history_audit" not in trace["attempts"][-1]
    assert [a["ranking"]["selected_indices"] for a in trace["attempts"][3:]] == [
        [2, 3],
        [2, 3],
        [3, 5],
    ]
    record = load(trial.ARCHIVE)
    rows = record["receipts"]
    assert trace["attempts"][-1]["ranking"]["details"] == json.loads(
        next(r["content"] for r in rows if r["n"] == 234)
    )
    assert rows[0]["n"] == 150 and len(rows) <= 126
    assert (
        sum(2 * r["input"] + 8 * r["output"] for r in rows) == record["new_micro_cny"] <= 1_000_000
    )
    assert {c["partition"] for c in record["plan"]["cases"]} == {"train", "validation"}
    old = load(ARCHIVE)
    result = record["result"]
    assert result["selected"] == 3 and result["stop"] == "max_rounds_reached"
    assert len(record["rounds"]) == 7 and len(rows) == 117
    assert (
        result["versions"]["3"]
        == trial.ARCHIVE.with_name("skillopt-service-official-third.txt").read_text()
    )
    for step, metrics in zip(result["trace"]["attempts"][3:], record["rounds"][4:], strict=True):
        assert step["parent_candidate_id"] == 3 and step["upstream_action"] == "reject"
        assert metrics["candidate"] == {"train": 14, "validation": 14}
        assert metrics["retained"] == {"train": 13, "validation": 14}
        assert metrics["versus_parent"]["train"]["fixed"] == ["D01"]
        assert any("运费险" in edit["content"] for edit in step["merged_edits"])
        assert [edit["source_type"] for edit in step["edits"]] == ["success", "success"]
    assert result["versions"]["3"] == old["versions"]["110"]
    assert result["trace"]["selection"] == "skillopt.evaluate_gate:hard"
    assert result["trace"]["attempts"][3]["parent_candidate_id"] == 3
    assert all("feedback_received" not in a for a in result["trace"]["attempts"][3:])
    assert rows[0]["request_sha256"] != old["receipts"][149]["request_sha256"]
    for r in rows:
        system, user = (m["content"] for m in r["messages"])
        if r["role"] == "optimizer":
            assert "score 0." not in user
            assert all(
                c["question"] not in user + system
                for c in old["plan"]["body"]["test_cases"]
                if c["partition"] != "train"
            )
        else:
            case = next(c for c in record["plan"]["cases"] if c["id"] == r["case"])
            assert case["question"] == user
