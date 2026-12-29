"""Converters between SQLAlchemy ORM rows and forward-compatible domain dataclasses."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ..db.models import (
    ConversationModel,
    EventModel,
    MemoryEntryModel,
    MessageModel,
    NoteModel,
    ProjectModel,
    RevisionHistoryModel,
    TaskModel,
    WorkflowModel,
)
from ..domain import (
    ActorType,
    ConversationRecord,
    EventRecord,
    MemoryEntryRecord,
    MessageRecord,
    NoteRecord,
    Priority,
    ProjectRecord,
    RevisionRecord,
    SensitivityLevel,
    TaskRecord,
    TaskStatus,
    WorkflowRecord,
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _loads_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def project_to_domain(row: ProjectModel) -> ProjectRecord:
    return ProjectRecord(
        id=row.id,
        name=row.name,
        description=row.description,
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def note_to_domain(row: NoteModel) -> NoteRecord:
    return NoteRecord(
        id=row.id,
        title=row.title,
        content=row.content,
        tags=_loads_json(row.tags_json, []),
        project_id=row.project_id,
        sensitivity=SensitivityLevel(row.sensitivity),
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def task_to_domain(row: TaskModel) -> TaskRecord:
    return TaskRecord(
        id=row.id,
        title=row.title,
        description=row.description,
        status=TaskStatus(row.status),
        priority=Priority(row.priority),
        due_at=_as_utc(row.due_at),
        timezone=row.timezone,
        tags=_loads_json(row.tags_json, []),
        project=row.project,
        project_id=row.project_id,
        recurrence_rule=row.recurrence_rule,
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def event_to_domain(row: EventModel) -> EventRecord:
    return EventRecord(
        id=row.id,
        title=row.title,
        start_at=_as_utc(row.start_at),  # type: ignore[arg-type]
        end_at=_as_utc(row.end_at),  # type: ignore[arg-type]
        timezone=row.timezone,
        end_timezone=row.end_timezone,
        all_day=row.all_day,
        description=row.description,
        location=row.location,
        attendees=_loads_json(row.attendees_json, []),
        project_id=row.project_id,
        recurrence_rule=row.recurrence_rule,
        exceptions=_loads_json(row.exceptions_json, []),
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def message_to_domain(row: MessageModel) -> MessageRecord:
    return MessageRecord(
        id=row.id,
        conversation_id=row.conversation_id,
        role=ActorType(row.role),
        content=row.content,
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def conversation_to_domain(
    row: ConversationModel, *, messages: list[MessageModel] | None = None
) -> ConversationRecord:
    msg_rows = messages if messages is not None else []
    return ConversationRecord(
        id=row.id,
        title=row.title,
        project_id=row.project_id,
        scope=_loads_json(row.scope_json, {}),
        incognito=row.incognito,
        learning_paused=row.learning_paused,
        messages=[message_to_domain(m) for m in msg_rows],
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def workflow_to_domain(row: WorkflowModel) -> WorkflowRecord:
    return WorkflowRecord(
        id=row.id,
        name=row.name,
        description=row.description,
        definition=_loads_json(row.definition_json, {}),
        enabled=row.enabled,
        project_id=row.project_id,
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def memory_to_domain(row: MemoryEntryModel) -> MemoryEntryRecord:
    return MemoryEntryRecord(
        id=row.id,
        key=row.key,
        content=row.content,
        category=row.category,
        source_type=row.source_type,
        source_id=row.source_id,
        confidence=row.confidence,
        sensitivity=SensitivityLevel(row.sensitivity),
        schema_version=row.schema_version,
        extra=_loads_json(row.extra_json, {}),
        version=row.version,
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
        updated_at=_as_utc(row.updated_at),  # type: ignore[arg-type]
        deleted_at=_as_utc(row.deleted_at),
    )


def revision_to_domain(row: RevisionHistoryModel) -> RevisionRecord:
    return RevisionRecord(
        id=row.id,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        version=row.version,
        operation=row.operation,
        actor=row.actor,
        snapshot=_loads_json(row.snapshot_json, {}),
        changed_fields=_loads_json(row.changed_fields_json, []),
        created_at=_as_utc(row.created_at),  # type: ignore[arg-type]
    )
