"""Exercise the real-cycle gates without external services or access to credentials."""

import json

import httpx
import pytest

from packages.benchmark import minutes_cycle as cycle


def test_preview_and_cap(capsys, monkeypatch):
    monkeypatch.setattr(cycle, "run", lambda *args: pytest.fail("preview ran a job"))
    cycle.main([])
    data = json.loads(capsys.readouterr().out)
    assert data["external_requests"] == 0
    assert data["max_requests"] == sum(data["planned"].values()) == 37
    assert data["estimated_peak_cny"] < 1
    with pytest.raises(SystemExit):
        cycle.main(["--live", "--max-requests", "73", "--confirm-cost"])


def test_one_candidate_no_test_leakage(monkeypatch):
    original, sets = cycle.material()
    assert not sets["dev"].keys() & sets["holdout"].keys()
    upper = b"### Step 8: instructions\n## Command quick reference"
    monkeypatch.setattr(cycle, "UPPER_SHA", cycle.digest(upper))
    rows = {cid: {"passed": cid != "qa02", "answer": None} for cid in sets["dev"]}
    _, data = cycle.optimizer_input(original, sets["dev"], rows, upper)
    assert [r["id"] for r in json.loads(data)["failures"]] == ["qa02"]
    assert not any(task in data for task, _ in sets["holdout"].values())
    with pytest.raises(ValueError):
        cycle.optimizer_input(original, sets["holdout"], rows, upper)
    text, _ = cycle.candidate(
        original, json.dumps({"body": "依据原件复核成交状态。", "diagnosis": "test"})
    )
    assert text.split("---", 2)[:2] == original.split("---", 2)[:2]
    for body in ["---\nname: bad", "qa02", "curl https://example.com", "a" * 261]:
        with pytest.raises(ValueError):
            cycle.candidate(original, json.dumps({"body": body, "diagnosis": "bad"}))


def test_decision_and_wrong_numbers():
    ok = {"passed": True}
    err = {"passed": False}
    before = {"a": ok, "b": err}
    tie = cycle.compare(before, before)
    gain = cycle.compare(before, {"a": ok, "b": ok})
    loss = cycle.compare(before, {"a": err, "b": ok})
    assert cycle.promote(tie, gain)
    assert not cycle.promote(loss, gain)
    assert not cycle.promote(gain, tie)
    with pytest.raises(ValueError):
        cycle.compare(before, {"a": ok})
    key = {"status": "pending", "initial_price": 1000, "agreed_price": None}
    assert cycle.score(json.dumps({**key, "agreed_price": 0}), key)["invented_amounts"] == 1
    assert cycle.score("not JSON", key)["reason"] == "format_error"


def test_attempt_is_durable_and_resume_does_not_pay_twice(tmp_path):
    requests = []

    def serve(req):
        assert str(req.url) == cycle.ENDPOINT
        requests.append(req)
        if len(requests) > 1:
            raise httpx.ReadTimeout("unavailable")
        return httpx.Response(
            200,
            json={
                "model": cycle.MODEL,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "{}", "reasoning_content": "private"},
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 3},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        run = cycle.Budget(tmp_path, client)
        assert run.ask("dev-original-qa02", "s", "q") == "{}"
        assert "private" not in (tmp_path / "calls/dev-original-qa02.json").read_text()
        replay = cycle.Budget(tmp_path, client)
        assert replay.ask("dev-original-qa02", "s", "q") == "{}"
        with pytest.raises(ValueError):
            replay.ask("dev-original-qa02", "changed", "q")
        with pytest.raises(httpx.ReadTimeout):
            replay.ask("dev-original-qa07", "s", "q")
        with pytest.raises(RuntimeError):
            replay.ask("dev-original-qa13", "s", "q")
        with pytest.raises(FileExistsError):
            cycle.Budget(tmp_path, client).ask("dev-original-qa07", "s", "q")
    assert len(requests) == 2


def test_exhaustion_and_oversized_payload(tmp_path):
    budget = cycle.Budget(tmp_path, None)
    with pytest.raises(ValueError):
        budget.ask("job", "system", "x" * 3501)
    for index in range(cycle.CAP):
        (tmp_path / f"calls/{index}.attempt").touch()
    with pytest.raises(RuntimeError):
        budget.ask("job", "system", "small")
