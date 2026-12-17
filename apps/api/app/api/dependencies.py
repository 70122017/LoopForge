"""Shared dependencies for API route handlers."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from apps.api.app.core.database import get_db

DbSession = Annotated[Session, Depends(get_db)]
