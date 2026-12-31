"""No network. The API clients below return different outputs for each Skill and provider."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.worker import evaluations as worker
from packages.evaluation.harness import Task
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_access import team as team_fixture
from tests.integration.test_evaluation_jobs import START
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture
team = team_fixture
AUTO = "/api/evaluations/automatic/"
EXCEL = "/api/evaluations/excel/automatic"
RUN = "/api/runs/1/evaluation"
LIVE = "independent-password"
APIS = [
    {
        "id": k,
        "label": "平台" + k,
        "model": "model-" + k,
        "endpoint": f"https://{k}.example.test/v1/chat/completions",
        "key_env": k.upper() + "_KEY",
        "input_cny": 1,
        "output_cny": 2,
    }
    for k in ["one", "two"]
]
BODY = {
    "name": "试验",
    "project_id": 1,
    "dataset": json.dumps(
        {
            "id": "q01",
            "family": "family",
            "prompt": "核对件数",
            "input": {"订单": "少一件"},
            "expected": {"状态": "local-only"},
            "should_trigger": True,
        }
    ),
    "original": "---\nname: count\ndescription: count\n---\nSKILL-A",
    "candidate": "---\nname: count\ndescription: count\n---\nSKILL-B",
    "repeats": 2,
    "apis": ["one", "two"],
    "risks": [{"name": "风险", "field": "状态", "kind": "error", "priority": "watch"}],
}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", json.dumps(APIS))
    monkeypatch.setenv("LOOPFORGE_EVAL_LIVE_TOKEN", LIVE)
    for p in APIS:
        monkeypatch.setenv(p["key_env"], "secret-" + p["id"])
    calls = []

    def send(api, data):
        calls.append((api.id, data))
        assert api.key() == "secret-" + api.id
        assert data["model"] == api.model
        assert "local-only" not in str(data) and "风险" not in str(data)
        system, user = data["messages"]
        assert "少一件" in user["content"] and user["role"] == "user"
        assert system["role"] == "system" and system["content"] in (
            "SKILL-A",
            "SKILL-B",
        )
        correct = (
            system["content"] == "SKILL-B"
            if api.id == "one"
            else system["content"] == "SKILL-A"
        )
        return {
            "choices": [
                {"message": {"content": '{"状态":"local-only"}' if correct else '{"状态":"wrong"}'}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }

    monkeypatch.setattr(text, "send", send)
    return calls


def prepare(c, **options):
    r = c.post(AUTO + "preview", json={**BODY, **options})
    assert r.status_code == 200, r.text[:200]
    assert all(v not in r.text for v in ("local-only", "secret-", LIVE, "_KEY"))
    p = r.json()
    assert p["budget"]["requests"] == 8
    return {
        "plan_ids": p["plan_ids"],
        "seals": p["seals"],
        "access_token": LIVE,
        "approve_budget": p["budget"],
    }


def test_spending_ceiling_is_for_whole_batch(site, fake):
    c, factory = site
    original = prepare(c)["approve_budget"]
    required = original["micro_cny"]
    assert "max_micro_cny" not in original
    short = c.post(AUTO + "preview", json={**BODY, "max_micro_cny": required - 1})
    assert short.status_code == 422 and f"¥{required/1e6:.6f}" in short.text
    for amount in [True, 0, -1, 0.5, "1", 2_147_483_648]:
        assert c.post(AUTO + "preview", json={**BODY, "max_micro_cny": amount}).status_code == 422
    data = prepare(c, max_micro_cny=required)
    assert data["approve_budget"] == {**original, "max_micro_cny": required}
    for wrong in [original, {**original, "max_micro_cny": required + 1}]:
        assert c.post(AUTO + "runs", json={**data, "approve_budget": wrong}).status_code == 409
    assert worker.work_once(factory) is None and not fake
    assert c.post(AUTO + "runs", json=data).status_code == 202
    assert c.get(RUN + "/progress").json()["max_micro_cny"] == required
    assert [worker.work_once(factory) for _ in range(2)] == ["completed", "completed"]
    peers = c.get(RUN + "/models").json()
    assert [x["max_micro_cny"] for x in peers] == [required] * 2
    assert sum(x["usage"]["micro_cny"] for x in peers) == 128 < required
    assert len(fake) == 8


def test_spending_ceiling_stops_next_provider_after_reported_overrun(site, fake, monkeypatch):
    c, factory = site
    required = prepare(c)["approve_budget"]["micro_cny"]
    data = prepare(c, max_micro_cny=required)
    assert c.post(AUTO + "runs", json=data).status_code == 202
    original = text.send

    def overrun(api, request):
        reply = original(api, request)
        reply["usage"]["prompt_tokens"] = required
        return reply

    monkeypatch.setattr(text, "send", overrun)
    assert worker.work_once(factory) == "failed"
    assert worker.work_once(factory) == "failed"
    assert len(fake) == 1
    assert c.get(RUN + "/progress").json()["billing"]["micro_cny"] > required
    second = c.get("/api/runs/2/evaluation/progress").json()
    assert second["reason"] == "budget_exhausted" and second["billing"]["requests"] == 0


def test_spending_ceiling_is_verified_again_at_dispatch(site, fake):
    c, factory = site
    data = prepare(c, max_micro_cny=100_000)
    assert c.post(AUTO + "runs", json=data).status_code == 202
    with factory() as db:
        job = db.get(m.EvaluationPlan, data["plan_ids"][0])
        context = {**job.snapshot["context"], "max_micro_cny": 200_000}
        job.snapshot = {**job.snapshot, "context": context}
        db.commit()
    assert worker.work_once(factory) == "failed" and not fake
    assert c.get(RUN + "/progress").json()["reason"] == "plan_changed"


def test_concurrent_charge_includes_other_routes_in_flight(site, fake, monkeypatch):
    c, factory = site
    cap = prepare(c)["approve_budget"]["micro_cny"]
    data = prepare(c, max_micro_cny=cap)
    assert c.post(AUTO + "runs", json=data).status_code == 202
    started, release = Event(), Event()
    original = text.send

    def overlap(api, request):
        reply = original(api, request)
        if api.id == "one":
            started.set()
            assert release.wait(15)
        else:
            # Simulate overbilling while the first model's reservation is pending.
            reply["usage"]["prompt_tokens"] = cap - text.reserve(api, request) + 1
        return reply

    monkeypatch.setattr(text, "send", overlap)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(worker.work_once, factory)
        try:
            assert started.wait(15)
            assert worker.work_once(factory) == "failed"
            rows = c.get(RUN + "/models").json()
            assert rows[0]["usage"]["pending"] == 1
            assert sum(row["usage"]["micro_cny"] for row in rows) > cap
        finally:
            release.set()
        assert first.result() == "failed"
    assert len(fake) == 2 and c.get(RUN + "/progress").json()["reason"] == "budget_exhausted"


def test_multi_api(team, fake):
    c, user, f = team
    catalog = c.get(AUTO + "providers")
    assert (
        catalog.status_code == 200 and "secret-" not in catalog.text and "_KEY" not in catalog.text
    )
    data = prepare(c)
    assert not fake
    assert user.post(AUTO + "runs", json=data).status_code == 404
    assert grant(c, "viewer").status_code == 200
    assert user.post(AUTO + "runs", json=data).status_code == 403
    assert (
        c.post(
            START,
            json={"plan_id": data["plan_ids"][0], "seal": data["seals"][0], "evidence_jsonl": ""},
        ).status_code
        == 409
    )
    for wrong, code in [
        ({"access_token": "bad"}, 403),
        ({"plan_ids": data["plan_ids"][:1]}, 409),
        ({"approve_budget": {"requests": 8, "micro_cny": 1}}, 409),
        ({"seals": []}, 409),
        ({"evidence_jsonl": "a"}, 422),
    ]:
        assert c.post(AUTO + "runs", json={**data, **wrong}).status_code == code
    for _ in range(2):
        r = c.post(AUTO + "runs", json=data)
        assert r.status_code == 202, r.text
        assert r.json()["run_ids"] == [1, 2]
    assert worker.work_once(f) == "completed", c.get(RUN + "/progress").text
    assert worker.work_once(f) == "completed"
    assert worker.work_once(f) is None and len(fake) == 8
    peers = c.get(RUN + "/models").json()
    assert [x["passed"] for x in peers] == [[0, 2], [2, 0]]
    assert [x["usage"]["micro_cny"] for x in peers] == [64, 64]
    assert c.get("/api/evaluations/regressions/source/1").status_code == 409
    for uid in (1, 2):
        result = c.get(f"/api/runs/{uid}/evaluation/export")
        assert result.status_code == 200 and "secret-" not in result.text
        report = result.json()["report"]
        assert report["source"] == "automatic" and report["totals"]["calls"] == 4
        assert report["api_id"] == APIS[uid - 1]["id"]
        assert report["overall"]["V1"]["routing"] is None
        review = c.post(f"/api/evaluations/reviews/{uid}", json={}).json()
        assert review["comparison"]["pairs"][0]["hits"][0]["after"] == (uid == 2)


def test_failure_and_price_change(site, fake, monkeypatch):
    c, f = site
    data = prepare(c)
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", json.dumps([APIS[0], {**APIS[1], "input_cny": 4}]))
    assert c.post(AUTO + "runs", json=data).status_code == 409
    with f() as db:
        assert db.query(m.Run).count() == 0
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", json.dumps(APIS))
    assert c.post(AUTO + "runs", json=data).status_code == 202
    send = text.send

    def fail(api, data):
        if api.id == "one":
            raise ValueError("secret-one")
        return send(api, data)

    monkeypatch.setattr(text, "send", fail)
    assert worker.work_once(f) == "failed"
    assert worker.work_once(f) == "completed"
    assert c.get(RUN).status_code == 409
    peers = c.get(RUN + "/models").json()
    assert peers[0]["usage"]["pending"] == 1 and "passed" not in peers[0]
    assert peers[1]["passed"] == [2, 0]
    assert "secret-one" not in c.get(RUN + "/progress").text


def test_questions_only(site, fake, monkeypatch):
    c, _ = site
    for kind in ("automatic", "review", "replies"):
        r = c.post(EXCEL, content=c.get("/api/evaluations/excel/" + kind).content)
        assert r.status_code == 200, r.text[:80]
        assert r.json()["pairs"] == []
        assert json.loads(r.json()["dataset"])["expected"] == (
            {"数量": 4} if kind == "replies" else {"数量": 4, "状态": "短少"}
        )
    assert c.post(AUTO + "preview", json={**BODY, "apis": ["one", "one"]}).status_code == 422
    assert (
        c.post(AUTO + "preview", json={**BODY, "apis": ["https://example.test"]}).status_code == 422
    )
    data = prepare(c)
    monkeypatch.delenv("ONE_KEY")
    assert c.post(AUTO + "runs", json=data).status_code == 503
    assert not fake


def test_automatic_transport_and_accounting(site, fake, monkeypatch):
    c, f = site
    data = prepare(c)
    assert c.post(AUTO + "runs", json=data).status_code == 202

    def over(api, data):
        return {
            "usage": {"prompt_tokens": 100_000, "completion_tokens": 1},
            "choices": [{"message": {"content": "{}"}}],
        }

    monkeypatch.setattr(text, "send", over)
    assert worker.work_once(f) == "failed"
    p = c.get(RUN + "/progress").json()
    assert p["reason"] == "budget_exhausted" and p["billing"]["requests"] == 1
    assert c.get(RUN).status_code == 409


def test_no_body_in_public_preview(site, fake):
    c, f = site
    data = prepare(c)
    assert c.post(AUTO + "runs", json=data).status_code == 202
    assert worker.work_once(f) == "completed"
    with f() as db:
        p = db.get(m.EvaluationPlan, data["plan_ids"][0])
        assert all(secret not in json.dumps(p.snapshot) for secret in ("secret-one", LIVE))
        charge = db.query(m.EvaluationCharge).filter_by(plan_id=p.id).first()
        charge.settled = {**charge.settled, "cost": 0}
        db.commit()
    assert c.get(RUN).status_code == 409
    assert c.get(RUN + "/models").json()[0]["state"] == "invalid"


def test_compatible_wire_protocol(monkeypatch):
    config = [APIS[0], {**APIS[1], "token_param": "max_completion_tokens"}]
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", json.dumps(config))
    client = httpx.Client
    sent = []

    def reply(request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )
    for p in text.providers().values():
        monkeypatch.setenv(p.key_env, "key-" + p.id)
        msg = text.payload(p, Task("核对件数", "{}", "other"), "current")
        assert text.send(p, msg) == {"ok": True}
        req = sent[-1]
        body = json.loads(req.content)
        assert req.method == "POST" and str(req.url) == p.endpoint
        assert req.headers["Authorization"] == "Bearer key-" + p.id
        assert body[p.token_param] == 1024 and body["messages"][0]["content"] == "current"
        assert text.reserve(p, msg) - text.reserve(p, {**msg, p.token_param: 1000}) == 48
        assert "thinking" not in body
        assert ("temperature" in body) == ("max_tokens" in body) == (p.id == "one")
    assert len(sent) == 2
    for bad in ("http://example.test", "https://key@example.test", "https://example.test:99999"):
        monkeypatch.setenv(
            "LOOPFORGE_EVAL_APIS", json.dumps([{**APIS[0], "endpoint": bad + "/chat/completions"}])
        )
        with pytest.raises(ValueError):
            text.providers()


@pytest.mark.parametrize(
    "grader,ref,answer,tolerance,variants,target",
    [
        ("exact", "通过", "通过", 0, ["V1"], "prompt"),
        ("numeric", "3.1", "3.12", 0.03, ["V0", "V1"], "prompt"),
        (
            "rules",
            {"contains": ["保留"], "excludes": ["保证"]},
            "保留意见",
            0,
            ["V1", "V2"],
            "prompt",
        ),
        ("strict_json", {"状态": "退款"}, '{"状态":"退款"}', 0, ["V0", "V1", "V2"], "skill"),
        ("json", {"a": [1]}, '{"a":[1.0]}', 0, ["V1"], "skill"),
    ],
)
def test_text_contracts(site, fake, monkeypatch, grader, ref, answer, tolerance, variants, target):
    c, f = site
    seen = []

    def reply(api, data):
        messages = data["messages"]
        seen.append(messages)
        assert messages[-1]["role"] == "user" and "少一件" in messages[-1]["content"]
        assert "expected" not in str(messages) and "excludes" not in str(messages)
        if grader in ("exact", "numeric", "rules"):
            assert "JSON" not in str(messages)
        if len(messages) == 2:
            assert messages[0]["role"] == "system"
            assert messages[0]["content"] in (
                ["第一条指令", "第二条指令"]
                if target == "prompt"
                else ["SKILL-A", "SKILL-B"]
            )
        return {
            "choices": [{"message": {"content": answer if len(messages) == 2 else "bad"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    monkeypatch.setattr(text, "send", reply)
    row = {**json.loads(BODY["dataset"]), "expected": ref}
    spec = dict(
        BODY,
        dataset=json.dumps(row),
        target=target,
        grader=grader,
        abs_tol=tolerance,
        baseline="V0" in variants,
        risks=[],
        apis=["one"],
    )
    if target == "prompt":
        spec.update(original="第一条指令", candidate="第二条指令")
    if "V2" not in variants:
        spec.pop("candidate")
    result = c.post(AUTO + "preview", json=spec)
    assert result.status_code == 200, result.text
    p = result.json()
    assert p["variants"] == variants and p["budget"]["requests"] == len(variants) * 2 and not seen
    data = {
        "plan_ids": p["plan_ids"],
        "seals": p["seals"],
        "access_token": LIVE,
        "approve_budget": p["budget"],
    }
    assert c.post(AUTO + "runs", json=data).status_code == 202
    assert worker.work_once(f) == "completed", c.get(RUN + "/progress").text
    r = c.get(RUN + "/export").json()
    assert len(r["trials"]) == len(seen) == 2 * len(variants)
    assert sum(len(x) == 1 for x in seen) == 2 * int("V0" in variants)
    assert r["report"]["grader"] == grader and r["report"]["target"] == target
    assert len(r["comparisons"]) == len(variants) * (len(variants) - 1) // 2
    peer = c.get(RUN + "/models").json()[0]
    assert peer["passed"] == [0 if k == "V0" else 2 for k in variants]
    assert ("fixed" in peer) == (len(variants) > 1)


def test_separate_assessment(team, fake):
    c, user, factory = team
    r = c.post(AUTO + "runs", json=prepare(c))
    assert r.status_code == 202
    assert worker.work_once(factory) == "completed"
    frozen = c.get(RUN + "/export").json()
    path = "/api/evaluations/assessments/1"
    assert user.post(path, json={}).status_code == 404
    assert grant(c, "viewer").status_code == 200
    assert user.post(path, json={}).status_code == 403
    assert grant(c, "reviewer").status_code == 200
    first = user.post(path, json={}).json()
    assert first["reference"]["状态"] == "local-only"
    vote = {
        "trial_id": first["trial_id"],
        "verdict": {
            "subject_sha": first["subject_sha"],
            "rubric": "状态表达是否清晰",
            "reason": "有明确表述",
            "passed": not first["passed"],
        },
    }
    other = {**vote, "trial_id": first["options"][1]["id"]}
    assert user.post(path, json=other).status_code == 409
    saved = user.post(path, json=vote)
    assert saved.status_code == 200, saved.text
    assert saved.json()["summary"]["disagreements"] == 1
    assert user.post(path, json=vote).status_code == 409
    assert c.post(path, json={}).json()["ratings"][0]["reviewer"] == "member"
    assert c.get(RUN + "/export").json() == frozen
