"""The claims experiment can be verified without a network, local model or API key."""

import json

import httpx
import pytest

from packages.benchmark import skillopt_claims_deepseek as trial
from packages.benchmark.materials import canonical, digest, load


def test_deepseek_claims_plan_and_validation_guard(tmp_path):
    plan = trial.protocol()
    assert digest(plan) == "7406791276992bfacde272026eaf5711c3edef168ac2d63e33ecd1943f2dea71"
    assert not plan["acceptance"]
    assert "original_run" not in plan and "analyst_format" not in plan
    audit = trial.ClaimsMeter(tmp_path, plan, replay=[])
    assert audit.limit_calls == 114 and audit.limit_micro_cny == 500_000
    payload = {
        "messages": [
            {"role": "system", "content": "review"},
            {
                "role": "user",
                "content": canonical(plan["protected"]) + plan["cases"][12]["question"],
            },
        ],
        "temperature": 0.7,
        "max_tokens": 2304,
        "response_format": {"type": "json_object"},
    }
    with pytest.raises(trial.StopSearch, match="out-of-scope"):
        audit.check_scope("claims", "optimizer", set(), payload)


@pytest.mark.asyncio
async def test_only_deepseek_no_cached_answers(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    plan = trial.protocol()
    refs = {c["question"]: c["expected_answer"] for c in plan["cases"]}
    refs[plan["cases"][0]["question"]] = plan["cases"][1]["expected_answer"]
    calls = []

    async def simulate(self, request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash" and body["thinking"]["type"] == "disabled"
        system, user = [m["content"] for m in body["messages"]]
        if user in refs:
            assert system == plan["seed"]
            content = refs[user]
        else:
            for c in plan["cases"][12:]:
                assert c["question"] not in user and c["question"] not in system
                assert c["expected_answer"] not in user and c["expected_answer"] not in system
            content = '{"patch":{"reasoning":"insufficient","edits":[]}}'
        calls.append(user)
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    record = await trial.conduct(tmp_path, key="offline")
    assert record["rounds"][0]["usage"]["calls"] == 24
    assert record["rounds"][1]["decision"] == "skip_no_patches"
    assert record["peak_uncached_micro_cny"] == 520 * len(calls)
    assert await trial.review(record) == record["rounds"]
    assert len(calls) == len(record["receipts"])


def test_only_an_unclosed_outer_object_can_be_completed():
    assert trial.close_outer_object('{"patch":{"edits":[]}') == {"patch": {"edits": []}}
    for text in ('{"a":1}', '{"a":"cut off', '{"a":1,"a":2', '{"a":{"b":1', '["a"', '{"a":1,'):
        assert trial.close_outer_object(text) is None


@pytest.mark.asyncio
async def test_replay_verifies_original_and_resumed_requests_offline(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    first = load(trial.ARCHIVE)
    run = load(trial.RESUMED)
    assert digest(first) == trial.FIRST_RUN
    assert digest(run) == "396b4060a3cda2e6faf162ccd56332c94f9050bdbe1c9b7c3c35f2d06ff148c3"
    assert first["receipts"] == run["receipts"][:53]
    assert first["rounds"][2]["decision"] == "invalid_response"
    assert run["recovered_optimizer_calls"] == [53]
    raw = first["receipts"][-1]
    assert raw["role"] == "optimizer" and raw["round"] == 2
    proposal = json.loads(raw["content"] + "}")["patch"]["edits"][0]
    applied = run["result"]["trace"]["attempts"][1]["edits"][0]
    assert all(proposal[k] == applied[k] for k in ("op", "target", "content"))
    for record in (first, run):
        assert await trial.review(record) == record["rounds"]


def test_score_all_deepseek_outputs_and_verify_inheritance():
    run = load(trial.RESUMED)
    receipts = run["receipts"]
    assert {r["model"] for r in receipts} == {"deepseek-flash"}
    assert len(receipts) == 80 and sum(r["role"] == "optimizer" for r in receipts) == 8
    assert sum(r["input"] + r["output"] for r in receipts) == 48552
    assert (
        sum(2 * r["input"] + 8 * r["output"] for r in receipts)
        == run["peak_uncached_micro_cny"]
        == 124818
    )
    assert sum(r["elapsed_ms"] for r in receipts) == 52286
    assert not trial.UNSAFE.search(canonical(run))
    raw = {
        (r["round"], r["case"]): json.loads(r["content"]) for r in receipts if r["role"] == "target"
    }
    assert len(raw) == 72
    failed = []
    for step in range(3):
        misses = set()
        for case in run["plan"]["cases"]:
            ident = case["id"]
            answer = raw[step, ident]
            expected = json.loads(case["expected_answer"])
            assert set(answer) == set(expected)
            for field in expected:
                if canonical(answer[field]) != canonical(expected[field]):
                    misses.add(ident)
                    if step:
                        assert canonical(raw[step - 1, ident][field]) != canonical(expected[field])
        failed.append(misses)
    assert failed[0] - failed[1] == {"D1", "D3", "D5", "D7", "V1", "V3", "V7", "V9"}
    assert failed[1] - failed[2] == {"D9", "D11", "V5", "V8"}
    assert failed[2] == {"V11"}
    result = run["result"]
    first, second, stop = result["trace"]["attempts"]
    assert first["decision"] == second["decision"] == "accepted"
    assert second["parent_candidate_id"] == first["candidate_id"] == 1
    assert stop["parent_candidate_id"] == result["selected"] == 2
    assert not stop["calls"] and result["stop"] == "no_supported_prompt_change"
    assert len(first["edits"]) == 2 and len(second["edits"]) == 1
    text = run["plan"]["seed"]
    for step in (first, second):
        for edit in step["edits"]:
            assert edit["op"] == "replace" and text.count(edit["target"]) == 1
            text = text.replace(edit["target"], edit["content"], 1)
        index = str(step["candidate_id"])
        artifact = trial.ARCHIVE.with_name(f"skillopt-claims-deepseek-round{index}.txt")
        assert text == result["versions"][index] == artifact.read_text(encoding="utf-8")
        assert all(fragment in text for fragment in run["plan"]["protected"])
        assert text.partition("## 输出格式")[2] == run["plan"]["seed"].partition("## 输出格式")[2]


@pytest.mark.parametrize("choice", [3, 9, 0, None])
@pytest.mark.asyncio
async def test_autonomous_controller_determines_step_size(tmp_path, monkeypatch, choice):
    pytest.importorskip("skillopt")
    plan = trial.protocol(autonomous=True)
    assert plan["limits"]["max_rounds"] == 2
    assert not plan["acceptance"] and "resume_from" not in plan
    refs = {c["question"]: c["expected_answer"] for c in plan["cases"]}
    # Two minibatches can supply more than four merged edits. The official
    # controller clamps a request of nine to the available six, not to four.
    size = 6 if choice == 9 else 3
    edits = [{"op": "append", "content": f"## Rule {i}\nExample {i}"} for i in range(size)]
    proposals = iter((edits[:3], edits[-3:]))
    seen = []

    async def simulate(self, request):
        body = json.loads(request.content)
        system, user = [m["content"] for m in body["messages"]]
        assert body["model"] == "deepseek-flash"
        if user in refs:
            # All baseline examples fail. A correct control cannot be mandatory.
            if system == plan["seed"]:
                reply = {}
            else:
                assert all(edit["content"] in system for edit in edits)
                reply = json.loads(refs[user])
        else:
            assert "LoopForge review contract" not in system
            assert not any(c["question"] in user for c in plan["cases"][12:])
            if "Failed Trajectories" in user:
                assert "Produce at most L=4" in user
                reply = {"patch": {"edits": next(proposals)}}
            elif "Successful Trajectories" in user:
                reply = {"patch": {"edits": []}}
            elif "Patches to merge" in user:
                reply = {"edits": edits}
            else:
                assert (
                    "update-size controller" in system and f"proposed_update_items={size}" in user
                )
                assert "budget=" not in user and "previous_rejection" not in user
                seen.append(choice)
                reply = {"learning_rate": choice, "reasoning": "evidence"}
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "deepseek-flash",
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [{"message": {"content": canonical(reply)}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    record = await trial.conduct(tmp_path, key="offline", autonomous=True)
    assert seen == [choice]
    step = record["result"]["trace"]["attempts"][0]
    assert step["lr_decision"]["available_update_items"] == size
    assert step["lr_decision"]["learning_rate"] == min(choice or 0, size)
    assert step["lr_decision"]["clamped"] == (choice == 9)
    assert step["lr_decision"]["fallback"] == (choice is None)
    assert (
        step["decision"]
        == {3: "accepted", 9: "accepted", 0: "autonomous_zero", None: "invalid_response"}[choice]
    )
    assert sum(row["role"] == "target" for row in record["receipts"]) == (48 if choice else 24)
    assert await trial.review(record) == record["rounds"]


@pytest.mark.asyncio
async def test_real_autonomous_rounds_preserve_official_decision_and_parent(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    record = load(trial.AUTONOMOUS)
    assert record["plan"] == trial.protocol(autonomous=True)
    assert (
        digest(record["plan"]) == "5736df7c163b862087281ab59a234cb185b619ec2e9d3389bb46cfbc1d8efd1b"
    )
    rows = await trial.review(record)
    assert [row["retained"]["validation"] for row in rows] == [5, 11, 11]
    trace = record["result"]["trace"]
    assert trace["review_protocol"] == "autonomous_patch_v2"
    first, second = trace["attempts"]
    assert first["upstream_action"] == "accept_new_best"
    assert second["upstream_action"] == "reject" and second["decision"] == "insufficient_gain"
    assert second["parent_candidate_id"] == first["candidate_id"] == record["result"]["selected"]
    assert trace["upstream"]["best"] == 1
    assert not second["pairs"] and not second["development"]["remaining"]
    calls = record["receipts"]
    assert len(calls) == 80 and all(r["model"] == "deepseek-flash" for r in calls)
    assert sum(r["input"] * 2 + r["output"] * 8 for r in calls) == 127710
    for step in (first, second):
        lr = step["lr_decision"]
        assert lr["learning_rate"] == lr["available_update_items"] == len(step["edits"]) == 4
        assert not lr["clamped"] and not lr["fallback"]
        assert all(s.startswith("applied_") for s in step["edit_statuses"])
        stages = [c["stage"] for c in step["calls"]]
        assert stages == ["analyst", "analyst", "merge", "lr_autonomous"]
        raw = [r for r in calls if r["role"] == "optimizer" and r["round"] == step["round"]]
        assert json.loads(raw[-1]["content"])["learning_rate"] == lr["learning_rate"]
        assert not any("diagnosis" in e for e in step["edits"])
    for step in range(3):
        answers = {
            r["case"]: r["content"] for r in calls if r["role"] == "target" and r["round"] == step
        }
        assert len(answers) == 24
        wrong = {
            c["id"]
            for c in record["plan"]["cases"]
            if canonical(json.loads(answers[c["id"]])) != c["expected_answer"]
        }
        assert wrong == (
            {"V11"}
            if step
            else {"D1", "D3", "D5", "D7", "D9", "D11", "V1", "V3", "V5", "V7", "V8", "V9", "V11"}
        )
