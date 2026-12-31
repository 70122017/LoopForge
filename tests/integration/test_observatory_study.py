"""Offline regression checks for the DeepSeek study. Do not read provider credentials."""

import socket

import httpx
import pytest

from packages.evaluation.skill_bundle import Bundle, encode, lines
from scripts import observatory_execution as sandbox
from scripts import observatory_study as study
from tests.observatory_samples import observatory_samples as observatory_samples  # noqa: PLC0414


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected online access")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(study, "credential", blocked)
    monkeypatch.setattr(sandbox, "credential", blocked)


@pytest.mark.parametrize(
    "finish", ["max_tokens", "content_filter", "error", "tool_calls", "cancelled"]
)
def test_gepa_editor_rejects_interrupted_text_after_metering(tmp_path, finish):
    provider = study.Provider(tmp_path, "fake-token")
    transport = study.Transport(tmp_path, "prompt", study.LANE, provider, None)
    data = {
        "id": "offline",
        "model": study.gw.MODEL,
        "choices": [{"finish_reason": finish, "message": {"content": "```\nnew\n```"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }
    with provider.client:
        provider.client.post = lambda *a, **kw: httpx.Response(200, json=data)
        with pytest.raises(ValueError):
            transport.edit(1, "gepa", "revise", "old")
    assert not transport.answers.exists()
    assert transport.ledger.count == 1 and not transport.ledger.pending
    assert transport.ledger.used == study.gw.PRICE.cost(5, 2)


def test_gepa_obeys_injected_provider_and_preserves_agent_tool_calls(tmp_path, monkeypatch):
    data = {
        "id": "offline",
        "model": study.gw.MODEL,
        "choices": [{"finish_reason": "tool_calls", "message": {"content": "partial"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }
    provider = study.Provider(tmp_path, "fake-token")
    transport = study.Transport(tmp_path, "prompt", study.LANE, provider, None)
    with provider.client:
        provider.client.post = lambda *a, **kw: httpx.Response(200, json=data)
        assert provider({"model": study.gw.MODEL}) == data  # Agent gateway
        monkeypatch.setattr(
            study.Provider,
            "__call__",
            lambda self, payload: dict(data, choices=[{"message": {"content": "mock"}}]),
        )
        assert transport.edit(1, "gepa", "revise", "old") == "mock"


def test_new_inputs_and_budget():
    plan = study.protocol()
    assert plan["max_external_requests"] == 3000
    assert plan["max_micro_cny"] == 22_000_000
    assert plan["previous"]["settled"] == 18
    assert plan["previous"]["settled_micro"] == 10692
    assert plan["previous"]["reserved_or_spent_micro"] == 1521588
    assert plan["previous"]["requests"] == 57
    assert len(set(plan["families"])) == 15
    assert plan["agent_cases"] == 8
    assert plan["partitions"] == {"train": 16, "validation": 12, "locked_test": 32}
    assert plan["development_per_round"] == 16
    assert sum(i["should_trigger"] for i in lines(study.PACK / "agent.jsonl")) == 6
    # Recalculate the labels without using the original data generator.
    for filename in ("dataset.jsonl", "agent.jsonl"):
        for item in lines(study.PACK / filename):
            rain, wind, sight, urgent, window, cal, wanted = map(
                int, item["input"]["观测参数"].split("/")
            )
            if item["should_trigger"]:
                frames = sum(1 for n in range(1, wanted + 1) if cal + 10 * n + 5 <= window)
                if rain or wind > 11:
                    frames, action = 0, "封闭"
                elif frames == 0 or (not urgent and sight <= 4):
                    frames, action = 0, "暂缓"
                else:
                    action = "执行"
                expected = {
                    "开顶": action == "执行",
                    "处置": action,
                    "拍摄分钟": frames * 10,
                    "曝光帧": frames,
                }
            else:
                expected = (
                    {"风速": wind, "申请帧数": wanted}
                    if item["id"] == "x07"
                    else {"窗口分钟": window, "校准分钟": cal}
                )
            assert study.fingerprint(item["expected"]) == study.fingerprint(expected)


@pytest.mark.parametrize("available", [True, False, None])
def test_balance_check_without_model_call(tmp_path, available):
    provider = study.Provider(tmp_path, "fake-token")
    with provider.client:
        provider.client.get = lambda url, **kw: httpx.Response(
            200, json={"is_available": available}
        )
        if available:
            provider.require_available()
        else:
            with pytest.raises(RuntimeError, match="no model requests"):
                provider.require_available()
    assert not list(tmp_path.iterdir())


def test_402_stops_on_first_item(tmp_path):
    sent = []
    provider = study.Provider(tmp_path, "fake-token")

    def decline(req):
        sent.append(req.url)
        return httpx.Response(402)

    with provider.client:
        provider.client.post = lambda url, **kw: decline(httpx.Request("POST", url))
        with pytest.raises(RuntimeError, match="402"):
            study.run(tmp_path, study.protocol(), provider)
        with pytest.raises(RuntimeError, match="stopped"):
            provider({"model": study.gw.MODEL})
    assert len(sent) == 1 and str(sent[0]) == study.gw.ENDPOINT
    assert len(list(lines(tmp_path / "prompt-direct.jsonl"))) == 1
    assert not (tmp_path / "opened.json").exists()


def test_metered_study_no_live_calls(tmp_path):
    plan = study.protocol()
    bundle = Bundle(study.PACK)
    dev = {i for i, r in bundle.items.items() if plan["families"][r.family] == "train"}
    hidden = [
        r.input["观测参数"] for r in bundle.items.values() if plan["families"][r.family] != "train"
    ]

    def fake(data):
        raw = encode(data)
        if data["temperature"] == 0:
            if any(i in raw for i in hidden[12:]):
                assert (tmp_path / "frozen.json").is_file()
                assert (tmp_path / "opened.json").is_file()
            text = encode({"处置": "封闭", "开顶": False, "拍摄分钟": 0, "曝光帧": 0})
        else:
            assert all(i not in raw for i in hidden)
            text = (
                "```\n# 离线回归\n```"
                if len(data["messages"]) == 1
                else encode(
                    {
                        "reasoning": "offline",
                        "prompt": "## 输出格式\n测试",
                        "patch": {"edits": [], "reasoning": "offline"},
                        "learning_rate": 1,
                        "selected_indices": [],
                    }
                )
            )
        return {
            "usage": {"prompt_tokens": 200, "completion_tokens": 50},
            "choices": [{"message": {"content": text}}],
        }

    study.write(tmp_path / "plan.json", plan)
    result = study.run(tmp_path, plan, fake)
    assert len(study.read(tmp_path / "shared.json")) == 28
    assert result["meter"]["requests"] == 128
    docs = sandbox.documents(tmp_path)
    assert len(set(docs.values())) == 1
    for target, arms in study.read(tmp_path / "training.json").items():
        assert list(arms) == list(study.ROUTES[target])
        for arm, lane in arms.items():
            assert len(lane["steps"]) == 4 and lane["milestones"]["final"] == 0
            for step in lane["steps"]:
                assert len(step["development_ids"]) == 16
                assert set(step["development_ids"]) == dev
            if arm == "skillopt":
                assert lane["native"]["recipe"] == plan["skillopt_training"]["recipe"]
                assert lane["native"]["profile"] == "official_defaults"
                assert lane["native"]["current_origin"] == "slow_update_placeholder_epoch_01"
                assert lane["native"]["best_origin"] == "initial_skill"
                assert all(step["cached_answers"] == 0 for step in lane["steps"])
                assert sum(t["reused"] for batch in lane["batches"] for t in batch["trials"]) == 0
            if arm == "gepa":
                calls = [e for e in lane["edits"] if e["stage"] == "gepa"]
                assert len(calls) == 4
                for call in calls:
                    assert all(bundle.items[i].input["观测参数"] in call["messages"] for i in dev)
            view = result["assessments"][target][arm]
            assert view["selection"]["outcome"] == "no_admission"
            assert view["research"]["first_repairs"] is None
            cost = view["research"]["training_cost"]
            assert cost["including_shared"]["requests"] == cost["charged"]["requests"] + (
                0 if (target, arm) == ("prompt", "direct") else 28
            )
            assert result["targets"][target]["scores"][arm]["decision"] == "keep_original"
    (tmp_path / "training.json").write_text("{}")
    with pytest.raises(ValueError, match="incomplete"):
        sandbox.documents(tmp_path)


def test_smoke_receipt():
    report = study.read(study.CHECKPOINT / "offline-smoke.json")
    assert report["mode"] == "scripted_local" and report["external_requests"] == 0
    assert report["aliases"]["direct"] == "original"
    assert sum(r["valid"] for r in report["versions"].values()) == 6
    assert (
        sum(
            arm["execution"]["actions"]
            for r in report["versions"].values()
            for arm in r["arms"].values()
        )
        == 20
    )
