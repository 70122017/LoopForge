"""An explicit loopback workspace uses a separate, unprivileged browser session."""

from fastapi.testclient import TestClient

from apps.api.app import access
from apps.api.app.main import app
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture
ME = "/api/auth/me"
HOST = "http://127.0.0.1:8017"


def browser(host="127.0.0.1"):
    return TestClient(app, base_url=HOST, client=(host, 51234))


def test_local_browser_isolation(site, monkeypatch):
    admin, _ = site
    one, two = browser(), browser()
    assert one.get(ME).status_code == 401
    one.cookies.set(access.COOKIE, admin.cookies[access.COOKIE])
    assert one.get(ME).json()["admin"]
    monkeypatch.setenv("LOOPFORGE_LOCAL_WORKSPACE", "1")
    a = one.get(ME)
    assert "HttpOnly" in a.headers["set-cookie"]
    assert a.json()["local"] and not a.json()["admin"]
    assert a.json() == one.get(ME).json()
    assert two.get(ME).json()["id"] != a.json()["id"]
    assert one.get("/api/projects").json() == []
    pid = one.post("/api/projects", json={"name": "Mine"}).json()["id"]
    assert one.get(ME).json()["roles"] == {str(pid): "manager"}
    assert two.get("/api/projects").json() == []
    assert two.get(f"/api/projects/{pid}").status_code == 404
    assert one.get("/api/auth/users").status_code == 403
    assert one.post("/api/auth/login", json={}).status_code == 403
    assert one.get("/evaluations", follow_redirects=False).status_code == 307
    assert one.get(ME, headers={"host": "some.example"}).status_code == 403
    assert one.get(ME, headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    assert browser("192.0.2.1").get(ME).status_code == 403
    monkeypatch.delenv("LOOPFORGE_LOCAL_WORKSPACE")
    assert one.get(ME).json()["admin"]
    assert two.get(ME).status_code == 401
