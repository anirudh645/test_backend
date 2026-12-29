"""Task application service with event hook notifications."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..domain import Priority, RevisionRecord, TaskRecord, TaskStatus
from ..repositories import DataStore, EntityNotFoundError
from .hook_service import HookService


class TaskService:
    def __init__(self, store: DataStore, hooks: HookService | None = None) -> None:
        self._store = store
        self._hooks = hooks

    async def _emit(self, event_type: str, task: TaskRecord) -> None:
        if self._hooks is not None:
            await self._hooks.emit(event_type, task.to_dict())

    async def create(
        self,
        *,
        title: str,
        description: str = "",
        status: TaskStatus = TaskStatus.OPEN,
        priority: Priority = Priority.MEDIUM,
        due_at: datetime | None = None,
        timezone: str = "Asia/Kolkata",
        tags: list[str] | None = None,
        project: str | None = None,
        project_id: str | None = None,
        recurrence_rule: str | None = None,
        actor: str = "user",
    ) -> TaskRecord:
        task = TaskRecord(
            title=title.strip(),
            description=description,
            status=status,
            priority=priority,
            due_at=due_at,
            timezone=timezone,
            tags=list(tags or []),
            project=project,
            project_id=project_id,
            recurrence_rule=recurrence_rule,
        )
        created = await self._store.create_task(task, actor=actor)
        await self._emit("task.created", created)
        if created.status == TaskStatus.DONE:
            await self._emit("task.completed", created)
        return created

    async def get(self, task_id: str, *, include_deleted: bool = False) -> TaskRecord:
        task = await self._store.get_task(task_id, include_deleted=include_deleted)
        if task is None:
            raise EntityNotFoundError("task", task_id)
        return task

    async def list(
        self,
        *,
        include_deleted: bool = False,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[TaskRecord]:
        return await self._store.list_tasks(
            include_deleted=include_deleted, status=status, project_id=project_id
        )

    async def update(
        self,
        task_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> TaskRecord:
        previous = await self.get(task_id, include_deleted=True)
        updated = await self._store.update_task(
            task_id, changes, expected_version=expected_version, actor=actor
        )
        await self._emit("task.updated", updated)
        if previous.status != TaskStatus.DONE and updated.status == TaskStatus.DONE:
            await self._emit("task.completed", updated)
        return updated

    async def delete(
        self, task_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> TaskRecord:
        deleted = await self._store.delete_task(task_id, expected_version=expected_version, actor=actor)
        await self._emit("task.deleted", deleted)
        return deleted

    async def restore(
        self, task_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> TaskRecord:
        restored = await self._store.restore_task(task_id, expected_version=expected_version, actor=actor)
        await self._emit("task.restored", restored)
        return restored

    async def history(self, task_id: str) -> list[RevisionRecord]:
        return await self._store.list_revisions("task", task_id)
