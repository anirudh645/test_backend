"""Full user-data export (portability) and verified permanent erasure across every store and backup."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import (
    CommitmentModel,
    ConversationModel,
    EventModel,
    KnowledgeChunkModel,
    KnowledgeDocumentModel,
    MemoryConflictModel,
    MemoryEntryModel,
    MemoryFactModel,
    MessageModel,
    NoteModel,
    ProjectModel,
    RevisionHistoryModel,
    TaskModel,
    WorkflowModel,
    WorkflowRunModel,
)
from ..domain import utc_now
from ..rag.embeddings_and_chroma import ChromaVectorStore
from .pii_vault import ReversiblePIIVault

_ERASE_TABLES = (
    ("messages", MessageModel),
    ("conversations", ConversationModel),
    ("notes", NoteModel),
    ("tasks", TaskModel),
    ("events", EventModel),
    ("projects", ProjectModel),
    ("workflows", WorkflowModel),
    ("workflow_runs", WorkflowRunModel),
    ("commitments", CommitmentModel),
    ("memory_entries", MemoryEntryModel),
    ("memory_facts", MemoryFactModel),
    ("memory_conflicts", MemoryConflictModel),
    ("revision_history", RevisionHistoryModel),
    ("knowledge_chunks", KnowledgeChunkModel),
    ("knowledge_documents", KnowledgeDocumentModel),
)


class DataPrivacyManager:
    def __init__(
        self,
        db: Database | async_sessionmaker[AsyncSession],
        vector_store: ChromaVectorStore,
        pii_vault: ReversiblePIIVault,
        backups_dir: str | Path,
    ) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db
        self._vectors = vector_store
        self._vault = pii_vault
        self._backups_dir = Path(backups_dir).expanduser().resolve()

    async def export_all(self) -> dict[str, Any]:
        """Export every user-owned record into a single portable JSON bundle."""
        bundle: dict[str, Any] = {"exported_at": utc_now().isoformat(), "schema_version": 1, "tables": {}}
        async with self._session_factory() as session:
            for name, model in _ERASE_TABLES:
                rows = (await session.execute(select(model))).scalars().all()
                serialized = []
                for row in rows:
                    item = {}
                    for col in model.__table__.columns:
                        val = getattr(row, col.name)
                        item[col.name] = val.isoformat() if hasattr(val, "isoformat") else val
                    serialized.append(item)
                bundle["tables"][name] = serialized
        return bundle

    async def erase_all_verified(self) -> dict[str, Any]:
        """Permanently erase ALL user data across SQLite, FTS5, ChromaDB, PII vault, and backups.

        Returns a verification report confirming remaining row/vector/backup counts are zero.
        """
        deleted_counts: dict[str, int] = {}
        async with self._session_factory() as session:
            async with session.begin():
                for name, model in _ERASE_TABLES:
                    res = await session.execute(delete(model))
                    deleted_counts[name] = int(res.rowcount or 0)
                await session.execute(text("DELETE FROM search_index"))
                await session.execute(text("DELETE FROM knowledge_fts"))

        # Wipe vector store & in-memory PII vault
        self._vectors.reset_collection()
        vault_purged = self._vault.purge_all()

        # Permanently delete any saved backups
        backups_removed = 0
        if self._backups_dir.exists():
            for item in self._backups_dir.rglob("*"):
                if item.is_file():
                    item.unlink()
                    backups_removed += 1

        # Verification pass: prove zero residual data remains
        remaining: dict[str, int] = {}
        async with self._session_factory() as session:
            for name, model in _ERASE_TABLES:
                cnt = (await session.execute(select(func.count()).select_from(model))).scalar_one()
                remaining[name] = int(cnt)
            fts_cnt = (await session.execute(text("SELECT COUNT(*) FROM search_index"))).scalar_one()
            kfts_cnt = (await session.execute(text("SELECT COUNT(*) FROM knowledge_fts"))).scalar_one()
            remaining["search_index"] = int(fts_cnt)
            remaining["knowledge_fts"] = int(kfts_cnt)
        remaining["vector_chunks"] = self._vectors.count()
        remaining["backup_files"] = (
            sum(1 for p in self._backups_dir.rglob("*") if p.is_file())
            if self._backups_dir.exists()
            else 0
        )

        verified = all(v == 0 for v in remaining.values())
        return {
            "verified": verified,
            "erased_at": utc_now().isoformat(),
            "deleted_counts": deleted_counts,
            "vault_conversations_purged": vault_purged,
            "backup_files_removed": backups_removed,
            "remaining": remaining,
        }
