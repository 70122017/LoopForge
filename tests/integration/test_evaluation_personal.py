"""Personal credentials, authenticated model selection and an offline network boundary."""

import json
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet

from apps.api.app import access
from apps.api.app import models as m
from apps.api.app import personal_models as pm
from apps.worker import evaluations as worker
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_access import team as team_fixture
from tests.integration.test_evaluation_auto import APIS, AUTO, BODY, LIVE
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture
team = team_fixture
URL = AUTO + "personal"
KEY = "private-personal-key"
ENTRY = {
    "label": "我的服务",
    "base_url": "https://gateway.example.test/v1/",
    "api_key": KEY,
    "models": ["alpha", "org/beta"],
}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOPFORGE_MODEL_VAULT_KEY", raising=False)
    monkeypatch.delenv("LOOPFORGE_EVAL_LIVE_TOKEN", raising=False)
    seen = []

    def exchange(url, key, data=None):
        assert key == KEY
        seen.append((url, data))
        if data is None:
            return {"data": [{"id": "alpha"}]}
        assert "local-only" not in str(data)
        return {
            "choices": [{"message": {"content": '{"状态":"local-only"}'}}],
            "usage": {"prompt_tokens": 21, "completion_tokens": 4},
        }

    monkeypatch.setattr(pm, "exchange", exchange)
    return seen


def add(c, **settings):
    c.base_url = "https://testserver"
    r = c.post(URL, json={**ENTRY, **settings})
    assert r.status_code == 201 and KEY not in r.text, r.text[:120]
    return [x["id"] for x in r.json()]


def preview(c, ids):
    r = c.post(AUTO + "preview", json={**BODY, "apis": ids})
    assert r.status_code == 200 and KEY not in r.text, r.text[:120]
    p = r.json()
    return {"plan_ids": p["plan_ids"], "seals": p["seals"], "approve_budget": p["budget"]}


def test_price_required_for_capped_batch(site, offline):
    c, factory = site
    no_price = add(c, models=["alpha"])
    priced = add(c, models=["beta"], input_cny=1, output_cny=2)
    rejected = c.post(
        AUTO + "preview",
        json={**BODY, "apis": priced + no_price, "max_micro_cny": 1_000_000},
    )
    assert rejected.status_code == 422 and "单价" in rejected.text
    with factory() as db:
        assert not db.query(m.EvaluationPlan).count()
    accepted = c.post(AUTO + "preview", json={**BODY, "apis": priced, "max_micro_cny": 1_000_000})
    assert accepted.status_code == 200 and not offline
    p = accepted.json()
    assert p["budget"]["max_micro_cny"] == 1_000_000
    data = {"plan_ids": p["plan_ids"], "seals": p["seals"], "approve_budget": p["budget"]}
    # Refusing the cap cannot claim a temporary credential, or silently switch to another one.
    higher = {**data, "approve_budget": {**p["budget"], "max_micro_cny": 2_000_000}}
    assert c.post(AUTO + "runs", json=higher).status_code == 409
    assert {api["id"] for api in c.get(AUTO + "providers").json()} >= set(no_price + priced)
    assert c.post(AUTO + "runs", json=data).status_code == 202
    assert worker.work_once(factory) == "completed" and len(offline) == 4
    assert {payload["model"] for _, payload in offline} == {"beta"}


def test_private_batch(team, offline, tmp_path):
    admin, user, f = team
    assert grant(admin, "editor").is_success
    ids = add(user)
    assert len(ids) == 2 and not offline
    assert (tmp_path / ".config/loopforge/model-vault.key").stat().st_mode & 0o777 == 0o600
    assert ids[0] not in admin.get(AUTO + "providers").text
    assert KEY not in user.get(AUTO + "providers").text
    assert admin.post(URL + "/" + ids[0] + "/probe").status_code == 404
    assert admin.post(URL + "/" + ids[0] + "/remove").status_code == 404
    assert admin.post(AUTO + "preview", json={**BODY, "apis": ids}).status_code == 422
    assert user.post(URL + "/" + ids[0] + "/probe").json() == {"listed": True}
    assert offline.pop() == ("https://gateway.example.test/v1/models", None)
    data = preview(user, ids)
    again = preview(user, ids)
    assert data["approve_budget"] == {"requests": 8, "micro_cny": 0}
    assert admin.post(AUTO + "runs", json=data).status_code == 403
    assert user.post(AUTO + "runs", json=data).status_code == 202
    assert user.post(AUTO + "runs", json=data).status_code == 202
    assert user.post(AUTO + "runs", json=again).status_code == 409
    assert not offline
    with f() as db:
        for row in db.query(pm.Record):
            assert KEY not in str(vars(row))
        assert db.query(pm.Record).count() == 2
        assert all(KEY not in str(j.snapshot) for j in db.query(m.EvaluationPlan))
    for i in [1, 2]:
        result = worker.work_once(f)
        url = f"/api/runs/{i}/evaluation"
        assert result == "completed", user.get(url + "/progress").text
        report = user.get(url + "/export")
        assert KEY not in report.text and report.status_code == 200, report.text[:100]
        assert report.json()["report"]["totals"]["micro_cny"] is None
        assert user.get(url + "/progress").json()["billing"]["micro_cny"] is None
    assert len(offline) == 8 and {d["model"] for _, d in offline} == set(ENTRY["models"])
    with f() as db:
        assert not db.query(pm.Record).count()
        assert all(KEY not in r.message for r in db.query(m.RunLog))


def test_saved_mixed_and_revocation(site, offline, monkeypatch):
    c, f = site
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", json.dumps(APIS))
    monkeypatch.setenv("LOOPFORGE_EVAL_LIVE_TOKEN", LIVE)
    monkeypatch.setenv("ONE_KEY", "team-only")
    ids = add(c, save=True, input_cny=1, output_cny=2)
    both = preview(c, ids + ["one"])
    assert c.post(AUTO + "runs", json=both).status_code == 403
    assert c.post(AUTO + "runs", json={**both, "access_token": LIVE}).status_code == 202
    assert worker.work_once(f) == "completed"
    assert c.get("/api/runs/1/evaluation/models").json()[0]["usage"]["micro_cny"] == 116
    assert ids[0] in c.get(AUTO + "providers").text
    assert c.post(URL + "/" + ids[1] + "/remove").is_success
    assert worker.work_once(f) == "failed" and len(offline) == 4
    assert c.get("/api/runs/2/evaluation/progress").json()["reason"] == "credential_unavailable"
    assert offline[0][1]["model"] == "alpha"


def test_expiry_binding_and_bad_vault(site, offline, monkeypatch):
    c, f = site
    ids = add(c)
    with f() as db:
        first, second = [db.get(pm.Record, k) for k in ids]
        first.encrypted = second.encrypted
        second.expires = access.now() - timedelta(seconds=2)
        db.commit()
    assert ids[1] not in c.get(AUTO + "providers").text
    assert c.post(URL + "/" + ids[0] + "/probe").status_code == 422
    with f() as db:
        assert pm.purge(db) == 1
        db.commit()
    ids = add(c, save=True)
    data = preview(c, ids)
    monkeypatch.setenv("LOOPFORGE_MODEL_VAULT_KEY", Fernet.generate_key().decode())
    assert c.post(AUTO + "runs", json=data).status_code == 409
    assert not offline


def test_invalid_and_no_echo(site, offline, monkeypatch):
    c, f = site
    assert c.post(URL, json=ENTRY).status_code == 400
    c.base_url = "https://testserver"
    for addr in (
        "http://host.test",
        "https://127.0.0.1",
        "https://internal.local",
        "https://[::1]",
        "https://a.test/?key=" + KEY,
        "https://user@host.test/v1",
        "https://host.test/../bad",
        "https://169.254.169.254",
    ):
        r = c.post(URL, json={**ENTRY, "base_url": addr})
        assert r.status_code == 422 and KEY not in r.text
    uid = add(c)[0]
    data = preview(c, [uid])
    assert c.post(AUTO + "runs", json=data).status_code == 202
    monkeypatch.setattr(
        pm,
        "exchange",
        lambda *a: {
            "choices": [{"message": {"content": KEY}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        },
    )
    assert worker.work_once(f) == "failed"
    assert KEY not in c.get("/api/runs/1/evaluation/progress").text
    with f() as db:
        assert db.get(pm.Record, uid) is None


def test_safe_transport(monkeypatch):
    # Restore transport replaced by the autouse fixture without enabling outbound I/O.
    calls = []

    def respond(req):
        calls.append(req)
        return httpx.Response(302, headers={"location": "https://elsewhere.test/"})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )

    def resolve(*ips):
        monkeypatch.setattr(
            pm.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", (ip, 443)) for ip in ips]
        )

    for bad in (
        "127.0.0.1",
        "::1",
        "192.168.0.2",
        "::ffff:127.0.0.1",
        "100.64.0.1",
        "fe80::1",
        "224.0.0.5",
    ):
        resolve("1.1.1.1", bad)
        with pytest.raises(ValueError):
            transport(ENTRY["base_url"], KEY)
    assert not calls
    resolve("1.1.1.1")
    with pytest.raises(ValueError):
        transport(ENTRY["base_url"], KEY)
    assert len(calls) == 1 and calls[0].url.host == "1.1.1.1"
    assert calls[0].extensions["sni_hostname"] == calls[0].headers["host"] == "gateway.example.test"
    assert calls[0].headers["authorization"] == "Bearer " + KEY


transport = pm.exchange


def test_admin_password_reset_removes_old_keys(team, offline):
    admin, user, f = team
    assert grant(admin, "editor").is_success
    ids = add(user, save=True)
    assert user.post(AUTO + "runs", json=preview(user, ids)).is_success
    assert admin.patch("/api/auth/users/2", json={"password": "new-test-password"}).is_success
    with f() as db:
        assert db.query(pm.Record).count() == 0
    assert worker.work_once(f) == "failed" and not offline


def test_separate_worker_process(tmp_path):
    # Each process imports a fresh app and local vault, with absolutely no network.
    import os
    import subprocess
    import sys

    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "LOOPFORGE_DATABASE_URL": "sqlite:///" + str(tmp_path / "jobs.db"),
    }
    start = """
import socket
def deny(*a,**kw):
    raise RuntimeError("offline")
socket.socket.connect=deny
from apps.api.app.core.database import Base,SessionLocal,engine
from apps.api.app import personal_models as pm
from apps.worker.evaluations import work_once
"""
    submit = """
from fastapi.testclient import TestClient
from apps.api.app.main import app
from tests.site_login import sign_in
from tests.integration.test_evaluation_personal import add,preview,AUTO
Base.metadata.create_all(engine)
c=TestClient(app,base_url='https://testserver')
sign_in(c,SessionLocal)
assert c.post("/api/projects",json={"name":"offline"}).is_success
data=preview(c,add(c))
assert c.post(AUTO+"runs",json=data).is_success
"""
    consume = """
from tests.integration.test_evaluation_personal import KEY
def fake(url,key,data):
    assert key==KEY
    return {"choices":[{"message":{"content":"{}"}}],"usage":{"prompt_tokens":10,"completion_tokens":4}}
pm.exchange=fake
assert work_once()=="completed"
assert work_once()=="completed"
with SessionLocal() as db:
    assert not db.query(pm.Record).count()
"""
    for code in [submit, consume]:
        subprocess.run([sys.executable, "-B", "-c", start + code], env=env, check=True, timeout=30)
