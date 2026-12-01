"""Optimization task API routes."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from apps.api.app.core.database import get_db
from apps.api.app.models import ArtifactType, OptimizationTask, TaskStatus

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


class CreateTaskRequest(BaseModel):
    project_id: int
    name: str
    artifact_type: str
    optimization_goal: str = ""


@router.post("")
async def create_task(
    body: CreateTaskRequest,
    db: Session = Depends(get_db),
):
    """Create a Prompt or Skills optimization task."""
    if body.artifact_type not in ("prompt", "skill"):
        raise HTTPException(status_code=400, detail="artifact_type must be 'prompt' or 'skill'")

    task = OptimizationTask(
        project_id=body.project_id,
        name=body.name,
        artifact_type=ArtifactType(body.artifact_type),
        optimization_goal=body.optimization_goal,
        status=TaskStatus.DRAFT,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return {
        "id": task.id,
        "name": task.name,
        "artifact_type": task.artifact_type.value,
        "status": task.status.value,
        "created_at": task.created_at.isoformat(),
    }


@router.get("")
async def list_tasks(project_id: int = None, db: Session = Depends(get_db)):
    query = db.query(OptimizationTask)
    if project_id:
        query = query.filter(OptimizationTask.project_id == project_id)
    tasks = query.order_by(OptimizationTask.created_at.desc()).all()
    return [
        {
            "id": t.id,
            "project_id": t.project_id,
            "name": t.name,
            "artifact_type": t.artifact_type.value,
            "status": t.status.value,
            "created_at": t.created_at.isoformat(),
        }
        for t in tasks
    ]


@router.get("/{task_id}")
async def get_task(task_id: int, db: Session = Depends(get_db)):
    task = db.query(OptimizationTask).filter(OptimizationTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "id": task.id,
        "project_id": task.project_id,
        "name": task.name,
        "artifact_type": task.artifact_type.value,
        "optimization_goal": task.optimization_goal,
        "status": task.status.value,
        "created_at": task.created_at.isoformat(),
    }
