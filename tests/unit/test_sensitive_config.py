"""Credential persistence and error-redaction regression coverage."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.app.api.routes import projects
from packages.adapters.http_adapter import HttpAdapter, HttpAdapterConfig
from packages.adapters.protocol import AdapterRequest
from packages.loop_core.llm_client import LLMConfig
from packages.loop_core.runner import LoopRunner
from packages.loop_core.sensitive_config import (
    find_sensitive_config_paths,
    redact_sensitive_config,
    scrub_sensitive_config,
)


def test_sensitive_config_helpers_preserve_references_and_remove_values():
    config = {
        "api_key": "credential-value",
        "api_key_env": "TARGET_API_KEY",
        "headers": {"Authorization": "Bearer credential-value", "X-Trace": "ok"},
        "nested": [{"password": "credential-value"}],
        "max_tokens": 100,
    }

    assert find_sensitive_config_paths(config) == [
        "api_key",
        "headers.Authorization",
        "nested[0].password",
    ]

    scrubbed, removed = scrub_sensitive_config(config)
    assert removed == 3
    assert scrubbed == {
        "api_key_env": "TARGET_API_KEY",
        "headers": {"X-Trace": "ok"},
        "nested": [{}],
        "max_tokens": 100,
    }

    redacted = redact_sensitive_config(config)
    serialized = json.dumps(redacted)
    assert "credential-value" not in serialized
    assert redacted["api_key"] == "[REDACTED]"


def test_create_project_rejects_persisted_credentials():
    request = projects.CreateProjectRequest(
        name="unsafe",
        adapter_config={"headers": {"Authorization": "Bearer private"}},
    )

    with pytest.raises(HTTPException) as exc_info:
        db = SimpleNamespace(info={"actor": SimpleNamespace(admin=True)})
        asyncio.run(projects.create_project(request, db=db))

    assert exc_info.value.status_code == 422
    assert "headers.Authorization" in exc_info.value.detail
    assert "Bearer private" not in exc_info.value.detail


def test_get_project_recursively_redacts_legacy_credentials():
    project = SimpleNamespace(
        id=7,
        name="legacy",
        description="",
        adapter_type="http_api",
        adapter_config={"headers": {"Authorization": "Bearer private"}},
        target_model_provider=None,
        target_model_name=None,
        created_at=SimpleNamespace(isoformat=lambda: "2026-01-01T00:00:00"),
    )

    class Query:
        def filter(self, *_args):
            return self

        def first(self):
            return project

    class Database:
        def query(self, _model):
            return Query()

    result = asyncio.run(projects.get_project(7, db=Database()))
    assert result["adapter_config"]["headers"]["Authorization"] == "[REDACTED]"
    assert "Bearer private" not in json.dumps(result)


def test_llm_config_repr_excludes_api_key():
    assert "credential-value" not in repr(LLMConfig(api_key="credential-value"))


def test_http_adapter_resolves_only_scoped_environment_auth(monkeypatch):
    monkeypatch.setenv("LOOPFORGE_TARGET_DEMO_TOKEN", "runtime-credential")
    project = SimpleNamespace(
        adapter_type="http_api",
        adapter_config={
            "url": "https://target.invalid",
            "auth_header": "Authorization",
            "auth_value_env": "LOOPFORGE_TARGET_DEMO_TOKEN",
        },
    )
    adapter = LoopRunner(lambda: None)._create_adapter(project)
    assert adapter.config.headers["Authorization"] == "runtime-credential"

    project.adapter_config["auth_value_env"] = "UNSCOPED_SECRET"
    with pytest.raises(ValueError, match="LOOPFORGE_TARGET_"):
        LoopRunner(lambda: None)._create_adapter(project)


def test_http_adapter_error_does_not_persist_exception_message(monkeypatch):
    adapter = HttpAdapter(HttpAdapterConfig(url="https://target.invalid"))

    class Client:
        async def request(self, **_kwargs):
            raise RuntimeError("https://target.invalid?token=credential-value")

    async def get_client():
        return Client()

    monkeypatch.setattr(adapter, "_get_client", get_client)
    response = asyncio.run(
        adapter.execute(
            AdapterRequest(
                run_id="run",
                case_id="case",
                artifact_type="prompt",
                artifact_content="prompt",
                input={"question": "hello"},
            )
        )
    )

    assert response.error == "RuntimeError: target request failed"
    assert "credential-value" not in response.error
