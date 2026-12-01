"""SQLAlchemy engine and session factory."""

import os
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from apps.api.app.core.config import settings

# Use SQLite for local development if MySQL is not available
database_url = settings.database_url
if "mysql" in database_url and not os.environ.get("LOOPFORGE_USE_MYSQL"):
    # Fall back to SQLite for local dev
    database_url = "sqlite:///./loopforge.db"
    print(f"[DB] Using SQLite: {database_url}")

engine = create_engine(database_url, pool_pre_ping=True, pool_size=10, max_overflow=20, connect_args={"check_same_thread": False} if "sqlite" in database_url else {})

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""
    pass


def get_db():
    """FastAPI dependency that yields a database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
