"""Offline tests for the incomplete Harbor cohort. Never reconstruct missing model replies."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import skill_execution as suite
from scripts import skill_gateway as gateway

ROOT = Path("/private/tmp/lf-skill-test")
WITH = "rental-dispatch-opencode-with-r01-attempt002"
WITHOUT = "rental-dispatch-opencode-without-r01-attempt001"
AIR = "airing-clearance-opencode-without-a01-attempt002"


def request(job):
    uid = job.split("-")[-2]
    root = f"{ROOT}/output/_harbor-jobs/{job}/{uid}__trial/local-environment"
    skill = "<skill><name>customize-opencode</name></skill>"
    if "-with-" in job:
        skill += "<skill><name>rental-dispatch</name><description>Dispatch.</description></skill>"
    system = (
        f"You are opencode, cwd {root}/workspace\n"
        "Use the skill tool to load a skill when a task matches its description.\n"
        f"<available_skills>{skill}</available_skills>"
    )
    tools = []
    for name in ("read", "write", "skill", "bash"):
        param = "name" if name == "skill" else "filePath"
        field = {
            "type": "string",
            "description": "Available skill"
            if name == "skill"
            else "The absolute path (must be absolute, not relative)",
        }
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "parameters": {"properties": {param: field}},
                    "description": "The filePath parameter should be an absolute path."
                    if name == "read"
                    else name,
                },
            }
        )
    return {
        "model": gateway.MODEL,
        "stream": True,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"Read input/{uid}/request.json and write result.json."},
        ],
        "tools": tools,
    }


def call(name, /, **args):
    return {"id": "unit", "function": {"name": name, "arguments": json.dumps(args)}}


@pytest.mark.parametrize("job", [WITHOUT, AIR, WITH])
def test_schema_matches_permissions(job):
    body = request(job)
    original = json.dumps(body)
    _, payload = gateway.package(body, ROOT)
    assert json.dumps(body) == original
    visible = json.dumps(payload)
    assert "customize-opencode" not in visible and "absolute" not in visible
    assert str(ROOT) not in visible and "bash" not in visible
    functions = {t["function"]["name"]: t["function"] for t in payload["tools"]}
    assert ("skill" in functions) == (job == WITH)
    if job != WITH:
        assert "Use the skill tool" not in visible
    for name, f in functions.items():
        key = "name" if name == "skill" else "filePath"
        values = f["parameters"]["properties"][key]["enum"]
        for value in values:
            gateway.safe_delta({"tool_calls": [call(name, **{key: value})]}, job)


@pytest.mark.parametrize(
    ("job", "tool", "path"),
    [
        (WITH, "read", "input/r01/request.json"),
        (WITHOUT, "write", "result.json"),
        (AIR, "write", "result.json"),
    ],
)
@pytest.mark.parametrize("prefix", ["", "./", "././", "/workspace/", "/workspace/./"])
def test_compatible_path_forms(job, tool, path, prefix):
    args = {"filePath": prefix + path}
    if tool == "write":
        args["content"] = '{"key":"保留原文"}'
    else:
        args["limit"] = 10
    result = gateway.safe_delta({"tool_calls": [call(tool, **args)]}, job)
    assert json.loads(result["tool_calls"][0]["function"]["arguments"]) == {
        **args,
        "filePath": path,
    }


@pytest.mark.parametrize(
    "name,path",
    [
        ("read", "/workspace/input/r02/request.json"),
        ("read", "/workspace/../input/r01/request.json"),
        ("read", "/home/test/input/r01/request.json"),
        ("read", "input/r01/request.json/"),
        ("write", "/workspace/input/r01/request.json"),
        ("write", "/workspace/tmp/../result.json"),
        ("write", "/private/tmp/result.json"),
        ("write", "/result.json"),
        ("write", "/workspace/result.json/."),
        ("write", "/workspace/other/result.json"),
        ("read", "file:///workspace/input/r01/request.json"),
        ("write", "/workspace/result.json\x00"),
        ("write", "/workspace/%2e%2e/result.json"),
    ],
)
def test_denial_is_atomic(name, path):
    with pytest.raises(gateway.ScopeError):
        gateway.safe_delta(
            {
                "tool_calls": [
                    call("read", filePath="input/r01/request.json"),
                    call(name, filePath=path),
                ]
            },
            WITH,
        )


def test_unknown_skill_and_duplicate_parameters():
    with pytest.raises(gateway.ScopeError):
        gateway.safe_delta({"tool_calls": [call("skill", name="other")]}, WITH)
    bad = call("write")
    bad["function"]["arguments"] = '{"filePath":"elsewhere","filePath":"result.json"}'
    with pytest.raises(gateway.ScopeError):
        gateway.safe_delta({"tool_calls": [bad]}, WITH)


def test_gateway_logs_only_category_and_request_number(tmp_path):
    # Run the HTTP handler without sockets, files outside the fixture or a model.
    class MemoryHandler(gateway.Handler):
        def setup(self):
            raw = json.dumps(request(AIR)).encode()
            self.rfile = io.BytesIO(
                (
                    f"POST /v1/chat/completions HTTP/1.1\r\n"
                    f"Authorization: Bearer local\r\nContent-Length: {len(raw)}\r\n\r\n"
                ).encode()
                + raw
            )
            self.wfile = io.BytesIO()

        def finish(self):
            self.response = self.wfile.getvalue()

    def answer(_):
        delta = {"tool_calls": [call("write", filePath="/private/tmp/hidden", content="secret")]}
        return {
            "choices": [{"message": delta}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1},
        }

    log = tmp_path / "ledger.jsonl"
    server = SimpleNamespace(
        token="local", root=ROOT, answer=answer, ledger=gateway.Ledger(log), label="airing-B"
    )
    handler = MemoryHandler(None, None, server)
    assert b"403" in handler.response
    reserved, settled, blocked = map(json.loads, log.read_text().splitlines())
    assert reserved["n"] == settled["n"] == blocked["request"] == 1
    assert blocked["failure"] == "tool scope" and blocked["reason"] == "absolute_path"
    assert "hidden" not in log.read_text() and "secret" not in log.read_text()
    assert server.ledger.used == 32


def test_historical_failures_remain_unscored():
    live = json.loads((suite.ARCHIVE / "live/receipts.json").read_text())
    assert len(live["failures"]) == 3
    for event in live["failures"]:
        attempts = [
            x for x in live["usage"] if x["job"] == event["job"] and x["label"] == event["label"]
        ]
        assert [a["n"] for a in attempts] == {WITH: [1, 3], WITHOUT: [16, 17], AIR: [124, 126]}[
            event["job"]
        ]
        assert all("cost" in item for item in attempts)
        assert event["failure"] == "tool scope" and "reason" not in event
    assert sum(x["scored_attempts"] for x in live["official"].values()) == 45


def test_skill_must_be_discovered():
    body = request(WITH)
    msg = body["messages"][0]
    msg["content"] = msg["content"].replace("rental-dispatch</name>", "another</name>")
    _, payload = gateway.package(body, ROOT)
    assert "another" not in json.dumps(payload)
    assert [t["function"]["name"] for t in payload["tools"]] == ["read", "write"]


def test_mock_workspace_alias_is_normalized():
    # No subprocess or network. Confirm a reply that formerly failed the relative-only check.
    body = request(WITHOUT)
    job, payload = gateway.package(body, ROOT)
    result = suite.mock_workspace(payload)
    delta = result["choices"][0]["message"]
    raw = json.loads(delta["tool_calls"][0]["function"]["arguments"])
    assert raw["filePath"] == "/workspace/input/r01/request.json"
    forwarded = gateway.safe_delta(delta, job)
    args = json.loads(forwarded["tool_calls"][0]["function"]["arguments"])
    assert args == {"filePath": "input/r01/request.json"}


def test_offline_evidence_is_not_a_replacement_score():
    evidence = suite.ARCHIVE.with_name("skill-gateway-offline-01")
    historical = json.loads((evidence / "trace-check.json").read_text())
    old = suite.ARCHIVE / "live" / "receipts.json"
    assert suite.sha(old.read_bytes()) == historical["source_sha256"]
    r = json.loads(old.read_text())
    assert len(historical["events"]) == 3
    for record in historical["events"]:
        (previous,) = [row for row in r["records"] if row["trace_sha"] == record["trace_sha"]]
        assert record["rejected_tool"] is None and record["rejected_args"] is None
        assert previous["error"] == record["harbor_error"] == "NonZeroAgentExitCodeError"
        assert previous["events"][0]["tool"] == record["last_completed"]
        assert record["http_status"] == 403 and not record["retryable"]
    replay = json.loads((evidence / "receipts.json").read_text())
    assert replay["mode"] == "simulated" and replay["simulation"] == "virtual_workspace_paths"
    assert replay["failures"] == [] and len(replay["records"]) == 48
    assert r["versions"] == replay["versions"]
    assert {k: v["dataset_digest"] for k, v in r["official"].items()} == {
        k: v["dataset_digest"] for k, v in replay["official"].items()
    }
    assert all(v["execution_status"] == "succeeded" for v in replay["official"].values())
    assert sum(v["scored_attempts"] for v in replay["official"].values()) == 48
    assert {(v["arm"], v["case"], v["repeat"]) for v in r["records"]} == {
        (v["arm"], v["case"], v["repeat"]) for v in replay["records"]
    }
    for row in replay["records"]:
        assert row["micro_cny"] == 0 and row["reward"]["overall"] == 1
        assert [e.get("file") for e in row["events"] if e["tool"] != "skill"] == [
            f"input/{row['case']}/request.json",
            "result.json",
        ]
        assert all(e["success"] and e["allowed"] for e in row["events"])


def test_recheck_scope_and_single_use(tmp_path, monkeypatch):
    plan = suite.recheck_plan()
    assert plan["model"] == gateway.MODEL
    assert (plan["attempts"], plan["requests"], plan["micro_cny"]) == (
        48,
        gateway.LIMIT,
        gateway.CAP,
    )
    assert (
        set(plan["datasets"])
        == set(plan["versions"])
        == {"rental-B", "rental-C", "airing-B", "airing-C"}
    )
    assert suite.RECHECK != suite.ARCHIVE and suite.RECHECK != suite.REPAIRED
    # Both checks precede credentials and client construction.
    monkeypatch.setattr(suite, "RECHECK", tmp_path / "archive")
    with pytest.raises(ValueError, match="scope drift"):
        suite.real(tmp_path / "out", "wrong")
    suite.RECHECK.mkdir()
    with pytest.raises(ValueError, match="single-use"):
        suite.real(tmp_path / "out", "wrong")
