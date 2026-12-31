"""Test case derivation API route."""

from fastapi import APIRouter, HTTPException

from apps.api.app.api.dependencies import DbSession
from apps.api.app.models import Dataset, OptimizationTask
from packages.evaluation.case_deriver import CaseDeriverService

router = APIRouter(prefix="/api/datasets", tags=["datasets"])


@router.post("/{dataset_id}/derive")
async def derive_cases(dataset_id: int, db: DbSession):
    """Derive test cases from seed cases in the dataset."""
    dataset = db.get(Dataset, dataset_id)
    if dataset and (db.get(OptimizationTask, dataset.task_id).config_snapshot or {}).get("explicit_partitions"):
        raise HTTPException(status_code=409, detail="已冻结的分区题单不可派生新题")
    service = CaseDeriverService()
    stats = service.derive_from_seeds(db, dataset_id)
    return {
        "dataset_id": dataset_id,
        "seeds_processed": stats["seeds_processed"],
        "derived_cases": stats["derived"],
        "observation_cases": stats["observation"],
    }
