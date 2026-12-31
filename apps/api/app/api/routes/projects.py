"""Project management API routes."""

import inspect
import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr

from apps.api.app import access
from apps.api.app.api.dependencies import DbSession
from apps.api.app.models import Project
from packages.loop_core.llm_client import LLMConfig
from packages.loop_core.runner import LoopRunner
from packages.loop_core.runtime_secrets import resolve_model_api_key
from packages.loop_core.sensitive_config import (
    find_sensitive_config_paths,
    redact_sensitive_config,
)

router = APIRouter(prefix="/api/projects", tags=["projects"])
logger = logging.getLogger(__name__)


class CreateProjectRequest(BaseModel):
    name: str
    description: str = ""
    adapter_type: str = "http_api"
    adapter_config: dict = Field(default_factory=dict)


class ConnectionTestRequest(BaseModel):
    """Optional, request-scoped model overrides for a connectivity probe."""

    provider: str | None = None
    model_name: str | None = None
    api_base: str | None = None
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))


def _connection_llm_config(
    project: Project,
    body: ConnectionTestRequest | None,
) -> LLMConfig:
    adapter_config = project.adapter_config or {}
    target_config = project.target_model_config or {}
    supplied_key = body.api_key.get_secret_value() if body else ""
    return LLMConfig(
        provider=(body.provider if body and body.provider else None)
        or project.target_model_provider
        or target_config.get("provider")
        or adapter_config.get("provider")
        or "openai",
        model_name=(body.model_name if body and body.model_name else None)
        or project.target_model_name
        or target_config.get("model_name")
        or adapter_config.get("model_name")
        or "gpt-4o",
        api_base=(body.api_base if body and body.api_base else None)
        or target_config.get("api_base")
        or adapter_config.get("api_base")
        or "https://api.openai.com/v1",
        api_key=supplied_key
        or resolve_model_api_key(
            target_config or adapter_config,
            default_env="LOOPFORGE_TEST_MODEL_API_KEY",
        ),
        max_tokens=1,
    )


def _create_adapter_for_connection(project: Project, llm_config: LLMConfig):
    """Use the same adapter factory as a production optimization run."""

    return LoopRunner(lambda: None)._create_adapter(project, llm_config)


@router.post("")
async def create_project(
    body: CreateProjectRequest,
    db: DbSession,
):
    """Create a new project with adapter configuration."""
    actor = db.info.get("actor")
    if (
        actor
        and not actor.admin
        and (body.adapter_config or body.adapter_type not in {"offline", "http_api"})
    ):
        raise HTTPException(403, "配置外部连接需要站点管理员")
    sensitive_paths = find_sensitive_config_paths(body.adapter_config)
    if sensitive_paths:
        raise HTTPException(
            status_code=422,
            detail=(
                "adapter_config must not contain credential values; use an "
                "environment-backed secret reference such as auth_value_env="
                "LOOPFORGE_TARGET_* instead (sensitive fields: {})"
            ).format(", ".join(sensitive_paths)),
        )
    project = Project(
        name=body.name,
        description=body.description,
        adapter_type="offline" if actor and not actor.admin else body.adapter_type,
        adapter_config=body.adapter_config or {},
    )
    db.add(project)
    db.flush()
    access.created(db, project)
    db.commit()
    db.refresh(project)
    return {"id": project.id, "name": project.name, "created_at": project.created_at.isoformat()}


@router.get("")
async def list_projects(db: DbSession):
    projects = (
        access.visible(db, db.query(Project), Project.id).order_by(Project.created_at.desc()).all()
    )
    return [
        {
            "id": p.id,
            "name": p.name,
            "adapter_type": p.adapter_type,
            "created_at": p.created_at.isoformat(),
        }
        for p in projects
    ]


@router.get("/{project_id}")
async def get_project(project_id: int, db: DbSession):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "adapter_type": project.adapter_type,
        "adapter_config": redact_sensitive_config(project.adapter_config or {}),
        "target_model_provider": project.target_model_provider,
        "target_model_name": project.target_model_name,
        "created_at": project.created_at.isoformat(),
    }


@router.post("/{project_id}/connection-test")
async def test_connection(
    project_id: int,
    body: ConnectionTestRequest | None = None,
    *,
    db: DbSession,
):
    """Test connectivity to the target AI application."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    adapter = None
    try:
        adapter = _create_adapter_for_connection(
            project,
            _connection_llm_config(project, body),
        )
        healthy = await adapter.health_check()
        if not healthy:
            raise HTTPException(
                status_code=502,
                detail="Target adapter health check failed",
            )
        return {
            "status": "ok",
            "message": "Target adapter health check passed",
            "adapter_type": project.adapter_type,
            "capabilities": adapter.capabilities,
        }
    except HTTPException:
        raise
    except Exception as exc:
        # Do not echo exception messages: transport libraries can include URLs
        # or headers that contain credentials.
        raise HTTPException(
            status_code=502,
            detail=f"Target adapter health check failed ({type(exc).__name__})",
        ) from exc
    finally:
        if adapter is not None:
            close = getattr(adapter, "close", None)
            if close is not None:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.exception("Failed to close adapter after connection test")
