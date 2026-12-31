"""No provider, existing jobs or live data used for this contract test."""

import json

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes import optimization
from apps.api.app.core.database import Base
from packages.benchmark import cash_receipts as bench
from packages.benchmark.cash_review import review


@pytest.mark.asyncio
async def test_cash_flow(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    p = bench.plan()
    initial = p["body"]["prompt_content"]
    answers = {q["question"]: q["expected_answer"] for q in p["body"]["test_cases"]}
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(optimization, "SessionLocal", factory)
    monkeypatch.setattr(bench, "SessionLocal", factory)
    monkeypatch.setattr(bench, "OUT", tmp_path)
    monkeypatch.setattr(bench, "ARCHIVE", tmp_path / "archive.json")

    retry = []

    async def offline(self, request):
        payload = json.loads(request.content)
        s, u = [m["content"] for m in payload["messages"]]
        if u in answers:
            text = answers[u] if s != initial or list(answers).index(u) % 2 else "{}"
        elif s == bench.EDIT:
            text = json.dumps({"prompt": "一次改写\n" + initial})
        elif "## Failed Trajectories" in u and not retry:
            retry.append(payload)
            text = '{"broken":'
        elif "## Failed Trajectories" in u:
            assert retry == [payload]
            text = json.dumps(
                {
                    "patch": {
                        "edits": [
                            {"op": "replace", "target": "业务处理顺序", "content": "业务处理规则"}
                        ]
                    }
                }
            )
        elif "## Successful Trajectories" in u:
            text = '{"patch":{"edits":[]}}'
        elif "update-size controller" in s:
            text = '{"learning_rate":1}'
        else:
            raise AssertionError(s[:40])
        return httpx.Response(
            200,
            json={
                "model": bench.MODEL,
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    await bench.conduct(p, "offline")
    data = json.loads(bench.ARCHIVE.read_text())
    assert data["frozen"]["first_accepted"] == data["frozen"]["final_retained"] != initial
    trace = data["report"]["candidate_comparison"]["search"]["attempts"]
    # The native gate completes all four planned steps. Three empty updates
    # still analyze two successful minibatches each, without a new proposal.
    assert [step["decision"] for step in trace] == ["accepted"] + ["skip_no_patches"] * 3
    for step in trace[1:]:
        assert [c["stage"] for c in step["calls"]] == ["analyst", "analyst"]
    assert len(data["receipts"]) == 32 + 1 + 3 + 32 + 33 + 96 + 3 * 2
    result = review(data)
    assert result["scores"]["original"] == [8, 8, 16]
    assert result["scores"]["once"] == result["scores"]["final_retained"] == [16, 16, 32]
    assert result["vs_original"]["final_retained"]["score_pass"]
    assert result["usage"]["skillopt"]["calls"] == 36 + 3 * 2
    engine.dispose()


def test_receipts_rescore_and_freeze():
    pytest.importorskip("skillopt")
    record = bench.load(bench.ARCHIVE)
    assert (
        bench.digest(record) == "3fbc32fb047575859ecef40da6a8593d06530ee0eec82307392a141940c29eed"
    )
    for key, text in record["frozen"].items():
        if key != "original":
            assert bench.ARCHIVE.with_name(f"cash-{key}.txt").read_text() == text
    results = review(record)
    assert results["scores"] == {
        "original": [10, 6, 15],
        "once": [8, 8, 16],
        "first_accepted": [14, 14, 22],
        "final_retained": [16, 15, 31],
    }
    assert results["calls"] == {"target": 288, "optimizer": 24}
    assert results["retried_receipts"] == [33]
    assert results["once_protection_error"]
    assert [s["retained"] for s in results["steps"]] == [115, 116, 116, 116]
    for key, count in (("vs_once", 15), ("vs_first", 9)):
        assert len(results[key]["fixed"]) == count
        assert not results[key]["lost"] and not results[key]["lost_checks"]
    final = results["vs_original"]["final_retained"]
    assert final["lost_checks"] == {"T14": ["/暂停催收"]} and not final["score_pass"]
    assert json.loads(record["report"]["summary"])["recommendation"] == "keep_baseline"
    assert record["cost_micro_cny_upper"] == 697654
    second = record["receipts"][71]["messages"][1]["content"]
    assert "(id=15)" in second and "(id=4)" in second
    assert second.count('Failure reason: json_wrong["暂停催收"]') == 2


def test_report_receipt_audit_is_bound_to_texts_and_report():
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import Mock

    from apps.api.app.api.routes import runs
    from packages.benchmark.cash_review import receipt_audit

    record = bench.load(bench.ARCHIVE)
    report = record["report"]
    audits = json.loads(Path(runs.__file__).with_name("receipt_audits.json").read_text())
    assert audits == receipt_audit(record)
    db = Mock()
    db.get.return_value = SimpleNamespace(
        run_config={"optimizer": {"engine": "skillopt"}},
        id=report["run_id"],
        task_id=1,
        start_artifact_version=SimpleNamespace(content=record["frozen"]["original"]),
    )
    winner = db.query.return_value.filter_by.return_value.first.return_value
    winner.artifact_version_id = 1
    winner.artifact_version.content = record["frozen"]["final_retained"]
    details = runs._delivery_details(db, report)
    audit = details["receipt_audit"]
    assert audit["lost_checks"] == {"T14": ["/暂停催收"]}
    assert (audit["fixed"], audit["regressed"]) == (16, 0)
    assert audit["first_correct"] == 22
    assert audit["vs_first"] == {"fixed": 9, "regressed": 0}
    assert {k: (v["calls"], v["micro_cny"]) for k, v in audit["costs"].items()} == {
        "site": (214, 543090), "once": (33, 53576), "extra": (64, 93108), "failed": (1, 7880),
    }
    assert "receipt_audit" not in runs._delivery_details(db, {**report, "summary": "{}"})
    assert "receipt_audit" not in runs._delivery_details(db, {**report, "stop_reason_detail": "other"})
    winner.artifact_version.content += "!"
    assert "receipt_audit" not in runs._delivery_details(db, report)
