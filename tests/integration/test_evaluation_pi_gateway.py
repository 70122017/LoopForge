"""Native Pi transport and website dispatch checks. No local Pi or provider required."""

import json
import os
from types import SimpleNamespace

import pytest

from apps.api.app import evaluation_online as online
from apps.api.app import models as m
from apps.api.app.evaluation_online import send as http_send
from apps.worker import evaluations as worker
from scripts import pi_gateway as gateway
from scripts import pi_sandbox as pi
from scripts import skill_gateway as gw
from tests.integration.test_evaluation_dispatch import PACK, PREVIEW, START, preview
from tests.integration.test_evaluation_dispatch import dbsite as sandbox_fixture

dbsite = sandbox_fixture
JOB = "pack-pi-with-one-attempt001"
ROOT = "/private/tmp/isolated"
BASE = f"{ROOT}/_harbor-jobs/{JOB}/one__test/local-environment"
LOCATION = pi.skill_file(BASE, "pack")
VIRTUAL = "/skills/pack/SKILL.md"
PROMPT = "Read input/one/request.json"


def request():
    srv = SimpleNamespace(
        root=ROOT,
        skill="pack",
        token="one-time-secret",
        job_pattern=gw.job_pattern([JOB]),
        jobs={JOB: ("one", True)},
        prompts={"one": PROMPT},
        inputs={"one": "{}"},
        document="full document",
    )
    body = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a coding assistant running inside pi, test\n<docs>/Users/test/pi</docs>\n"
                    f"<location>{LOCATION}</location>\n<cwd>\n{BASE}/workspace\n</cwd>"
                ),
            },
            {"role": "user", "content": [{"type": "text", "text": PROMPT}]},
        ],
        "tools": [{"function": {"name": n, "description": ROOT}} for n in ("read", "write")],
        "metadata": "never forward",
    }
    return srv, body


def call(name, args):
    return {"id": "one", "type": "function", "function": {"name": name, "arguments": args}}


def test_pi_roundtrip():
    srv, body = request()
    job, payload, scope = gateway.package(body, srv)
    assert job == JOB and scope == ("one", LOCATION, VIRTUAL)
    assert payload["model"] == gw.MODEL and not payload["stream"]
    assert payload["max_tokens"] == gw.MAX_OUT
    assert VIRTUAL in str(payload) and srv.document not in str(payload)
    tool = call("read", json.dumps({"path": VIRTUAL}))
    native = gateway.safe_delta({"tool_calls": [tool]}, scope)["tool_calls"][0]
    assert json.loads(native["function"]["arguments"]) == {"path": LOCATION}
    body["messages"].extend(
        [
            {"role": "assistant", "content": None, "tool_calls": [native]},
            {"role": "tool", "tool_call_id": "one", "content": srv.document},
        ]
    )
    _, payload, _ = gateway.package(body, srv)
    assert payload["messages"][-1]["content"] == srv.document
    assert VIRTUAL in str(payload["messages"][-2])
    assert not any(
        marker in str(payload) for marker in (ROOT, "/Users/", "never forward", srv.token)
    )
    body["messages"][-1]["content"] = "wrong document"
    with pytest.raises(ValueError, match="unverified"):
        gateway.package(body, srv)


@pytest.mark.parametrize(
    "name,args",
    [
        ("read", '{"path":"input/two/request.json"}'),
        ("read", '{"path":"input/one/request.json","limit":1}'),
        ("read", '{"path":"result.json","path":"result.json"}'),
        ("read", '{"path":"../result.json"}'),
        ("read", json.dumps({"path": LOCATION})),
        ("write", json.dumps({"path": VIRTUAL, "content": "bad"})),
        ("write", '{"path":"input/one/request.json","content":"bad"}'),
        ("write", '{"path":"result.json","content":7}'),
        ("bash", '{"path":"result.json"}'),
    ],
)
def test_reject_out_of_scope_tools(name, args):
    with pytest.raises(ValueError):
        gateway.safe_delta({"tool_calls": [call(name, args)]}, ("one", LOCATION, VIRTUAL))


def test_no_skill_and_duplicate_calls():
    read = call("read", json.dumps({"path": VIRTUAL}))
    with pytest.raises(ValueError):
        gateway.safe_delta({"tool_calls": [read]}, ("one", LOCATION, None))
    with pytest.raises(ValueError):
        gateway.safe_delta({"tool_calls": [read, read]}, ("one", LOCATION, VIRTUAL))


@pytest.mark.parametrize(
    "marker", ["/Users/other/test", "one-time-secret", "grader.py", "HARBOR_REWARD"]
)
def test_no_local_markers(marker):
    srv, body = request()
    body["messages"][0]["content"] = body["messages"][0]["content"].replace("test\n", marker + "\n")
    with pytest.raises(ValueError, match="local data"):
        gateway.package(body, srv)


def test_no_review_no_extra_tasks():
    srv, body = request()
    body["messages"][1]["content"][0]["text"] += "\nreview the whole benchmark"
    with pytest.raises(ValueError, match="wrong Pi task"):
        gateway.package(body, srv)
    srv, body = request()
    body["messages"].append({"role": "user", "content": "new instruction"})
    with pytest.raises(ValueError, match="unexpected Pi history"):
        gateway.package(body, srv)


def test_pi_requires_own_runtime_and_fresh_approval(dbsite, monkeypatch, tmp_path):
    c, f = dbsite
    req = preview(c, agent="pi")
    monkeypatch.setattr(online, "PYTHON", tmp_path / "python")
    online.PYTHON.touch()
    monkeypatch.setattr(pi, "package_dir", lambda: tmp_path)
    assert c.get("/api/evaluations/runtime").json()["enabled"]
    assert not c.get("/api/evaluations/runtime").json()["pi_enabled"]
    assert c.post(START, json=req).status_code == 503
    (tmp_path / "dist/bundle").mkdir(parents=True)
    (tmp_path / "dist/bundle/cli.js").touch()
    monkeypatch.setattr(online, "ready", lambda: False)
    assert c.get("/api/evaluations/runtime").json()["pi_enabled"]
    assert c.post(START, json={**req, "access_token": "wrong"}).status_code == 403
    assert c.post(START, json={**req, "approve_budget": None}).status_code == 422
    assert c.post(START, json={**req, "evidence_jsonl": "fixture"}).status_code == 422
    assert c.post(START, json=req).status_code == 202
    (tmp_path / "dist/bundle/cli.js").unlink()
    assert worker.work_once(f) == "failed"
    assert c.get("/api/runs/1/evaluation/progress").json()["reason"] == "provider_disabled"
    with f() as db:
        assert not db.query(m.EvaluationCharge).count()


def test_http_envelope_uses_only_parent_credentials(monkeypatch):
    import httpx

    srv, body = request()
    _, payload, _ = gateway.package(body, srv)
    seen = []

    def respond(req):
        seen.append(str(req.url))
        assert req.method == "POST"
        assert req.headers["Authorization"] == "Bearer dummy-parent"
        assert json.loads(req.content) == payload
        assert not any(s in str(req.content) for s in ("dummy-parent", srv.token, "dummy-approval"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    def client(**options):
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return httpx.Client(transport=httpx.MockTransport(respond), **options)

    monkeypatch.setattr(online, "httpx", SimpleNamespace(Client=client))
    monkeypatch.setattr(online, "PYTHON", online.Path(__file__))
    monkeypatch.setattr(online, "credentials", lambda: ("dummy-parent", "dummy-approval"))
    assert online.send(payload)["choices"][0]["message"]["content"] == "ok"
    with pytest.raises(ValueError, match="disabled"):
        online.send({**payload, "model": "unexpected"})
    monkeypatch.setattr(online, "credentials", lambda: ("dummy-parent", "dummy-parent"))
    with pytest.raises(ValueError, match="disabled"):
        online.send(payload)
    assert seen == ["https://api.deepseek.com/chat/completions"]


def test_pi_rejects_non_agent_requests_before_charging(tmp_path):
    from io import BytesIO

    srv, body = request()
    srv.ledger = gw.Ledger(tmp_path / "ledger.jsonl")
    srv.label = "pack-B"
    srv.answer = lambda _: pytest.fail("attempted upstream dispatch")
    blocked = []
    handler = SimpleNamespace(server=srv, path="/v1/chat/completions", send_error=blocked.append)
    for token, stream, model, tools in [
        ("wrong", True, gw.MODEL, body["tools"]),
        (srv.token, False, gw.MODEL, []),
        (srv.token, True, gw.MODEL, []),
        (srv.token, True, "different", body["tools"]),
    ]:
        raw = json.dumps({**body, "stream": stream, "model": model, "tools": tools}).encode()
        handler.headers = {"Content-Length": str(len(raw)), "Authorization": "Bearer " + token}
        handler.rfile = BytesIO(raw)
        gateway.Handler.do_POST(handler)
    assert blocked == [403] * 4
    assert srv.ledger.count == 0 and not srv.ledger.path.read_bytes()


@pytest.mark.skipif(os.getenv("LOOPFORGE_LOCAL_SANDBOX_TEST") != "1", reason="local Pi and Harbor")
def test_pi_native_matrix(dbsite, monkeypatch):
    """Exercise all four cases concurrently, with a fake HTTP response at the final boundary."""
    import httpx

    from scripts.skill_sandbox import scripted_step

    c, f = dbsite
    files = {k: (PACK / k).read_text() for k in ("dataset.jsonl", "config.yaml", "SKILL.md")}
    rows = [json.loads(line) for line in files["dataset.jsonl"].splitlines()]
    fixtures = {
        x["case"]: x for x in map(json.loads, (PACK / "fixture.jsonl").read_text().splitlines())
    }
    budget = {"requests": 42, "micro_cny": 1000000}
    meta = c.post(
        PREVIEW,
        json={
            "name": "Pi matrix",
            "new_project": "offline",
            "mode": "deepseek",
            "agent": "pi",
            "files": files,
            "budget": budget,
        },
    ).json()
    start = {k: meta[k] for k in ("plan_id", "seal")}
    start.update(approve_budget=budget, access_token="test-only", evidence_jsonl="")
    sent = []

    def fake(req):
        assert str(req.url) == gw.ENDPOINT and req.headers["Authorization"] == "Bearer fake"
        payload = json.loads(req.content)
        assert not gw.PATHS.search(str(payload)) and "should_trigger" not in str(payload)
        question = next(m["content"] for m in payload["messages"] if m["role"] == "user")
        (uid,) = [r["id"] for r in rows if question.startswith(r["prompt"])]
        sent.append(uid)
        mock = fixtures[uid]
        steps = []
        if "tools" in payload:
            paths = payload["tools"][0]["function"]["parameters"]["properties"]["path"]["enum"]
            assert paths[0] == f"input/{uid}/request.json"
            steps.append(("read", {"path": paths[0]}))
            if mock["load_skill"] and len(paths) == 3:
                steps.append(("read", {"path": paths[2]}))
            steps.extend(
                [
                    ("write", {"path": "result.json", "content": mock["answer"]}),
                    ("read", {"path": "result.json"}),
                ]
            )
        response = scripted_step(payload, steps, mock["answer"])
        response["usage"] = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        return httpx.Response(200, json=response)

    def client(**options):
        return httpx.Client(transport=httpx.MockTransport(fake), **options)

    monkeypatch.setattr(online, "httpx", SimpleNamespace(Client=client))
    monkeypatch.setattr(online, "send", http_send)
    assert c.post(START, json=start).status_code == 202
    assert worker.work_once(f) == "completed", c.get("/api/runs/1/evaluation/progress").text
    out = c.get("/api/runs/1/evaluation/export").json()
    assert out["report"]["totals"]["calls"] == len(sent) == 42
    assert out["report"]["totals"]["micro_cny"] == 42 * 26
    assert len(out["trials"]) == 16
    for trial in out["trials"]:
        case = trial["key"]["case"]
        assert trial["passed"] == (case in ("reg-01", "info-04"))
        if trial["variant"] == "D":
            assert trial["route"]["loads"] == int(fixtures[case]["load_skill"])
        if trial["variant"] in ("C", "D"):
            assert trial["execution"]["readback"] == "verified"
            assert trial["delivery"]["status"] == "full_match"
    assert c.post(START, json=start).json()["run_id"] == 1
    assert worker.work_once(f) is None and len(sent) == 42
