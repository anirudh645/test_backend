"""Repository layer hiding SQLAlchemy/SQLite persistence behind domain models."""

from .merge import EntityNotFoundError, VersionConflictError
from .store import DataStore, RetentionPolicy, SearchHit

__all__ = [
    "DataStore",
    "EntityNotFoundError",
    "RetentionPolicy",
    "SearchHit",
    "VersionConflictError",
]
