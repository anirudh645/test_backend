"""Optimistic concurrency error types and version-checking helpers."""

from __future__ import annotations

from typing import Any


class EntityNotFoundError(LookupError):
    """Raised when a requested record does not exist."""

    def __init__(self, entity_type: str, entity_id: str) -> None:
        self.entity_type = entity_type
        self.entity_id = entity_id
        super().__init__(f"{entity_type} '{entity_id}' was not found.")


class VersionConflictError(RuntimeError):
    """Raised when a write supplies a stale `expected_version`."""

    def __init__(
        self,
        entity_type: str,
        entity_id: str,
        expected_version: int,
        actual_version: int,
        current_snapshot: dict[str, Any] | None = None,
    ) -> None:
        self.entity_type = entity_type
        self.entity_id = entity_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.current_snapshot = current_snapshot or {}
        super().__init__(
            f"Version conflict on {entity_type} '{entity_id}': "
            f"expected version {expected_version}, but current version is {actual_version}."
        )


def assert_expected_version(
    entity_type: str,
    entity_id: str,
    expected_version: int | None,
    actual_version: int,
    current_snapshot: dict[str, Any] | None = None,
) -> None:
    """Raise VersionConflictError if expected_version is provided and does not match."""
    if expected_version is not None and actual_version != expected_version:
        raise VersionConflictError(
            entity_type=entity_type,
            entity_id=entity_id,
            expected_version=expected_version,
            actual_version=actual_version,
            current_snapshot=current_snapshot,
        )


def compute_changed_fields(
    before: dict[str, Any], after: dict[str, Any]
) -> list[str]:
    """Return sorted field names whose values changed between two snapshots."""
    ignored = {"version", "updated_at"}
    keys = (set(before.keys()) | set(after.keys())) - ignored
    return sorted(k for k in keys if before.get(k) != after.get(k))
