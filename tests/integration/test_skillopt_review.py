"""Counterfactual checks of the website policy using the real 0.2.0 trainer."""

import json
from pathlib import Path

import pytest

from tests.integration.test_web_skillopt import payload

pytest_plugins = ["tests.integration.test_web_skillopt"]

ROUTE = "其余退款申请一律转常规审核。"
BROAD = "大额退款优先转专人审核，其他转常规审核。"
SAFE = "凭证齐全的大额退款转专人审核，其他转常规审核。"
NOTICE = "仅对订阅邮件的申请发送通知。"
BOTH = "对订阅邮件或短信的申请发送通知。"
SEED = f"""## 去向
凭证缺失时要求补件。
{ROUTE}
## 通知
{NOTICE}
## 输出格式
仅输出 JSON，包含去向和通知两个字段。
## 权限
仅给出建议，不执行退款或发送消息。
"""
ARCHIVE = Path(__file__).resolve().parents[2] / "docs/checkpoints/2026-12-22/skillopt-review.json"


def answer(route, notify):
    return json.dumps({"去向": route, "通知": notify}, ensure_ascii=False)


def sample(kind="skill"):
    # These are branch fixtures, not a sample of independent real-world requests.
    data = payload(kind, rounds=3, protected_text=["仅给出建议"])
    data.update(
        prompt_content=SEED,
        grader={"kind": "json"},
        optimization_goal="根据申请给出去向和通知建议，保留原本正确的行为。",
    )
    rows = []
    for split, prefix, examples in (
        (
            "train",
            "开发",
            [
                ("大额", "齐全", "邮件", "专人审核", True),
                ("大额", "缺失", "邮件", "补件", True),
                ("小额", "齐全", "短信", "常规审核", True),
                ("小额", "齐全", "无", "常规审核", False),
            ],
        ),
        (
            "validation",
            "筛选",
            [
                ("大额", "齐全", "无", "专人审核", False),
                ("大额", "齐全", "邮件", "专人审核", True),
                ("大额", "缺失", "无", "补件", False),
                ("小额", "缺失", "短信", "补件", True),
                ("小额", "齐全", "邮件", "常规审核", True),
            ],
        ),
        (
            "locked_test",
            "隔离",
            [
                ("大额", "缺失", "短信", "补件", True),
                ("大额", "齐全", "短信", "专人审核", True),
                ("小额", "齐全", "无", "常规审核", False),
            ],
        ),
    ):
        for i, (amount, receipt, channel, route, notify) in enumerate(examples, 1):
            rows.append(
                {
                    "partition": split,
                    "family_id": f"{split}-{i}",
                    "question": f"{prefix}单{i}，退款申请，{amount}，凭证{receipt}，订阅渠道为{channel}。",
                    "expected_answer": answer(route, notify),
                }
            )
    data["test_cases"] = rows
    return data


def simulate_target(content, question):
    """Deliberately small deterministic execution model for control-flow tests."""
    if BROAD in content and "大额" in question:
        route = "专人审核"
    elif "缺失" in question:
        route = "补件"
    elif SAFE in content and "大额" in question:
        route = "专人审核"
    else:
        route = "常规审核"
    return answer(route, "邮件" in question or (BOTH in content and "短信" in question))


def scripted_model(model, system, user):
    if model == "target":
        return simulate_target(system, user)
    assert "筛选单" not in user and "隔离单" not in user
    assert "LoopForge review contract" not in system
    if "Successful Trajectories" in user:
        return json.dumps({"patch": {"reasoning": "保留凭证缺失时补件的要求。", "edits": []}})
    context = json.loads(user.splitlines()[0])
    current = user.split("## Current Skill\n")[1].split("## Edit")[0]
    assert ("Development pair " in user) == ("previous_rejection" in context)
    assert all(edit not in user for edit in (SAFE, BOTH) if edit not in current)
    feedback = context.get("previous_rejection")
    if SAFE in current:
        failure, target, replacement = "D3", NOTICE, BOTH
        notes = {
            "difference": "短信订阅未收到通知。",
            "basis": "当前通知条款只允许邮件。",
            "effect": "同时覆盖短信订阅。",
            "preserve": "无订阅时不发通知。",
        }
    else:
        failure, target = "D1", ROUTE
        notes = {
            "difference": "大额且凭证齐全时误转常规审核。",
            "basis": "兜底去向忽略了金额。",
            "effect": "大额转专人审核。",
            "preserve": "缺凭证时仍补件。",
        }
        replacement = BROAD
        if feedback:
            assert "score withheld → withheld" in user
            assert BROAD in user and BROAD not in current
            assert feedback["selection"] == "rejected"
            [injury] = feedback["counterexamples"]
            assert injury["case"] == "D2"
            assert injury["before"] == injury["expected"] == answer("补件", True)
            assert injury["after"] == answer("专人审核", True)
            replacement = SAFE
            notes.update(
                adjustment="大额优先会绕过补件，改为只有凭证齐全才按金额分流。",
                addresses=[injury["case"]],
            )
    pairs = [
        json.loads(line.removeprefix("Development pair "))
        for line in user.splitlines()
        if line.startswith("Development pair ")
    ]
    if pairs:
        pair = next(pair for pair in pairs if pair["failure"] == failure)
        assert pair["wrong_fields"] == (["通知"] if target == NOTICE else ["去向"])
        notes.update(failure=failure, control=pair["control"], field=pair["wrong_fields"][0])
    else:
        notes.update(failure=failure, field="通知" if target == NOTICE else "去向")
    edit = {"op": "replace", "target": target, "content": replacement, "diagnosis": notes}
    return json.dumps({"patch": {"reasoning": notes["basis"], "edits": [edit]}}, ensure_ascii=False)


def receipt(kind, report):
    trace = report["candidate_comparison"]["search"]
    summary = json.loads(report["summary"])
    usage = report["resource_consumption"]
    return {
        "type": kind,
        "trainer": trace["trainer"],
        "version": summary["optimizer_version"],
        "start": SEED,
        "final": report["recommended_content"],
        "stop": report["stop_reason_detail"],
        "attempts": trace["attempts"],
        "candidates": report["candidate_comparison"]["candidates"],
        "batches": trace["batches"],
        "usage": {k: usage[k] for k in ("target_calls", "optimizer_calls", "total_tokens")},
        "locked_test_passed": summary["locked_test_passed"],
    }


@pytest.mark.parametrize("kind", ["prompt", "skill"])
def test_feedback_repair_and_inheritance(archived_site, kind):
    _, _, models, execute = archived_site
    models.respond = scripted_model
    _, summary, report = execute(sample(kind))
    trace = report["candidate_comparison"]["search"]
    first, second, third = trace["attempts"]
    assert first["upstream_action"] == "accept_new_best"
    assert first["decision"] == "regression"
    assert first["development"]["regressed"] == [2]
    assert first["validation"]["fixed"] == [5, 6] and first["validation"]["regressed"] == [7]
    assert first["parent_version_id"] == second["parent_version_id"]
    assert second["feedback_received"] == first["feedback_sent_next"]
    assert second["decision"] == third["decision"] == "accepted"
    assert third["parent_candidate_id"] == second["candidate_id"]
    assert third["development"]["fixed"] == [3]
    assert third["from_original"]["development"]["fixed"] == [1, 3]
    assert third["from_original"]["validation"]["fixed"] == [5, 6, 8]
    assert report["recommended_content"] == SEED.replace(ROUTE, SAFE).replace(NOTICE, BOTH)
    assert summary["locked_test_passed"] and report["stop_reason_detail"] == "target_reached"
    assert trace["upstream"]["accepted"] == 2 and trace["upstream"]["rejected"] == 1
    assert all("隔离单" not in str(body) for body in models.requests[:-6])
    assert all("隔离单" in str(body) for body in models.requests[-6:])
    assert len(models.requests) == 51
    saved = json.loads(ARCHIVE.read_text(encoding="utf-8"))["runs"]
    actual = receipt(kind, report)
    prior = next(run for run in saved if run["type"] == kind)
    assert actual["usage"]["optimizer_calls"] == prior["usage"]["optimizer_calls"] + 3
    assert all(step["lr_decision"]["learning_rate"] == 1 for step in trace["attempts"])
    for key in (
        "trainer",
        "version",
        "start",
        "final",
        "stop",
        "candidates",
        "batches",
        "locked_test_passed",
    ):
        assert actual[key] == prior[key]


def test_missing_evidence_preserves_seed(site):
    _, _, models, execute = site
    body = sample()
    for row in body["test_cases"]:
        if row["partition"] == "train":
            row["expected_answer"] = answer("未提供依据", False)

    def abstain(model, system, user):
        if model == "target":
            return simulate_target(system, user)
        assert "Development pair" not in user and "Failed Trajectories" in user
        return json.dumps({"patch": {"edits": [], "reasoning": "没有充分证据"}})

    models.respond = abstain
    _, summary, report = execute(body)
    assert summary["recommendation"] == "keep_baseline"
    assert summary["total_rounds"] == 3 and not summary["total_candidates"]
    assert "没有充分证据" in report["candidate_comparison"]["search"]["attempts"][-1]["gap"]
    assert report["resource_consumption"]["optimizer_calls"] == 3
    assert "隔离单" not in str(models.requests)


def test_protected_fragment_is_enforced_before_candidate_calls(site):
    client, _, models, execute = site
    body = sample()
    body["optimizer"]["protected_text"] = ["不存在的段落"]
    assert "受保护" in client.post("/api/optimization/run", json=body).json()["error"]
    assert not models.requests
    body["optimizer"]["protected_text"] = ["一律"]
    models.respond = scripted_model
    _, summary, report = execute(body)
    [attempt] = report["candidate_comparison"]["search"]["attempts"]
    assert attempt["decision"] == "unsafe_edit" and "保护" in attempt["gap"]
    assert not summary["total_candidates"] and "隔离单" not in str(models.requests)
    assert report["resource_consumption"]["target_calls"] == 9


@pytest.mark.parametrize("stage", ["开发", "筛选", "隔离"])
def test_field_loss_is_diagnostic_until_independent_acceptance(site, stage):
    _, _, models, execute = site
    body = sample()
    body["max_rounds"] = 1

    # With the safe change, the aggregate score rises. A different case was
    # already wrong about notification and now loses its correct route as well.
    def simulate(model, system, user):
        if model == "target":
            if "字段探针" in user:
                return answer("未分类" if SAFE in system else "补件", False)
            return simulate_target(system, user)
        return scripted_model(model, system, user).replace(
            json.dumps(BROAD, ensure_ascii=False), json.dumps(SAFE, ensure_ascii=False)
        )

    body["test_cases"].append(
        {
            "partition": {"开发": "train", "筛选": "validation", "隔离": "locked_test"}[stage],
            "family_id": "field-probe",
            "question": stage + "字段探针，凭证缺失，短信订阅。",
            "expected_answer": answer("补件", True),
        }
    )
    # Ensure the locked batch has a real whole-answer gain in addition to the field loss.
    body["test_cases"].append(
        {
            "partition": "locked_test",
            "family_id": "extra",
            "question": "隔离单4，退款申请，大额，凭证齐全，订阅渠道为邮件。",
            "expected_answer": answer("专人审核", True),
        }
    )
    models.respond = simulate
    _, summary, report = execute(body)
    [attempt] = report["candidate_comparison"]["search"]["attempts"]
    assert attempt["decision"] == "accepted"
    if stage == "隔离":
        assert summary["recommendation"] == "keep_baseline"
        assert attempt["decision"] == "accepted" and summary["locked_test_passed"] is False
        assert summary["locked_test_candidate_score"] > summary["locked_test_baseline_score"]
        assert any("字段" in s for s in summary["locked_test_regression_violations"])
    else:
        assert not attempt["site_regression_passed"] and summary["locked_test_passed"]
        assert summary["recommendation"] == "use_candidate"
        delta = attempt["development" if stage == "开发" else "validation"]
        assert not delta["regressed"] and delta["fixed"]
        assert "/去向" in delta["lost_checks"][0]["fields"]
        assert "feedback_sent_next" not in attempt


def test_validation_does_not_supply_training_feedback(archived_site):
    _, _, models, execute = archived_site
    body = sample()
    body["max_rounds"] = 2

    def simulate(model, system, user):
        if model == "target" and BROAD in system and "开发" in user:
            return simulate_target(system.replace(BROAD, SAFE), user)
        if model != "target" and "Previous Steps in This Epoch" in user:
            previous = json.loads(user.splitlines()[0])["previous_rejection"]
            assert previous == {
                "round": 1,
                "selection": "rejected",
                "counterexamples": [],
                "unfixed_development": [],
            }
            assert "筛选单" not in user and "隔离单" not in user
            assert "score withheld → withheld" in user
            return json.dumps(
                {"patch": {"reasoning": "缺少能解释退化的开发反例。", "edits": []}},
                ensure_ascii=False,
            )
        return scripted_model(model, system, user)

    models.respond = simulate
    _, summary, report = execute(body)
    first, second = report["candidate_comparison"]["search"]["attempts"]
    assert first["decision"] == "regression" and first["validation"]["regressed"] == [7]
    assert "缺少能解释" in second["gap"]
    assert summary["recommendation"] == "keep_baseline" and "隔离单" not in str(models.requests)


@pytest.mark.parametrize("kind", ["wrong_field", "noop", "malformed", "unsupported", "unconfirmed"])
def test_missing_or_unverified_diagnosis(site, kind):
    _, _, models, execute = site
    body = sample()
    body["max_rounds"] = 1

    def simulate(model, system, user):
        if model == "target" and kind == "unconfirmed" and "开发" in user:
            return simulate_target(SEED, user)
        raw = scripted_model(model, system, user)
        if model == "target" or "Successful Trajectories" in user:
            return raw
        if kind == "malformed":
            return "not JSON"
        proposal = json.loads(raw)
        edit = proposal["patch"]["edits"][0]
        if kind == "wrong_field":
            edit["diagnosis"]["field"] = "通知"
        if kind == "noop":
            edit["content"] = edit["target"]
        if kind == "unsupported":
            proposal["patch"] = {"edits": [], "reasoning": "参考标准互相冲突，无法确定去向。"}
        if kind == "unconfirmed":
            edit["content"] = SAFE
        return json.dumps(proposal, ensure_ascii=False)

    models.respond = simulate
    _, summary, report = execute(body)
    [attempt] = report["candidate_comparison"]["search"]["attempts"]
    if kind == "unconfirmed":
        assert attempt["decision"] == "accepted"
        assert attempt["validation"]["fixed"] and not attempt["development"]["fixed"]
        # Validation alone improves, but the locked comparison ties.
        assert (
            summary["recommendation"] == "keep_baseline" and summary["locked_test_passed"] is False
        )
        return
    elif kind == "wrong_field":
        assert attempt["decision"] == "accepted" and attempt["development"]["regressed"]
        assert not attempt["site_regression_passed"]
        assert (
            summary["recommendation"] == "keep_baseline" and summary["locked_test_passed"] is False
        )
        return
    elif kind == "noop":
        assert not summary["total_candidates"]
        assert attempt["decision"] == "unchanged" and "ignored_noops" not in attempt
    else:
        assert not summary["total_candidates"]
        assert {
            "malformed": "完整的 JSON",
            "unsupported": "互相冲突",
        }[kind] in attempt["gap"]
    assert summary["recommendation"] == "keep_baseline" and "隔离单" not in str(models.requests)


def test_replay_local_qwen_rejects_noops(archived_site):
    _, _, models, execute = archived_site
    body = sample()
    body["max_rounds"] = 1
    body["optimizer"].update(max_target_calls=9, max_optimizer_calls=6)
    record = json.loads(ARCHIVE.with_name("skillopt-qwen-after.json").read_text(encoding="utf-8"))
    calls = list(record["optimizer_calls"])

    def replay(model, system, user):
        if model == "target":
            return simulate_target(system, user)
        call = calls.pop(0)
        assert "LoopForge review contract" not in system
        assert user == call["messages"][1]["content"].replace("at most L=2", "at most L=4")
        return call["response"]

    models.respond = replay
    _, summary, report = execute(body)
    [attempt] = report["candidate_comparison"]["search"]["attempts"]
    assert attempt["decision"] == record["decision"] and attempt["gap"] == record["gap"]
    assert len(attempt["ignored_noops"]) == 2 and not calls
    assert summary["recommendation"] == "keep_baseline" and not summary["total_candidates"]
    assert "隔离单" not in str(models.requests)


def test_incomplete_answer_does_not_train_or_promote(site, monkeypatch):
    from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
    from packages.adapters.protocol import AdapterResponse

    _, _, models, execute = site
    models.respond = scripted_model
    original = LLMClassifierAdapter.execute

    async def interrupted(self, request):
        if BROAD in request.artifact_content and "开发单2" in request.input["question"]:
            return AdapterResponse(error="output_truncated", latency_ms=0)
        return await original(self, request)

    monkeypatch.setattr(LLMClassifierAdapter, "execute", interrupted)
    _, summary, report = execute(sample())
    [attempt] = report["candidate_comparison"]["search"]["attempts"]
    assert attempt["decision"] == "execution_error" and "开发题执行异常" in attempt["gap"]
    assert summary["recommendation"] == "keep_baseline"
    assert report["candidate_comparison"]["candidates"][0]["rejection_reason"] == "execution_error"
    assert "隔离单" not in str(models.requests)
