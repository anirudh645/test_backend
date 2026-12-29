"""Unified async repository facade over SQLite (CRUD, soft-delete, FTS5, history, retention)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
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
    ensure_utc,
    new_id,
    parse_datetime,
    utc_now,
)
from ..observability import get_observer
from .converters import (
    conversation_to_domain,
    dumps_json,
    event_to_domain,
    memory_to_domain,
    message_to_domain,
    note_to_domain,
    project_to_domain,
    revision_to_domain,
    task_to_domain,
    workflow_to_domain,
)
from .merge import (
    EntityNotFoundError,
    VersionConflictError,
    assert_expected_version,
    compute_changed_fields,
)

DEFAULT_SOFT_DELETE_RETENTION_DAYS = 30
DEFAULT_HISTORY_RETENTION_DAYS = 90

_FTS_TOKEN_RE = re.compile(r"[^\s]+", re.UNICODE)


@dataclass(frozen=True)
class SearchHit:
    entity_type: str
    entity_id: str
    title: str
    snippet: str
    score: float


@dataclass(frozen=True)
class RetentionPolicy:
    soft_delete_retention_days: int = DEFAULT_SOFT_DELETE_RETENTION_DAYS
    history_retention_days: int = DEFAULT_HISTORY_RETENTION_DAYS

    def explain(self) -> str:
        return (
            f"Deleted items are kept safely in the trash (soft-deleted) for "
            f"{self.soft_delete_retention_days} days so you can restore them anytime. "
            f"After {self.soft_delete_retention_days} days, expired deleted items are "
            f"permanently removed during purge. Active notes, tasks, events, "
            f"conversations, workflows, and memories are never auto-deleted."
        )


def _safe_fts_query(query: str) -> str:
    """Turn arbitrary user input (including punctuation/Unicode) into a safe FTS5 MATCH string."""
    tokens = []
    for raw in _FTS_TOKEN_RE.findall(query.strip()):
        cleaned = raw.replace('"', '""')
        if cleaned:
            tokens.append(f'"{cleaned}"')
    return " AND ".join(tokens)


_ENTITY_REGISTRY: dict[str, tuple[type[Any], Callable[[Any], Any]]] = {
    "project": (ProjectModel, project_to_domain),
    "note": (NoteModel, note_to_domain),
    "task": (TaskModel, task_to_domain),
    "event": (EventModel, event_to_domain),
    "conversation": (ConversationModel, conversation_to_domain),
    "workflow": (WorkflowModel, workflow_to_domain),
    "memory": (MemoryEntryModel, memory_to_domain),
}


class DataStore:
    """High-level data-access layer so services and agents never touch SQL/ORM directly."""

    def __init__(
        self,
        db: Database | async_sessionmaker[AsyncSession],
        *,
        retention_policy: RetentionPolicy | None = None,
    ) -> None:
        self._session_factory = (
            db.session_factory if isinstance(db, Database) else db
        )
        self.retention_policy = retention_policy or RetentionPolicy()

    # ------------------------------------------------------------------
    # Internal helpers: revision log, FTS5 sync, optimistic write check
    # ------------------------------------------------------------------
    async def _append_revision(
        self,
        session: AsyncSession,
        *,
        entity_type: str,
        entity_id: str,
        version: int,
        operation: str,
        snapshot: dict[str, Any],
        actor: str = "user",
        changed_fields: list[str] | None = None,
        created_at: datetime | None = None,
    ) -> None:
        session.add(
            RevisionHistoryModel(
                id=new_id("rev"),
                entity_type=entity_type,
                entity_id=entity_id,
                version=version,
                operation=operation,
                actor=actor,
                snapshot_json=dumps_json(snapshot),
                changed_fields_json=dumps_json(changed_fields or []),
                created_at=created_at or utc_now(),
            )
        )

    async def _upsert_fts(
        self,
        session: AsyncSession,
        *,
        entity_type: str,
        entity_id: str,
        title: str,
        body: str,
    ) -> None:
        await session.execute(
            text("DELETE FROM search_index WHERE entity_type = :et AND entity_id = :eid"),
            {"et": entity_type, "eid": entity_id},
        )
        await session.execute(
            text(
                "INSERT INTO search_index (entity_type, entity_id, title, body) "
                "VALUES (:et, :eid, :title, :body)"
            ),
            {"et": entity_type, "eid": entity_id, "title": title, "body": body},
        )

    async def _delete_fts(
        self, session: AsyncSession, *, entity_type: str, entity_id: str
    ) -> None:
        await session.execute(
            text("DELETE FROM search_index WHERE entity_type = :et AND entity_id = :eid"),
            {"et": entity_type, "eid": entity_id},
        )

    async def _sync_entity_fts(
        self, session: AsyncSession, entity_type: str, row: Any
    ) -> None:
        if row.deleted_at is not None:
            await self._delete_fts(session, entity_type=entity_type, entity_id=row.id)
            return
        if entity_type == "note":
            note = note_to_domain(row)
            body = " ".join([note.content, *note.tags]).strip()
            await self._upsert_fts(session, entity_type="note", entity_id=note.id, title=note.title, body=body)
        elif entity_type == "task":
            task = task_to_domain(row)
            body = " ".join([task.description, task.project or "", *task.tags]).strip()
            await self._upsert_fts(session, entity_type="task", entity_id=task.id, title=task.title, body=body)

    async def _apply_versioned_update(
        self,
        session: AsyncSession,
        *,
        entity_type: str,
        model_cls: type[Any],
        entity_id: str,
        expected_version: int | None,
        values: dict[str, Any],
        operation: str,
        actor: str,
        to_domain: Callable[[Any], Any],
    ) -> Any:
        current = await session.get(model_cls, entity_id)
        if current is None:
            raise EntityNotFoundError(entity_type, entity_id)
        before_snap = to_domain(current).to_dict()
        assert_expected_version(
            entity_type, entity_id, expected_version, current.version, before_snap
        )

        target_version = current.version
        new_version = target_version + 1
        update_values = {**values, "version": new_version}
        stmt = (
            update(model_cls)
            .where(model_cls.id == entity_id, model_cls.version == target_version)
            .values(**update_values)
        )
        result = await session.execute(stmt)
        if result.rowcount == 0:
            # Another writer won the race between SELECT and UPDATE
            await session.refresh(current)
            raise VersionConflictError(
                entity_type,
                entity_id,
                expected_version if expected_version is not None else target_version,
                current.version,
                to_domain(current).to_dict(),
            )

        await session.refresh(current)
        domain_obj = to_domain(current)
        after_snap = domain_obj.to_dict()
        await self._append_revision(
            session,
            entity_type=entity_type,
            entity_id=entity_id,
            version=new_version,
            operation=operation,
            actor=actor,
            snapshot=after_snap,
            changed_fields=compute_changed_fields(before_snap, after_snap),
        )
        await self._sync_entity_fts(session, entity_type, current)
        return domain_obj

    async def _soft_delete_generic(
        self,
        entity_type: str,
        entity_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> Any:
        model_cls, converter = _ENTITY_REGISTRY[entity_type]
        ts = ensure_utc(deleted_at) if deleted_at else utc_now()
        with get_observer().span("repository", f"soft_delete_{entity_type}", metadata={"id": entity_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    obj = await self._apply_versioned_update(
                        session,
                        entity_type=entity_type,
                        model_cls=model_cls,
                        entity_id=entity_id,
                        expected_version=expected_version,
                        values={"deleted_at": ts, "updated_at": ts},
                        operation="soft_delete",
                        actor=actor,
                        to_domain=converter,
                    )
                    if entity_type == "conversation":
                        # Hide messages of a soft-deleted conversation from FTS
                        msg_ids = (
                            await session.execute(
                                select(MessageModel.id).where(MessageModel.conversation_id == entity_id)
                            )
                        ).scalars().all()
                        for mid in msg_ids:
                            await self._delete_fts(session, entity_type="message", entity_id=mid)
                    return obj

    async def _restore_generic(
        self,
        entity_type: str,
        entity_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
    ) -> Any:
        model_cls, converter = _ENTITY_REGISTRY[entity_type]
        ts = utc_now()
        with get_observer().span("repository", f"restore_{entity_type}", metadata={"id": entity_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    obj = await self._apply_versioned_update(
                        session,
                        entity_type=entity_type,
                        model_cls=model_cls,
                        entity_id=entity_id,
                        expected_version=expected_version,
                        values={"deleted_at": None, "updated_at": ts},
                        operation="restore",
                        actor=actor,
                        to_domain=converter,
                    )
                    if entity_type == "conversation":
                        rows = (
                            await session.execute(
                                select(MessageModel).where(
                                    MessageModel.conversation_id == entity_id,
                                    MessageModel.deleted_at.is_(None),
                                )
                            )
                        ).scalars().all()
                        for m in rows:
                            await self._upsert_fts(
                                session,
                                entity_type="message",
                                entity_id=m.id,
                                title=obj.title,
                                body=m.content,
                            )
                    return obj

    # ------------------------------------------------------------------
    # Projects (ON DELETE SET NULL on linked items)
    # ------------------------------------------------------------------
    async def create_project(self, project: ProjectRecord, *, actor: str = "user") -> ProjectRecord:
        with get_observer().span("repository", "create_project", metadata={"id": project.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = ProjectModel(
                        id=project.id,
                        name=project.name,
                        description=project.description,
                        schema_version=project.schema_version,
                        extra_json=dumps_json(project.extra),
                        version=1,
                        created_at=ensure_utc(project.created_at),
                        updated_at=ensure_utc(project.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = project_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="project",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    return domain

    async def get_project(
        self, project_id: str, *, include_deleted: bool = False
    ) -> ProjectRecord | None:
        async with self._session_factory() as session:
            row = await session.get(ProjectModel, project_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return project_to_domain(row)

    async def delete_project(
        self,
        project_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> ProjectRecord:
        return await self._soft_delete_generic(
            "project", project_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    # ------------------------------------------------------------------
    # Notes
    # ------------------------------------------------------------------
    async def create_note(self, note: NoteRecord, *, actor: str = "user") -> NoteRecord:
        with get_observer().span("repository", "create_note", metadata={"id": note.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = NoteModel(
                        id=note.id,
                        title=note.title,
                        content=note.content,
                        tags_json=dumps_json(note.tags),
                        project_id=note.project_id,
                        sensitivity=note.sensitivity.value,
                        schema_version=note.schema_version,
                        extra_json=dumps_json(note.extra),
                        version=1,
                        created_at=ensure_utc(note.created_at),
                        updated_at=ensure_utc(note.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = note_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="note",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    await self._sync_entity_fts(session, "note", row)
                    return domain

    async def get_note(self, note_id: str, *, include_deleted: bool = False) -> NoteRecord | None:
        async with self._session_factory() as session:
            row = await session.get(NoteModel, note_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return note_to_domain(row)

    async def list_notes(
        self, *, include_deleted: bool = False, project_id: str | None = None
    ) -> list[NoteRecord]:
        async with self._session_factory() as session:
            stmt = select(NoteModel)
            if not include_deleted:
                stmt = stmt.where(NoteModel.deleted_at.is_(None))
            if project_id is not None:
                stmt = stmt.where(NoteModel.project_id == project_id)
            stmt = stmt.order_by(NoteModel.updated_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [note_to_domain(r) for r in rows]

    async def update_note(
        self,
        note_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> NoteRecord:
        values: dict[str, Any] = {"updated_at": utc_now()}
        if "title" in changes:
            values["title"] = str(changes["title"])
        if "content" in changes:
            values["content"] = str(changes["content"])
        if "tags" in changes:
            values["tags_json"] = dumps_json(list(changes["tags"]))
        if "project_id" in changes:
            values["project_id"] = changes["project_id"]
        if "sensitivity" in changes:
            sens = changes["sensitivity"]
            values["sensitivity"] = sens.value if isinstance(sens, SensitivityLevel) else str(sens)
        if "extra" in changes:
            values["extra_json"] = dumps_json(dict(changes["extra"]))
        with get_observer().span("repository", "update_note", metadata={"id": note_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._apply_versioned_update(
                        session,
                        entity_type="note",
                        model_cls=NoteModel,
                        entity_id=note_id,
                        expected_version=expected_version,
                        values=values,
                        operation="update",
                        actor=actor,
                        to_domain=note_to_domain,
                    )

    async def delete_note(
        self,
        note_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> NoteRecord:
        return await self._soft_delete_generic(
            "note", note_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    async def restore_note(
        self, note_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> NoteRecord:
        return await self._restore_generic(
            "note", note_id, expected_version=expected_version, actor=actor
        )

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    async def create_task(self, task: TaskRecord, *, actor: str = "user") -> TaskRecord:
        with get_observer().span("repository", "create_task", metadata={"id": task.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = TaskModel(
                        id=task.id,
                        title=task.title,
                        description=task.description,
                        status=task.status.value,
                        priority=task.priority.value,
                        due_at=ensure_utc(task.due_at) if task.due_at else None,
                        timezone=task.timezone,
                        tags_json=dumps_json(task.tags),
                        project=task.project,
                        project_id=task.project_id,
                        recurrence_rule=task.recurrence_rule,
                        schema_version=task.schema_version,
                        extra_json=dumps_json(task.extra),
                        version=1,
                        created_at=ensure_utc(task.created_at),
                        updated_at=ensure_utc(task.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = task_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="task",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    await self._sync_entity_fts(session, "task", row)
                    return domain

    async def get_task(self, task_id: str, *, include_deleted: bool = False) -> TaskRecord | None:
        async with self._session_factory() as session:
            row = await session.get(TaskModel, task_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return task_to_domain(row)

    async def list_tasks(
        self,
        *,
        include_deleted: bool = False,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[TaskRecord]:
        async with self._session_factory() as session:
            stmt = select(TaskModel)
            if not include_deleted:
                stmt = stmt.where(TaskModel.deleted_at.is_(None))
            if status is not None:
                stmt = stmt.where(TaskModel.status == status.value)
            if project_id is not None:
                stmt = stmt.where(TaskModel.project_id == project_id)
            stmt = stmt.order_by(TaskModel.updated_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [task_to_domain(r) for r in rows]

    async def update_task(
        self,
        task_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> TaskRecord:
        values: dict[str, Any] = {"updated_at": utc_now()}
        if "title" in changes:
            values["title"] = str(changes["title"])
        if "description" in changes:
            values["description"] = str(changes["description"])
        if "status" in changes:
            st = changes["status"]
            values["status"] = st.value if isinstance(st, TaskStatus) else str(st)
        if "priority" in changes:
            pr = changes["priority"]
            values["priority"] = pr.value if isinstance(pr, Priority) else str(pr)
        if "due_at" in changes:
            d = changes["due_at"]
            values["due_at"] = parse_datetime(d) if d else None
        if "timezone" in changes:
            values["timezone"] = str(changes["timezone"])
        if "tags" in changes:
            values["tags_json"] = dumps_json(list(changes["tags"]))
        if "project" in changes:
            values["project"] = changes["project"]
        if "project_id" in changes:
            values["project_id"] = changes["project_id"]
        if "recurrence_rule" in changes:
            values["recurrence_rule"] = changes["recurrence_rule"]
        if "extra" in changes:
            values["extra_json"] = dumps_json(dict(changes["extra"]))
        with get_observer().span("repository", "update_task", metadata={"id": task_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._apply_versioned_update(
                        session,
                        entity_type="task",
                        model_cls=TaskModel,
                        entity_id=task_id,
                        expected_version=expected_version,
                        values=values,
                        operation="update",
                        actor=actor,
                        to_domain=task_to_domain,
                    )

    async def delete_task(
        self,
        task_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> TaskRecord:
        return await self._soft_delete_generic(
            "task", task_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    async def restore_task(
        self, task_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> TaskRecord:
        return await self._restore_generic(
            "task", task_id, expected_version=expected_version, actor=actor
        )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    async def create_event(self, evt: EventRecord, *, actor: str = "user") -> EventRecord:
        with get_observer().span("repository", "create_event", metadata={"id": evt.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = EventModel(
                        id=evt.id,
                        title=evt.title,
                        start_at=ensure_utc(evt.start_at, assume_tz=evt.timezone),
                        end_at=ensure_utc(evt.end_at, assume_tz=evt.end_timezone or evt.timezone),
                        timezone=evt.timezone,
                        end_timezone=evt.end_timezone,
                        all_day=evt.all_day,
                        description=evt.description,
                        location=evt.location,
                        attendees_json=dumps_json(evt.attendees),
                        project_id=evt.project_id,
                        recurrence_rule=evt.recurrence_rule,
                        exceptions_json=dumps_json(evt.exceptions),
                        schema_version=evt.schema_version,
                        extra_json=dumps_json(evt.extra),
                        version=1,
                        created_at=ensure_utc(evt.created_at),
                        updated_at=ensure_utc(evt.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = event_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="event",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    return domain

    async def get_event(self, event_id: str, *, include_deleted: bool = False) -> EventRecord | None:
        async with self._session_factory() as session:
            row = await session.get(EventModel, event_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return event_to_domain(row)

    async def list_events(self, *, include_deleted: bool = False) -> list[EventRecord]:
        async with self._session_factory() as session:
            stmt = select(EventModel)
            if not include_deleted:
                stmt = stmt.where(EventModel.deleted_at.is_(None))
            stmt = stmt.order_by(EventModel.start_at.asc())
            rows = (await session.execute(stmt)).scalars().all()
            return [event_to_domain(r) for r in rows]

    async def update_event(
        self,
        event_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> EventRecord:
        values: dict[str, Any] = {"updated_at": utc_now()}
        for str_field in ("title", "timezone", "description", "location"):
            if str_field in changes:
                values[str_field] = str(changes[str_field])
        for opt_field in ("end_timezone", "project_id", "recurrence_rule"):
            if opt_field in changes:
                values[opt_field] = changes[opt_field]
        if "all_day" in changes:
            values["all_day"] = bool(changes["all_day"])
        if "start_at" in changes:
            values["start_at"] = parse_datetime(changes["start_at"])
        if "end_at" in changes:
            values["end_at"] = parse_datetime(changes["end_at"])
        if "attendees" in changes:
            values["attendees_json"] = dumps_json(list(changes["attendees"]))
        if "exceptions" in changes:
            values["exceptions_json"] = dumps_json(list(changes["exceptions"]))
        if "extra" in changes:
            values["extra_json"] = dumps_json(dict(changes["extra"]))
        with get_observer().span("repository", "update_event", metadata={"id": event_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._apply_versioned_update(
                        session,
                        entity_type="event",
                        model_cls=EventModel,
                        entity_id=event_id,
                        expected_version=expected_version,
                        values=values,
                        operation="update",
                        actor=actor,
                        to_domain=event_to_domain,
                    )

    async def delete_event(
        self,
        event_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> EventRecord:
        return await self._soft_delete_generic(
            "event", event_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    async def restore_event(
        self, event_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> EventRecord:
        return await self._restore_generic(
            "event", event_id, expected_version=expected_version, actor=actor
        )

    # ------------------------------------------------------------------
    # Conversations & Messages (ON DELETE CASCADE)
    # ------------------------------------------------------------------
    async def create_conversation(
        self, conv: ConversationRecord, *, actor: str = "user"
    ) -> ConversationRecord:
        with get_observer().span("repository", "create_conversation", metadata={"id": conv.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = ConversationModel(
                        id=conv.id,
                        title=conv.title,
                        project_id=conv.project_id,
                        scope_json=dumps_json(conv.scope),
                        incognito=conv.incognito,
                        learning_paused=conv.learning_paused,
                        schema_version=conv.schema_version,
                        extra_json=dumps_json(conv.extra),
                        version=1,
                        created_at=ensure_utc(conv.created_at),
                        updated_at=ensure_utc(conv.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    msg_rows: list[MessageModel] = []
                    for msg in conv.messages:
                        m = MessageModel(
                            id=msg.id,
                            conversation_id=conv.id,
                            role=msg.role.value,
                            content=msg.content,
                            schema_version=msg.schema_version,
                            extra_json=dumps_json(msg.extra),
                            created_at=ensure_utc(msg.created_at),
                            deleted_at=None,
                        )
                        session.add(m)
                        msg_rows.append(m)
                    await session.flush()
                    for m in msg_rows:
                        await self._upsert_fts(
                            session,
                            entity_type="message",
                            entity_id=m.id,
                            title=conv.title,
                            body=m.content,
                        )
                    domain = conversation_to_domain(row, messages=msg_rows)
                    await self._append_revision(
                        session,
                        entity_type="conversation",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    return domain

    async def add_message(self, msg: MessageRecord) -> MessageRecord:
        with get_observer().span("repository", "add_message", metadata={"conversation_id": msg.conversation_id}):
            async with self._session_factory() as session:
                async with session.begin():
                    conv = await session.get(ConversationModel, msg.conversation_id)
                    if conv is None or conv.deleted_at is not None:
                        raise EntityNotFoundError("conversation", msg.conversation_id)
                    row = MessageModel(
                        id=msg.id,
                        conversation_id=msg.conversation_id,
                        role=msg.role.value,
                        content=msg.content,
                        schema_version=msg.schema_version,
                        extra_json=dumps_json(msg.extra),
                        created_at=ensure_utc(msg.created_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    conv.updated_at = utc_now()
                    await session.flush()
                    await self._upsert_fts(
                        session,
                        entity_type="message",
                        entity_id=row.id,
                        title=conv.title,
                        body=row.content,
                    )
                    return message_to_domain(row)

    async def get_conversation(
        self, conversation_id: str, *, include_deleted: bool = False
    ) -> ConversationRecord | None:
        async with self._session_factory() as session:
            row = await session.get(ConversationModel, conversation_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            stmt = (
                select(MessageModel)
                .where(MessageModel.conversation_id == conversation_id)
                .order_by(MessageModel.created_at.asc())
            )
            if not include_deleted:
                stmt = stmt.where(MessageModel.deleted_at.is_(None))
            msgs = (await session.execute(stmt)).scalars().all()
            return conversation_to_domain(row, messages=list(msgs))

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> ConversationRecord:
        return await self._soft_delete_generic(
            "conversation",
            conversation_id,
            expected_version=expected_version,
            actor=actor,
            deleted_at=deleted_at,
        )

    async def restore_conversation(
        self, conversation_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> ConversationRecord:
        return await self._restore_generic(
            "conversation", conversation_id, expected_version=expected_version, actor=actor
        )

    # ------------------------------------------------------------------
    # Workflows
    # ------------------------------------------------------------------
    async def create_workflow(self, wf: WorkflowRecord, *, actor: str = "user") -> WorkflowRecord:
        with get_observer().span("repository", "create_workflow", metadata={"id": wf.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = WorkflowModel(
                        id=wf.id,
                        name=wf.name,
                        description=wf.description,
                        definition_json=dumps_json(wf.definition),
                        enabled=wf.enabled,
                        project_id=wf.project_id,
                        schema_version=wf.schema_version,
                        extra_json=dumps_json(wf.extra),
                        version=1,
                        created_at=ensure_utc(wf.created_at),
                        updated_at=ensure_utc(wf.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = workflow_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="workflow",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    return domain

    async def get_workflow(
        self, workflow_id: str, *, include_deleted: bool = False
    ) -> WorkflowRecord | None:
        async with self._session_factory() as session:
            row = await session.get(WorkflowModel, workflow_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return workflow_to_domain(row)

    async def list_workflows(
        self, *, include_deleted: bool = False
    ) -> list[WorkflowRecord]:
        async with self._session_factory() as session:
            stmt = select(WorkflowModel)
            if not include_deleted:
                stmt = stmt.where(WorkflowModel.deleted_at.is_(None))
            stmt = stmt.order_by(WorkflowModel.updated_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [workflow_to_domain(r) for r in rows]

    async def update_workflow(
        self,
        workflow_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> WorkflowRecord:
        values: dict[str, Any] = {"updated_at": utc_now()}
        if "name" in changes:
            values["name"] = str(changes["name"])
        if "description" in changes:
            values["description"] = str(changes["description"])
        if "definition" in changes:
            values["definition_json"] = dumps_json(dict(changes["definition"]))
        if "enabled" in changes:
            values["enabled"] = bool(changes["enabled"])
        if "project_id" in changes:
            values["project_id"] = changes["project_id"]
        async with self._session_factory() as session:
            async with session.begin():
                return await self._apply_versioned_update(
                    session,
                    entity_type="workflow",
                    model_cls=WorkflowModel,
                    entity_id=workflow_id,
                    expected_version=expected_version,
                    values=values,
                    operation="update",
                    actor=actor,
                    to_domain=workflow_to_domain,
                )

    async def delete_workflow(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> WorkflowRecord:
        return await self._soft_delete_generic(
            "workflow", workflow_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    # ------------------------------------------------------------------
    # Memory entries
    # ------------------------------------------------------------------
    async def create_memory(
        self, entry: MemoryEntryRecord, *, actor: str = "user"
    ) -> MemoryEntryRecord:
        with get_observer().span("repository", "create_memory", metadata={"id": entry.id}):
            async with self._session_factory() as session:
                async with session.begin():
                    row = MemoryEntryModel(
                        id=entry.id,
                        key=entry.key,
                        content=entry.content,
                        category=entry.category,
                        source_type=entry.source_type,
                        source_id=entry.source_id,
                        confidence=float(entry.confidence),
                        sensitivity=entry.sensitivity.value,
                        schema_version=entry.schema_version,
                        extra_json=dumps_json(entry.extra),
                        version=1,
                        created_at=ensure_utc(entry.created_at),
                        updated_at=ensure_utc(entry.updated_at),
                        deleted_at=None,
                    )
                    session.add(row)
                    await session.flush()
                    domain = memory_to_domain(row)
                    await self._append_revision(
                        session,
                        entity_type="memory",
                        entity_id=domain.id,
                        version=1,
                        operation="create",
                        actor=actor,
                        snapshot=domain.to_dict(),
                    )
                    return domain

    async def get_memory(
        self, memory_id: str, *, include_deleted: bool = False
    ) -> MemoryEntryRecord | None:
        async with self._session_factory() as session:
            row = await session.get(MemoryEntryModel, memory_id)
            if row is None or (row.deleted_at is not None and not include_deleted):
                return None
            return memory_to_domain(row)

    async def delete_memory(
        self,
        memory_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "user",
        deleted_at: datetime | None = None,
    ) -> MemoryEntryRecord:
        return await self._soft_delete_generic(
            "memory", memory_id, expected_version=expected_version, actor=actor, deleted_at=deleted_at
        )

    # ------------------------------------------------------------------
    # Full-text search across notes, tasks, and messages (FTS5)
    # ------------------------------------------------------------------
    async def search(
        self,
        query: str,
        *,
        entity_types: Sequence[str] | None = None,
        limit: int = 20,
    ) -> list[SearchHit]:
        safe_query = _safe_fts_query(query)
        if not safe_query:
            return []
        params: dict[str, Any] = {"q": safe_query, "limit": limit}
        type_clause = ""
        if entity_types:
            placeholders = []
            for idx, et in enumerate(entity_types):
                key = f"et_{idx}"
                placeholders.append(f":{key}")
                params[key] = et
            type_clause = f"AND entity_type IN ({', '.join(placeholders)})"

        sql = text(
            f"""
            SELECT
                entity_type,
                entity_id,
                title,
                snippet(search_index, 3, '[', ']', '...', 12) AS snip,
                bm25(search_index) AS score
            FROM search_index
            WHERE search_index MATCH :q
            {type_clause}
            ORDER BY score ASC
            LIMIT :limit
            """
        )
        with get_observer().span("repository", "fts_search", metadata={"limit": limit}):
            async with self._session_factory() as session:
                rows = (await session.execute(sql, params)).all()
                return [
                    SearchHit(
                        entity_type=r[0],
                        entity_id=r[1],
                        title=r[2],
                        snippet=r[3],
                        score=float(r[4]),
                    )
                    for r in rows
                ]

    # ------------------------------------------------------------------
    # Revision history & restore
    # ------------------------------------------------------------------
    async def list_revisions(
        self, entity_type: str, entity_id: str
    ) -> list[RevisionRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(RevisionHistoryModel)
                .where(
                    RevisionHistoryModel.entity_type == entity_type,
                    RevisionHistoryModel.entity_id == entity_id,
                )
                .order_by(RevisionHistoryModel.version.asc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [revision_to_domain(r) for r in rows]

    async def get_revision(
        self, entity_type: str, entity_id: str, version: int
    ) -> RevisionRecord | None:
        async with self._session_factory() as session:
            stmt = select(RevisionHistoryModel).where(
                RevisionHistoryModel.entity_type == entity_type,
                RevisionHistoryModel.entity_id == entity_id,
                RevisionHistoryModel.version == version,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return revision_to_domain(row) if row else None

    async def restore_revision(
        self,
        entity_type: str,
        entity_id: str,
        target_version: int,
        *,
        expected_version: int | None = None,
        actor: str = "user",
    ) -> Any:
        """Restore an entity to an earlier revision snapshot by creating a NEW version."""
        rev = await self.get_revision(entity_type, entity_id, target_version)
        if rev is None:
            raise EntityNotFoundError(f"{entity_type}_revision", f"{entity_id}@v{target_version}")
        snap = rev.snapshot

        if entity_type == "note":
            values = {
                "title": snap.get("title", ""),
                "content": snap.get("content", ""),
                "tags_json": dumps_json(list(snap.get("tags") or [])),
                "project_id": snap.get("project_id"),
                "sensitivity": snap.get("sensitivity", SensitivityLevel.INTERNAL.value),
                "deleted_at": None,
                "updated_at": utc_now(),
            }
        elif entity_type == "task":
            due_raw = snap.get("due_at")
            values = {
                "title": snap.get("title", ""),
                "description": snap.get("description", ""),
                "status": snap.get("status", TaskStatus.OPEN.value),
                "priority": snap.get("priority", Priority.MEDIUM.value),
                "due_at": parse_datetime(due_raw) if due_raw else None,
                "timezone": snap.get("timezone", "Asia/Kolkata"),
                "tags_json": dumps_json(list(snap.get("tags") or [])),
                "project": snap.get("project"),
                "project_id": snap.get("project_id"),
                "recurrence_rule": snap.get("recurrence_rule"),
                "deleted_at": None,
                "updated_at": utc_now(),
            }
        elif entity_type == "event":
            values = {
                "title": snap.get("title", ""),
                "start_at": parse_datetime(snap["start_at"]),
                "end_at": parse_datetime(snap["end_at"]),
                "timezone": snap.get("timezone", "Asia/Kolkata"),
                "end_timezone": snap.get("end_timezone"),
                "all_day": bool(snap.get("all_day", False)),
                "description": snap.get("description", ""),
                "location": snap.get("location", ""),
                "attendees_json": dumps_json(list(snap.get("attendees") or [])),
                "project_id": snap.get("project_id"),
                "recurrence_rule": snap.get("recurrence_rule"),
                "exceptions_json": dumps_json(list(snap.get("exceptions") or [])),
                "deleted_at": None,
                "updated_at": utc_now(),
            }
        elif entity_type == "workflow":
            values = {
                "name": snap.get("name", ""),
                "description": snap.get("description", ""),
                "definition_json": dumps_json(dict(snap.get("definition") or {})),
                "enabled": bool(snap.get("enabled", True)),
                "project_id": snap.get("project_id"),
                "deleted_at": None,
                "updated_at": utc_now(),
            }
        else:
            raise ValueError(f"Restore is not supported for entity_type='{entity_type}'")

        model_cls, converter = _ENTITY_REGISTRY[entity_type]
        with get_observer().span(
            "repository",
            "restore_revision",
            metadata={"entity_type": entity_type, "id": entity_id, "target_version": target_version},
        ):
            async with self._session_factory() as session:
                async with session.begin():
                    return await self._apply_versioned_update(
                        session,
                        entity_type=entity_type,
                        model_cls=model_cls,
                        entity_id=entity_id,
                        expected_version=expected_version,
                        values=values,
                        operation="restore",
                        actor=actor,
                        to_domain=converter,
                    )

    # ------------------------------------------------------------------
    # Retention policy, expiry preview, and safe permanent purge
    # ------------------------------------------------------------------
    def explain_retention_policy(self) -> str:
        return self.retention_policy.explain()

    async def preview_expiring(
        self, *, now: datetime | None = None, within_days: int = 7
    ) -> dict[str, list[dict[str, Any]]]:
        """List soft-deleted items already expired or expiring within `within_days`."""
        ref = ensure_utc(now) if now else utc_now()
        cutoff = ref - timedelta(days=self.retention_policy.soft_delete_retention_days - within_days)
        result: dict[str, list[dict[str, Any]]] = {}
        async with self._session_factory() as session:
            for entity_type, (model_cls, _conv) in _ENTITY_REGISTRY.items():
                stmt = select(model_cls).where(
                    model_cls.deleted_at.is_not(None),
                    model_cls.deleted_at <= cutoff,
                )
                rows = (await session.execute(stmt)).scalars().all()
                items = []
                for row in rows:
                    deleted = ensure_utc(row.deleted_at, assume_tz="UTC")
                    purge_at = deleted + timedelta(
                        days=self.retention_policy.soft_delete_retention_days
                    )
                    items.append(
                        {
                            "id": row.id,
                            "deleted_at": deleted.isoformat(),
                            "purge_at": purge_at.isoformat(),
                            "expired": purge_at <= ref,
                        }
                    )
                if items:
                    result[entity_type] = items
        return result

    async def purge_expired(
        self,
        *,
        now: datetime | None = None,
        soft_delete_days: int | None = None,
        history_days: int | None = None,
    ) -> dict[str, int]:
        """Permanently delete soft-deleted records past the retention cutoff (default 30 days).

        Enforces SQLite FK rules:
        - Purging a Project sets `project_id = NULL` on linked notes/tasks/events/workflows/conversations.
        - Purging a Conversation cascades deletion to all its Messages.
        """
        ref = ensure_utc(now) if now else utc_now()
        sd_days = (
            soft_delete_days
            if soft_delete_days is not None
            else self.retention_policy.soft_delete_retention_days
        )
        sd_cutoff = ref - timedelta(days=sd_days)
        counts: dict[str, int] = {}

        with get_observer().span("repository", "purge_expired", metadata={"soft_delete_days": sd_days}):
            async with self._session_factory() as session:
                async with session.begin():
                    for entity_type, (model_cls, _conv) in _ENTITY_REGISTRY.items():
                        ids = (
                            await session.execute(
                                select(model_cls.id).where(
                                    model_cls.deleted_at.is_not(None),
                                    model_cls.deleted_at <= sd_cutoff,
                                )
                            )
                        ).scalars().all()
                        if not ids:
                            continue
                        if entity_type == "conversation":
                            # Ensure message FTS rows are removed before cascade deletes messages
                            msg_ids = (
                                await session.execute(
                                    select(MessageModel.id).where(
                                        MessageModel.conversation_id.in_(ids)
                                    )
                                )
                            ).scalars().all()
                            for mid in msg_ids:
                                await self._delete_fts(session, entity_type="message", entity_id=mid)
                        if entity_type in {"note", "task"}:
                            for eid in ids:
                                await self._delete_fts(session, entity_type=entity_type, entity_id=eid)
                        res = await session.execute(
                            delete(model_cls).where(model_cls.id.in_(ids))
                        )
                        counts[entity_type] = int(res.rowcount or 0)

                    if history_days is not None:
                        hist_cutoff = ref - timedelta(days=history_days)
                        res = await session.execute(
                            delete(RevisionHistoryModel).where(
                                RevisionHistoryModel.created_at <= hist_cutoff
                            )
                        )
                        if res.rowcount:
                            counts["revision_history"] = int(res.rowcount)
        return counts
