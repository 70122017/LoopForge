"""Test case derivation API route."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from apps.api.app.core.database import get_db
from packages.evaluation.case_deriver import CaseDeriverService

router = APIRouter(prefix="/api/datasets", tags=["datasets"])


@router.post("/{dataset_id}/derive")
async def derive_cases(dataset_id: int, db: Session = Depends(get_db)):
    """Derive test cases from seed cases in the dataset."""
    service = CaseDeriverService()
    stats = service.derive_from_seeds(db, dataset_id)
    return {
        "dataset_id": dataset_id,
        "seeds_processed": stats["seeds_processed"],
        "derived_cases": stats["derived"],
        "observation_cases": stats["observation"],
    }