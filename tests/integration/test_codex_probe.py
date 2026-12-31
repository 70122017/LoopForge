"""No CLI or network calls. Verify prompt isolation, quota boundaries and local grading."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import codex_probe as probe


def events(thread, answer):
    return [
        {"type": "thread.started", "thread_id": thread},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "discard-me"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 30, "cached_input_tokens": 1, "output_tokens": 7},
        },
    ]


def stream(data):
    return "\n".join(map(json.dumps, data))


def test_three_isolated_turns(tmp_path, monkeypatch):
    prompts, refs = probe.prepare()
    dirs, inputs = [], []

    def mock(cmd, **kw):
        assert not ({"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_HOME"} & kw["env"].keys())
        if cmd[1] == "login":
            return SimpleNamespace(stdout="", stderr="Logged in using ChatGPT")
        assert cmd == probe.CLI
        assert "--ephemeral" in cmd and "--no-subagents" in cmd
        assert not list(Path(kw["cwd"]).iterdir())
        dirs.append(kw["cwd"])
        inputs.append(kw["input"])
        return SimpleNamespace(stdout=stream(events(str(len(inputs)), refs["d01"])))

    monkeypatch.setenv("DEEPSEEK_API_KEY", "discard-me")
    monkeypatch.setattr(probe.subprocess, "run", mock)
    out = tmp_path / "test"
    probe.run(prompts, refs, out)
    with pytest.raises(FileExistsError):
        probe.run(prompts, refs, out)
    assert len(set(dirs)) == 3
    assert inputs == [prompts[i] for i in ("d01", "d02", "d02")]
    assert all(ref not in text for ref in refs.values() for text in inputs)
    data = (out / "report.json").read_text()
    assert "discard-me" not in data
    results = json.loads(data)
    assert [r["score"] for r in results] == [1, 0, 0]
    assert len(results[-1]["wrong"]) == 4


def test_only_allowed_train_rows(tmp_path):
    (tmp_path / "SKILL.md").write_text((probe.PACK / "SKILL.md").read_text())
    with (probe.PACK / "dataset.jsonl").open() as f:
        (tmp_path / "dataset.jsonl").write_text(f.readline() + f.readline() + "invalid third line")
    (tmp_path / "families.json").write_text('{"凌星计时":"validation"}')
    with pytest.raises(ValueError, match="dev split"):
        probe.prepare(tmp_path)


def test_no_api_login(monkeypatch):
    def no_login(cmd, **kw):
        assert cmd[1] == "login"
        return SimpleNamespace(stdout="Logged in using API key", stderr="")

    monkeypatch.setattr(probe.subprocess, "run", no_login)
    with pytest.raises(RuntimeError):
        probe.answer("sample")


@pytest.mark.parametrize("invalid", ["tool", "incomplete", "multiple", "bad_usage"])
def test_bad_turn(invalid):
    items = events("t", "{}")
    if invalid == "tool":
        items[2]["item"]["type"] = "command_execution"
    elif invalid == "incomplete":
        items.pop()
    elif invalid == "multiple":
        items.append(items[-2])
    else:
        items[-1]["usage"]["input_tokens"] = -1
    with pytest.raises(ValueError):
        probe.read_turn(stream(items))


def test_stops_on_error(tmp_path, monkeypatch):
    def fail(prompt):
        raise ValueError("discard-me")

    monkeypatch.setattr(probe, "answer", fail)
    with pytest.raises(SystemExit):
        probe.run(*probe.prepare(), tmp_path / "probe")
    data = (tmp_path / "probe/report.json").read_text()
    assert "discard-me" not in data
    assert [r["status"] for r in json.loads(data)] == ["stopped"]


def test_replay_recorded_answers():
    prompts, refs = probe.prepare()
    rows = probe.parse((probe.OUTPUT / "report.json").read_text())
    assert tuple(r["case"] for r in rows) == probe.CASES
    assert len({r["thread_sha256"] for r in rows}) == len(rows)
    grader = probe.Grader(kind="json")
    for row in rows:
        uid = row["case"]
        assert row["status"] == "completed"
        assert row["prompt_sha256"] == probe.digest(prompts[uid])
        assert (row["score"], row["reason"]) == grader.grade(row["answer"], refs[uid])
        assert row["wrong"] == grader.wrong_fields(row["answer"], refs[uid])
    assert rows[1]["answer"] == rows[2]["answer"]
    assert [r["score"] for r in rows] == [1, 0, 0]
