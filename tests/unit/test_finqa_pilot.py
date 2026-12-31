import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import finqa_pilot as pilot


def choice(value, expression="1/8"):
    content = json.dumps({"answer": value, "expression": expression})
    return {"finish_reason": "stop", "message": {"content": content}}


def test_frozen_selection_no_external_data_needed():
    assert pilot.digest(pilot.PICKS.read_bytes()) == pilot.PICKS_SHA
    cases = pilot.load(pilot.PICKS)
    assert len({p["id"].split("/page_")[0] for p in cases}) == 30
    assert Counter(min(p["steps"], 3) for p in cases) == {1: 10, 2: 10, 3: 10}
    assert all(pilot.arithmetic(p["formula"]).is_finite() for p in cases)


def test_reference_and_payload():
    pick = {"id": "private-id", "source": "table", "steps": 1, "formula": "1/8"}
    record = {
        "pre_text": [],
        "post_text": [],
        "table": [["x", "1"], ["y", "8"]],
        "id": "private-id",
        "table_retrieved": ["answer leaked"],
        "qa": {
            "question": "What fraction?",
            "gold_inds": {"table_1": "private evidence"},
            "program": "divide(1, 8)",
            "exe_ans": 0.125,
            "answer": "12.5%",
        },
    }
    assert pilot.verify(pick, record) == 0.125
    body = pilot.body(record)
    assert set(json.loads(body["messages"][1]["content"])) == {
        "pre_text",
        "post_text",
        "question",
        "table",
    }
    assert "private" not in str(body) and "leaked" not in str(body)
    for key, wrong in (("answer", "1.25%"), ("exe_ans", 0.121)):
        with pytest.raises(ValueError):
            pilot.verify(pick, {**record, "qa": {**record["qa"], key: wrong}})


def test_scoring_precision_and_expression_are_separate():
    row = pilot.score(choice(0.12505), 0.125)
    assert row["passed"] and not row["strict"]
    row = pilot.score(choice(12.5), 0.125)
    assert not row["passed"] and row["expression_passed"]
    for bad in ("1/0", "2**10", "3//2", "print(1)", "[1]", "0.125" * 150):
        row = pilot.score(choice(0.125, bad), 0.125)
        assert row["passed"] and row["expression_passed"] is None
    for bad in (True, float("nan"), "0.125", None):
        assert pilot.score(choice(bad), 0.125)["status"] == "format"


def test_pilot_never_retries_or_overwrites(tmp_path):
    calls = []

    def send(req):
        assert str(req.url) == pilot.ENDPOINT
        calls.append(req.content)
        if len(calls) == 1:
            raise httpx.ReadTimeout("private failure")
        return httpx.Response(
            200,
            json={
                "choices": [choice(0.125)],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    dest = tmp_path / "trial"
    jobs = [({"id": str(i), "expected": 0.125}, {"n": i}) for i in range(30)]
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        summary = pilot.run(client, jobs, dest)
        with pytest.raises(FileExistsError):
            pilot.run(client, jobs, dest)
    assert len(set(calls)) == len(calls) == 30
    assert summary["scored"] == summary["passed"] == 29
    assert (
        summary["missing_usage"] == 1
        and "private failure" not in (dest / "results.jsonl").read_text()
    )


def test_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(pilot, "credentials", lambda: pytest.fail("preview read credentials"))
    monkeypatch.setattr(pilot, "prepare", list)
    assert pilot.main([]) == 0
    with pytest.raises(SystemExit):
        pilot.main(["--live", "--max-requests", "30"])


def test_offline_replay_and_wrong_pairing(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "credentials", lambda: pytest.fail("replay read credentials"))
    monkeypatch.setattr(pilot, "TRAIN", tmp_path / "missing.json")
    assert pilot.main(["--replay"]) == 0
    summary = pilot.replay(pilot.ARCHIVE)
    assert summary["passed"] == 28 and summary["expression_passed"] == 29
    assert summary["misses"] == [19, 29]
    assert summary["strict_misses"] == [12, 13, 19, 25, 29]
    data = pilot.load(pilot.ARCHIVE)
    data["results"].reverse()
    path = tmp_path / "reordered.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        pilot.replay(path)
