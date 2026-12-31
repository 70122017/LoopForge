"""V4. Exercise the deployed router, real cookies and SQLite, no model or network."""

import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apps.api.app import access
from apps.api.app import models as m
from apps.api.app.accounts import bootstrap
from apps.api.app.main import app
from apps.worker.evaluations import work_once
from tests.integration.test_evaluation_jobs import PREVIEW, START, prep, queue, request_body
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture
AUTH = "/api/auth"
MEM = AUTH + "/projects/1/members"
USERS = AUTH + "/users"
PW = "unique-test-password"


def login(c, name="member", pw=PW):
    return c.post(AUTH + "/login", json={"username": name, "password": pw})


def grant(c, role, user="member", url=MEM):
    return c.post(url, json={"role": role, "username": user})


@pytest.fixture
def team(site, monkeypatch):
    monkeypatch.delenv("LOOPFORGE_EVAL_REVIEWERS", raising=False)
    admin, factory = site
    assert admin.post(USERS, json={"username": "member", "password": PW}).status_code == 201
    with TestClient(app) as client:
        assert login(client).status_code == 200
        yield admin, client, factory


def test_no_anonymous_business_endpoints(site):
    with TestClient(app) as c:
        for path, methods in app.openapi()["paths"].items():
            if not path.startswith("/api/") or path in {AUTH + "/login", AUTH + "/logout"}:
                continue
            for method in methods:
                r = c.request(method, re.sub(r"{[^}]*}", "1", path), json={})
                assert r.status_code == 401, (method, path, r.text[:80])
        assert c.get("/evaluations").status_code == 401
        assert c.get("/api/runs/p2-reliability-02/evaluation/export").status_code == 401


def test_login_session_and_revocation(team):
    admin, c, factory = team
    me = c.get(AUTH + "/me")
    assert me.json()["roles"] == {} and me.headers["cache-control"] == "no-store"
    assert c.get(USERS).status_code == c.get(AUTH + "/changes").status_code == 403
    assert c.patch(USERS + "/2", json={"can_create": True}).status_code == 403
    assert admin.patch(USERS + "/1", json={"enabled": False}).status_code == 403
    assert admin.post(USERS, json={"username": "member", "password": PW}).status_code == 409
    invalid = admin.post(USERS, json={"username": "bad user", "password": PW, "admin": True})
    assert invalid.status_code == 422 and PW not in invalid.text
    assert (
        c.post(
            "/api/projects",
            json={"name": "wrong-session"},
            headers={"X-LoopForge-Session": admin.get(AUTH + "/me").json()["scope"]},
        ).status_code
        == 401
    )
    assert (
        c.post(AUTH + "/logout", headers={"Origin": "https://another.invalid"}).status_code == 403
    )
    assert (
        admin.patch(
            USERS + "/2", headers={"Sec-Fetch-Site": "cross-site"}, json={"enabled": False}
        ).status_code
        == 403
    )
    raw = c.cookies[access.COOKIE]
    with factory() as db:
        assert db.get(m.SiteSession, raw) is None
        assert db.get(m.SiteSession, access.digest(raw)).user_id == 2
        assert PW not in db.get(m.SiteUser, 2).password_hash
        with pytest.raises(ValueError):
            bootstrap(db, "again", PW)
    assert c.post(AUTH + "/logout").status_code == 200
    c.cookies.set(access.COOKIE, raw, domain="testserver.local")
    assert c.get("/api/projects").status_code == 401
    assert login(c, pw="wrong").status_code == 401
    cookie = login(c).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert admin.patch(USERS + "/2", json={"enabled": False}).status_code == 200
    assert c.get(AUTH + "/me").status_code == 401 and login(c).status_code == 401
    assert admin.patch(USERS + "/2", json={"enabled": True}).status_code == 200
    assert c.get(AUTH + "/me").status_code == 401
    assert login(c).status_code == 200
    assert admin.patch(USERS + "/2", json={"password": PW + "2"}).status_code == 200
    assert c.get(AUTH + "/me").status_code == 401
    assert login(c).status_code == 401 and login(c, pw=PW + "2").status_code == 200
    assert (
        c.post(AUTH + "/password", json={"previous": PW + "2", "password": PW + "3"}).status_code
        == 200
    )
    assert c.get(AUTH + "/me").status_code == 401
    assert PW not in admin.get(AUTH + "/changes").text


def test_role_lifecycle_and_project_creation(team):
    a, c, _db = team
    assert c.get("/api/projects").json() == []
    assert c.post("/api/projects", json={"name": "denied"}).status_code == 403
    assert c.get(MEM).status_code == 404
    assert grant(a, "viewer").status_code == 200
    assert grant(c, "manager").status_code == 403
    assert c.get("/api/projects/1").status_code == 200
    assert c.post(PREVIEW, json=request_body()).status_code == 403
    assert c.post("/api/projects/1/connection-test").status_code == 403
    assert c.post("/api/optimization/run", json={}).status_code == 403
    assert grant(a, "reviewer").status_code == 200
    assert c.post(PREVIEW, json=request_body()).status_code == 403
    assert grant(a, "editor").status_code == 200
    data = request_body()
    del data["project_id"]
    assert c.post(PREVIEW, json={**data, "new_project": "blocked"}).status_code == 403
    assert a.patch(USERS + "/2", json={"can_create": True}).status_code == 200
    assert c.post(PREVIEW, json={**data, "new_project": "own"}).status_code == 200
    assert c.get(AUTH + "/me").json()["roles"] == {"1": "editor", "2": "manager"}
    url = AUTH + "/projects/2/members"
    assert grant(c, "remove", url=url).status_code == 403
    assert a.post(USERS, json={"username": "second", "password": PW}).status_code == 201
    assert grant(c, "manager", "second", url).status_code == 403
    assert grant(c, "viewer", "second", url).status_code == 200
    assert grant(c, "remove", "second", url).status_code == 200
    assert c.post("/api/projects", json={"name": "own2"}).status_code == 200
    assert c.get(AUTH + "/me").json()["roles"]["3"] == "manager"


def test_project_boundaries_and_ids(team):
    a, c, factory = team
    base = queue(a)
    assert work_once(factory) == "completed"
    assert a.post("/api/projects", json={"name": "B"}).json()["id"] == 2
    assert grant(a, "editor", url=AUTH + "/projects/2/members").status_code == 200
    assert [p["id"] for p in c.get("/api/projects").json()] == [2]
    for url in ["/api/tasks", "/api/tasks?project_id=1", "/api/runs"]:
        assert c.get(url).json() == []
    for path, methods in app.openapi()["paths"].items():
        if "{run_id}" not in path:
            continue
        for method in methods:
            if path.endswith(("/start", "/resume")):
                continue
            url = re.sub(r"{[^}]*}", "1", path)
            r = c.request(method, url, json={})
            assert r.status_code == 404, (method, url, r.text[:90])
    assert c.get("/api/projects/1").status_code == 404
    assert c.get("/api/tasks/1").status_code == 404
    assert c.post("/api/datasets/1/derive").status_code == 404
    assert c.post(PREVIEW, json=request_body()).status_code == 404
    data = {"project_id": 1, "artifact_type": "skill", "name": "B task"}
    assert c.post("/api/tasks", json=data).status_code == 404
    assert c.post("/api/runs/1/runs", json={"run_label": "bad"}).status_code == 404
    t = c.post("/api/tasks", json={**data, "project_id": 2}).json()["id"]
    assert (
        c.post(
            f"/api/runs/{t}/runs", json={"run_label": "bad", "start_artifact_version_id": 1}
        ).status_code
        == 404
    )
    assert c.post(f"/api/runs/{t}/runs", json={"run_label": "ok"}).status_code == 200
    assert [r["task_id"] for r in c.get("/api/runs").json()] == [t]
    assert grant(a, "viewer").status_code == 200
    assert c.get(base + "/export").status_code == 200
    assert c.delete("/api/runs/1").status_code == 403
    assert c.post("/api/runs/1/start").status_code == 403
    assert c.post("/api/datasets/1/derive").status_code == 403
    assert c.post("/api/evaluations/reviews/1", json={}).status_code == 403
    with factory() as db:
        req = SimpleNamespace(
            path_params={"run_id": 1},
            state=SimpleNamespace(
                actor=access.identity(db, access.digest(c.cookies[access.COOKIE])), project_id=1
            ),
        )
        engine = db.get_bind()
    assert access.stream_allowed(engine, req)
    assert grant(a, "remove").status_code == 200
    assert not access.stream_allowed(engine, req)
    assert c.get(base + "/export").status_code == 404
    assert a.get(base + "/export").status_code == 200


def test_submission_and_queued_revocation(team):
    a, c, factory = team
    assert grant(a, "editor").status_code == 200
    body = prep(c)
    assert grant(a, "remove").status_code == 200
    assert c.post(START, json=body).status_code == 404
    assert grant(a, "viewer").status_code == 200
    assert c.post(START, json=body).status_code == 403
    assert grant(a, "editor").status_code == 200
    result = c.post(START, json=body)
    assert result.status_code == 202
    assert grant(a, "reviewer").status_code == 200
    assert work_once(factory) == "failed"
    assert a.get(result.json()["progress"]).json()["reason"] == "permission_revoked"


def test_approval_bound_to_session(team, monkeypatch):
    a, c, factory = team
    data = request_body()
    data["files"]["SKILL.v2.md"] = data["files"]["SKILL.md"] + "\ncheck"
    info = a.post(PREVIEW, json=data).json()
    answers = "\n".join(json.dumps({**row, "answer": "{}"}) for row in info["template"])
    r = a.post(
        START, json={"plan_id": info["plan_id"], "seal": info["seal"], "evidence_jsonl": answers}
    )
    assert r.status_code == 202 and work_once(factory) == "completed"
    url = "/api/evaluations/reviews/1"
    assert grant(a, "editor").status_code == 200
    assert c.post(url, json={}).status_code == 403
    assert grant(a, "reviewer").status_code == 200
    meta = c.post(url, json={}).json()
    decision = {"binding": meta["binding"], "decision": "hold", "reason": "check", "revision": 0}
    assert c.post(url, json={**decision, "reviewer": "甲"}).status_code == 422
    assert c.post(url, json=decision).json()["history"][0]["reviewer"] == "member"
    monkeypatch.setenv("LOOPFORGE_EVAL_REVIEWERS", '{"other":{"token":"test","projects":[1]}}')
    assert c.post(url, json={"token": "test"}).status_code == 403
    assert c.post(url, json={}).status_code == 403
    monkeypatch.setenv("LOOPFORGE_EVAL_REVIEWERS", "invalid")
    assert c.post(url, json={}).status_code == 403
    assert a.delete("/api/runs/1").status_code == 409


def test_expired_and_throttled_sessions(team):
    from datetime import timedelta

    a, c, factory = team
    with factory() as db:
        token = access.digest(c.cookies[access.COOKIE])
        db.get(m.SiteSession, token).expires = access.now() - timedelta(seconds=1)
        db.commit()
    assert c.get(AUTH + "/me").status_code == 401
    for _ in range(5):
        assert login(c, pw="wrong").status_code == 401
    assert login(c).status_code == 429
    assert a.patch(USERS + "/2", json={"password": PW + "new"}).status_code == 200
    with TestClient(app, base_url="https://testserver") as secure:
        result = login(secure, pw=PW + "new")
        assert result.status_code == 200
        assert "secure" in result.headers["set-cookie"].lower()
        assert secure.get(AUTH + "/me").status_code == 200


def test_unassigned_legacy_rows_and_pagination(team):
    a, c, factory = team
    assert grant(a, "viewer").status_code == 200
    # Preserve admin visibility of an older run whose parent task went missing.
    from sqlalchemy import text

    with factory() as db:
        db.execute(text("PRAGMA foreign_keys=OFF"))
        db.add(m.Run(task_id=900, run_label="legacy-orphan"))
        db.commit()
        db.execute(text("PRAGMA foreign_keys=ON"))
    assert a.get("/api/runs").json()[0]["run_label"] == "legacy-orphan"
    assert c.get("/api/runs").json() == []
    assert c.get("/api/runs/1").status_code == 404
    assert a.post("/api/projects", json={"name": "hidden"}).status_code == 200
    for pid in [1, 2]:
        task = a.post(
            "/api/tasks", json={"project_id": pid, "name": "task", "artifact_type": "skill"}
        ).json()["id"]
        with factory() as db:
            db.add_all(
                m.Run(task_id=task, run_label=f"pid{pid}") for _ in range(1 if pid == 1 else 51)
            )
            db.commit()
    assert [r["run_label"] for r in c.get("/api/runs").json()] == ["pid1"]
    assert len(a.get("/api/runs").json()) == 50


def test_cancel_missing_submitter_before_worker(team):
    a, c, factory = team
    assert grant(a, "editor").status_code == 200
    base = queue(c)
    with factory() as db:
        db.query(m.EvaluationRequester).delete()
        db.commit()
    assert work_once(factory) == "failed"
    assert a.get(base + "/progress").json()["reason"] == "permission_revoked"


def test_upgrade_old_database_and_prevent_anonymous_takeover(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from apps.api.app.core.database import Base, get_db

    engine = create_engine(f"sqlite:///{tmp_path}/upgrade.db")
    new_tables = {
        cls.__table__
        for cls in (
            m.SiteUser,
            m.SiteSession,
            m.EvaluationRequester,
            m.ProjectMember,
            m.AccessChange,
        )
    }
    Base.metadata.create_all(
        engine, tables=[t for t in Base.metadata.tables.values() if t not in new_tables]
    )
    factory = sessionmaker(engine)
    with factory() as db:
        db.add(m.Project(name="existing"))
        db.commit()
    Base.metadata.create_all(engine)

    def session():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    with TestClient(app) as c:
        assert c.post(USERS, json={"username": "member", "password": PW}).status_code == 401
        assert login(c).status_code == 401
        with factory() as db:
            bootstrap(db, "local", PW)
        assert login(c, "local").status_code == 200
        assert c.get("/api/projects").json()[0]["name"] == "existing"
        assert c.get(MEM).json() == []
        assert c.post(USERS, json={"username": "member", "password": PW}).status_code == 201
        with TestClient(app) as other:
            assert login(other).status_code == 200
            assert other.get("/api/projects/1").status_code == 404
            assert grant(c, "viewer").status_code == 200
            assert other.get("/api/projects/1").json()["name"] == "existing"
    engine.dispose()


def test_role_revoked_between_simulated_reservations(team, tmp_path, monkeypatch):
    from apps.api.app import evaluation_online as online
    from apps.worker.evaluations import claim
    from packages.evaluation.archives import InvalidArchive
    from tests.integration.test_evaluation_dispatch import preview

    admin, c, factory = team
    monkeypatch.setattr(online, "ready", lambda: True)
    monkeypatch.setattr(online, "credentials", lambda: ("local-stub", "test-only"))
    monkeypatch.setattr(online, "send", lambda _: pytest.fail("external request"))
    assert admin.patch(USERS + "/2", json={"can_create": True}).status_code == 200
    confirmation = preview(c, budget=4)
    assert c.post(START, json=confirmation).status_code == 202
    with factory() as db:
        claim(db)
        job = db.query(m.EvaluationPlan).one()
        pid = job.project_id
        db.expunge(job)
    calls = []

    def stub(payload):
        calls.append(payload)
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 1}}

    ledger = online.Ledger(tmp_path / "text", job, "text", factory)
    ledger.invoke(stub, "text", "case", {})
    assert grant(admin, "viewer", url=f"{AUTH}/projects/{pid}/members").status_code == 200
    with pytest.raises(InvalidArchive):
        ledger.invoke(stub, "text", "case", {})
    assert len(calls) == 1
    with factory() as db:
        assert db.query(m.EvaluationCharge).count() == 1
