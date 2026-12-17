"""Security and real adapter health-check coverage for the web API."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.router import api_router
from apps.api.app.api.routes import optimization, projects
from apps.api.app.core.database import Base, get_db
from apps.api.app.models import Run
from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
from packages.adapters.protocol import AdapterRequest
from packages.loop_core.llm_client import LLMConfig
from packages.loop_core.runner import LoopRunner
from packages.loop_core.runtime_secrets import (
    clear_run_secrets,
    make_run_secret_ref,
    register_secret,
    resolve_model_api_key,
)


def test_runtime_secret_reference_is_short_lived(monkeypatch):
    reference = make_run_secret_ref(41, "optimizer")
    register_secret(reference, "runtime-only-secret")
    assert resolve_model_api_key({"api_key_ref": reference}) == "runtime-only-secret"

    clear_run_secrets(41)
    monkeypatch.setenv("LOOPFORGE_TEST_SECRET", "environment-secret")
    assert resolve_model_api_key({"api_key_env": "LOOPFORGE_TEST_SECRET"}) == (
        "environment-secret"
    )
    assert resolve_model_api_key({"api_key_ref": reference}) == ""
    assert resolve_model_api_key({"api_key": "legacy-plaintext"}) == ""


def test_web_run_persists_only_secret_references(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(optimization, "SessionLocal", session_factory)
    monkeypatch.setattr(optimization, "_run_in_background", lambda run_id: None)

    submitted_secret = "request-only-credential"
    response = asyncio.run(
        optimization.run_optimization_now(
            optimization.RunRequest(
                project_name="security-test",
                task_name="security-test",
                prompt_content="Classify the input.",
                test_cases=[
                    optimization.TestCaseInput(
                        question="hello",
                        expected_answer="greeting",
                    )
                ],
                llm={"api_key": submitted_secret},
                test_llm={"api_key": submitted_secret},
            )
        )
    )

    db = session_factory()
    try:
        run = db.query(Run).filter(Run.id == response["run_id"]).one()
        serialized = json.dumps(run.run_config)
        assert submitted_secret not in serialized
        assert "api_key" not in run.run_config["gepa_model"]
        assert run.run_config["gepa_model"]["api_key_ref"].startswith("run:")

        runner = LoopRunner(session_factory)
        assert runner._load_llm_config(run.run_config).api_key == submitted_secret
        assert runner._load_test_llm_config(run.run_config).api_key == submitted_secret
    finally:
        clear_run_secrets(response["run_id"])
        db.close()
        engine.dispose()


def test_real_demo_persists_environment_reference_only(monkeypatch):
    from scripts import run_demo_real

    key_env = "LOOPFORGE_GEPA_MODEL_API_KEY"
    secret = "demo-test-credential"
    monkeypatch.setenv(key_env, secret)
    monkeypatch.setenv("LOOPFORGE_GEPA_MODEL_API_BASE", "https://target.invalid/v1")
    monkeypatch.setenv("LOOPFORGE_GEPA_MODEL_NAME", "demo-model")
    engine = create_engine("sqlite://")
    monkeypatch.setattr(run_demo_real, "create_engine", lambda *_args, **_kwargs: engine)
    runs_checked = []

    async def inspect_persisted_run(runner, run_id):
        with runner.db_session_factory() as db:
            run = db.get(Run, run_id)
            model_config = run.run_config["gepa_model"]
            assert model_config["api_key_env"] == key_env
            assert model_config["api_base"] == "https://target.invalid/v1"
            assert "api_key" not in model_config
            assert secret not in json.dumps(run.run_config)
            assert runner._load_llm_config(run.run_config).api_key == secret
            runs_checked.append(run_id)
        return {}

    monkeypatch.setattr(LoopRunner, "execute", inspect_persisted_run)
    asyncio.run(run_demo_real.main())
    assert len(runs_checked) == 1


class _FakeQuery:
    def __init__(self, project):
        self.project = project

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.project


class _FakeDb:
    def __init__(self, project):
        self.project = project

    def query(self, _model):
        return _FakeQuery(self.project)


class _FakeAdapter:
    capabilities: ClassVar[dict[str, bool]] = {"traces": True, "usage": True}

    def __init__(self, healthy):
        self.healthy = healthy
        self.closed = False

    async def health_check(self):
        return self.healthy

    async def close(self):
        self.closed = True


def _project():
    return SimpleNamespace(
        id=9,
        adapter_type="http_api",
        adapter_config={"url": "https://target.invalid/health"},
        target_model_provider=None,
        target_model_name=None,
        target_model_config=None,
    )


@pytest.mark.asyncio
async def test_routes_inject_db_and_keep_optional_parameters(monkeypatch):
    app = FastAPI()
    app.include_router(api_router)
    app.dependency_overrides[get_db] = lambda: _FakeDb(_project())
    monkeypatch.setattr(
        projects, "_create_adapter_for_connection", lambda *_: _FakeAdapter(healthy=True)
    )

    paths = app.openapi()["paths"]
    params = paths["/api/tasks"]["get"]["parameters"]
    assert [(p["name"], p["required"]) for p in params] == [("project_id", False)]
    for path in paths.values():
        for operation in path.values():
            assert all(p["name"] != "db" for p in operation.get("parameters", []))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/projects/9/connection-test")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_connection_test_calls_adapter_and_closes_it(monkeypatch):
    adapter = _FakeAdapter(healthy=True)
    monkeypatch.setattr(
        projects,
        "_create_adapter_for_connection",
        lambda project, llm_config: adapter,
    )

    result = asyncio.run(projects.test_connection(9, db=_FakeDb(_project())))

    assert result["status"] == "ok"
    assert result["adapter_type"] == "http_api"
    assert adapter.closed is True


def test_connection_test_reports_failed_probe_and_still_closes(monkeypatch):
    adapter = _FakeAdapter(healthy=False)
    monkeypatch.setattr(
        projects,
        "_create_adapter_for_connection",
        lambda project, llm_config: adapter,
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(projects.test_connection(9, db=_FakeDb(_project())))

    assert exc_info.value.status_code == 502
    assert adapter.closed is True


def test_llm_classifier_health_check_performs_a_model_call(monkeypatch):
    adapter = LLMClassifierAdapter(LLMConfig(api_key="ephemeral"))
    calls = []

    async def successful_chat(*args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(adapter.llm, "chat", successful_chat)
    assert asyncio.run(adapter.health_check()) is True
    assert len(calls) == 1
    assert calls[0][1]["max_retries"] == 1

    async def failed_chat(*args, **kwargs):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(adapter.llm, "chat", failed_chat)
    assert asyncio.run(adapter.health_check()) is False


@pytest.mark.asyncio
async def test_classifier_errors_do_not_expose_provider_credentials(monkeypatch, caplog):
    adapter = LLMClassifierAdapter(LLMConfig())

    async def failed_chat(*_args, **_kwargs):
        raise RuntimeError("https://target.invalid?token=credential-value")

    monkeypatch.setattr(adapter.llm, "chat", failed_chat)
    request = AdapterRequest("run", "case", "prompt", "Classify.", {"question": "hello"})
    response = await adapter.execute(request)

    assert response.is_error
    assert response.error == "RuntimeError: classifier request failed"
    assert "credential-value" not in caplog.text

