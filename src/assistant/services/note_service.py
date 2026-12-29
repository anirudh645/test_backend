"""Note application service decoupled from HTTP."""

from __future__ import annotations

from typing import Any

from ..domain import NoteRecord, RevisionRecord, SensitivityLevel
from ..repositories import DataStore, EntityNotFoundError


class NoteService:
    def __init__(self, store: DataStore) -> None:
        self._store = store

    async def create(
        self,
        *,
        title: str,
        content: str = "",
        tags: list[str] | None = None,
        project_id: str | None = None,
        sensitivity: SensitivityLevel = SensitivityLevel.INTERNAL,
        actor: str = "user",
    ) -> NoteRecord:
        note = NoteRecord(
            title=title.strip(),
            content=content,
            tags=list(tags or []),
            project_id=project_id,
            sensitivity=sensitivity,
        )
        return await self._store.create_note(note, actor=actor)

    async def get(self, note_id: str, *, include_deleted: bool = False) -> NoteRecord:
        note = await self._store.get_note(note_id, include_deleted=include_deleted)
        if note is None:
            raise EntityNotFoundError("note", note_id)
        return note

    async def list(
        self, *, include_deleted: bool = False, project_id: str | None = None
    ) -> list[NoteRecord]:
        return await self._store.list_notes(include_deleted=include_deleted, project_id=project_id)

    async def update(
        self,
        note_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> NoteRecord:
        return await self._store.update_note(
            note_id, changes, expected_version=expected_version, actor=actor
        )

    async def delete(
        self, note_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> NoteRecord:
        return await self._store.delete_note(note_id, expected_version=expected_version, actor=actor)

    async def restore(
        self, note_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> NoteRecord:
        return await self._store.restore_note(note_id, expected_version=expected_version, actor=actor)

    async def history(self, note_id: str) -> list[RevisionRecord]:
        return await self._store.list_revisions("note", note_id)

    async def restore_version(
        self, note_id: str, target_version: int, *, expected_version: int | None = None, actor: str = "user"
    ) -> NoteRecord:
        return await self._store.restore_revision(
            "note", note_id, target_version, expected_version=expected_version, actor=actor
        )
