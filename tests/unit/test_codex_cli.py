"""Subscription process boundaries. Inject every child response, never invoke Codex."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts import codex_probe as probe

USAGE = {"input_tokens": 15, "cached_input_tokens": 3, "output_tokens": 2}


def turn(answer="  X  "):
    return [
        {"type": "thread.started", "thread_id": "unique-id"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
        {"type": "turn.completed", "usage": USAGE.copy()},
    ]


def stream(events):
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events)


@pytest.fixture(autouse=True)
def no_process(monkeypatch):
    monkeypatch.setattr(
        probe.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process launch")
    )


@pytest.mark.parametrize(
    "unsafe",
    [
        "/unlisted-root/local/data",
        "文件：/Users/fictional/labels.json",
        "本机路径/Users/fictional/labels.json",
        r"目录 C:\Users\fictional\data.json",
        r'{"file":"\/private\/tmp\/input"}',
        r"\\server\account\notes",
        "API key: fictional",
        "Authorization: Bearer fictional",
        "DEEPSEEK_API_KEY=fictional",
        '{"token_info": {"access_token": "fictional"}}',
        "sk-proj-1234567890abcdefgh",
    ],
)
def test_no_process_for_private_input_and_no_credential_echo(unsafe):
    with pytest.raises(ValueError) as bad_input:
        probe.answer(unsafe)
    with pytest.raises(ValueError) as bad_reply:
        probe.read_turn(stream(turn(unsafe)))
    assert unsafe not in str(bad_input.value) + str(bad_reply.value)


def test_nested_json_feedback_is_not_a_filesystem_path():
    harmless = '{"field":"  X  ","note":"\\ninput"}'
    private = '{"field":"access","api_key":"fake"}'
    for _ in range(4):
        probe.validate_text(harmless)
        with pytest.raises(ValueError):
            probe.validate_text(private)
        harmless = json.dumps({"feedback": harmless})
        private = json.dumps({"feedback": private})


@pytest.mark.parametrize(
    "login", ["Logged in using API key", "Not Logged in using ChatGPT", "Logged out"]
)
def test_login_requires_positive_subscription_identity(monkeypatch, login):
    def mock(cmd, **kwargs):
        assert cmd[1] == "login"
        return SimpleNamespace(stdout="", stderr=login)

    monkeypatch.setattr(probe.subprocess, "run", mock)
    with pytest.raises(RuntimeError):
        probe.answer("hello")


@pytest.mark.parametrize("answer", ["", None, 0, {}, []])
def test_non_text_rejected_with_actual_charge(answer):
    with pytest.raises(ValueError) as err:
        probe.read_turn(stream(turn(answer)))
    assert err.value.usage == USAGE


@pytest.mark.parametrize(
    "flag",
    [
        {"finish_reason": "length"},
        {"finish_reason": "token_limit"},
        {"finish_reason": "content_filter"},
        {"stop_reason": "max_tokens"},
        {"truncated": True},
        {"status": "incomplete"},
        {"status": "in_progress"},
        {"incomplete": True},
        {"incomplete_details": {"reason": "max_output_tokens"}},
        {"error": "do not persist"},
        {"tool_calls": [{"name": "shell"}]},
    ],
)
@pytest.mark.parametrize("level", ["turn", "event", "item"])
def test_even_correct_visible_answer_cannot_bypass_stop(flag, level):
    events = turn("X")
    events[-1]["usage"]["private"] = "do not persist"
    {"turn": events[-1], "event": events[-2], "item": events[-2]["item"]}[level].update(flag)
    with pytest.raises(ValueError) as err:
        probe.read_turn(stream(events))
    assert err.value.usage == USAGE
    assert "do not persist" not in str(err.value)


def test_transient_partial_response_does_not_invalidate_final_answer():
    events = turn("X")
    item = {"type": "agent_message", "text": "", "status": "in_progress"}
    events.insert(2, {"type": "item.started", "item": item})
    events[-2]["item"].update(status="completed", incomplete=False)
    events[-1].update(status="completed", finish_reason="stop")
    assert probe.read_turn(stream(events)) == (probe.digest("unique-id"), USAGE, "X")


@pytest.mark.parametrize(
    "bad",
    [
        {"input_tokens": True},
        {"total_tokens": 18},
        {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0},
        {"cached_input_tokens": 16},
    ],
)
def test_inconsistent_usage_is_unknown(bad):
    events = turn()
    events[-1]["usage"].update(bad)
    with pytest.raises(ValueError) as err:
        probe.read_turn(stream(events))
    assert err.value.usage is None


def test_no_early_completion_or_anonymous_turn():
    events = turn()
    with pytest.raises(ValueError):
        probe.read_turn(stream([events[0], events[1], events[3], events[2]]))
    events[0]["thread_id"] = ""
    with pytest.raises(ValueError):
        probe.read_turn(stream(events))


def test_cli_preserves_text_and_isolates_session(monkeypatch):
    calls = []
    answer = "\t  合同  \u2028\n  "

    def mock(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[1] == "login":
            return SimpleNamespace(stdout="", stderr="Logged in using ChatGPT\n")
        return SimpleNamespace(stdout=stream(turn(answer)))

    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake")
    monkeypatch.setenv("CODEX_HOME", "fake")
    monkeypatch.setattr(probe.subprocess, "run", mock)
    prompt = "  2/3 指定  https://example.invalid/task   通过/失败\n"
    assert probe.answer(prompt) == (probe.digest("unique-id"), USAGE, answer)
    assert [cmd[1] for cmd, _ in calls] == ["login", "exec"]
    cmd, kw = calls[-1]
    assert cmd == probe.CLI and cmd[-1] == "-" and kw["input"] == prompt
    assert set(kw["env"]) <= {"PATH", "HOME", "LANG", "TMPDIR"}
    assert all(
        option in cmd
        for option in (
            "--ignore-user-config",
            'forced_login_method="chatgpt"',
            "--ephemeral",
            "--no-read-memories",
            "--no-subagents",
            "read-only",
        )
    )
    for feature in ("shell_tool", "plugins", "apps", "multi_agent_v2"):
        assert cmd[cmd.index(feature) - 1] == "--disable"
    assert cmd[cmd.index("--web-search") + 1] == "disabled"


def test_timeout_never_retries_or_falls_back(monkeypatch):
    calls = []

    def mock(cmd, **kwargs):
        calls.append(cmd[1])
        if cmd[1] == "login":
            return SimpleNamespace(stdout="Logged in using ChatGPT", stderr="")
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(probe.subprocess, "run", mock)
    with pytest.raises(subprocess.TimeoutExpired):
        probe.answer("hello")
    assert calls == ["login", "exec"]
