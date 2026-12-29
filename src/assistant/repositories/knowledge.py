"""SQLite repository for knowledge document metadata, chunks, FTS5, and eval runs."""

from __future__ import annotations

import json
import re
from datetime import timezone
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import KnowledgeChunkModel, KnowledgeDocumentModel, RagEvalRunModel
from ..domain import new_id, utc_now

_TOKEN_RE = re.compile(r"[^\s]+", re.UNICODE)


def _iso(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _safe_fts_query(query: str) -> str:
    tokens = [f'"{tok.replace(chr(34), chr(34) * 2)}"' for tok in _TOKEN_RE.findall(query.strip())]
    return " OR ".join(tokens)


def doc_to_dict(row: KnowledgeDocumentModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "rel_path": row.rel_path,
        "root_path": row.root_path,
        "content_hash": row.content_hash,
        "file_size": int(row.file_size),
        "extension": row.extension,
        "group_name": row.group_name,
        "project_name": row.project_name,
        "category": row.category,
        "sensitivity": row.sensitivity,
        "status": row.status,
        "duplicate_of_id": row.duplicate_of_id,
        "error_message": row.error_message,
        "chunk_count": int(row.chunk_count),
        "indexed_at": _iso(row.indexed_at),
    }


class KnowledgeRepository:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    async def get_by_path(self, root_path: str, rel_path: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            stmt = select(KnowledgeDocumentModel).where(
                KnowledgeDocumentModel.root_path == root_path,
                KnowledgeDocumentModel.rel_path == rel_path,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return doc_to_dict(row) if row else None

    async def find_by_hash(self, content_hash: str, *, exclude_id: str | None = None) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            stmt = select(KnowledgeDocumentModel).where(
                KnowledgeDocumentModel.content_hash == content_hash,
                KnowledgeDocumentModel.status == "indexed",
            )
            if exclude_id:
                stmt = stmt.where(KnowledgeDocumentModel.id != exclude_id)
            row = (await session.execute(stmt)).scalars().first()
            return doc_to_dict(row) if row else None

    async def upsert_document_with_chunks(
        self,
        *,
        doc_id: str | None,
        root_path: str,
        rel_path: str,
        content_hash: str,
        file_size: int,
        extension: str,
        group_name: str,
        project_name: str | None,
        category: str | None,
        sensitivity: str,
        status: str,
        chunks: list[dict[str, Any]],
        duplicate_of_id: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        final_id = doc_id or new_id("doc")
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(KnowledgeDocumentModel, final_id)
                if row is None:
                    row = KnowledgeDocumentModel(
                        id=final_id,
                        rel_path=rel_path,
                        root_path=root_path,
                        content_hash=content_hash,
                        file_size=file_size,
                        extension=extension,
                        group_name=group_name,
                        project_name=project_name,
                        category=category,
                        sensitivity=sensitivity,
                        status=status,
                        duplicate_of_id=duplicate_of_id,
                        error_message=error_message,
                        chunk_count=len(chunks),
                        indexed_at=now,
                    )
                    session.add(row)
                    await session.flush()
                else:
                    row.content_hash = content_hash
                    row.file_size = file_size
                    row.extension = extension
                    row.group_name = group_name
                    row.project_name = project_name
                    row.category = category
                    row.sensitivity = sensitivity
                    row.status = status
                    row.duplicate_of_id = duplicate_of_id
                    row.error_message = error_message
                    row.chunk_count = len(chunks)
                    row.indexed_at = now

                # Replace stored chunks & FTS5 rows atomically per document (crash-safe)
                await session.execute(
                    delete(KnowledgeChunkModel).where(KnowledgeChunkModel.document_id == final_id)
                )
                await session.execute(
                    text("DELETE FROM knowledge_fts WHERE document_id = :doc_id"),
                    {"doc_id": final_id},
                )
                for ch in chunks:
                    session.add(
                        KnowledgeChunkModel(
                            id=ch["id"],
                            document_id=final_id,
                            chunk_index=int(ch["chunk_index"]),
                            content=ch["content"],
                            metadata_json=json.dumps(ch["metadata"], ensure_ascii=False),
                            created_at=now,
                        )
                    )
                    await session.execute(
                        text(
                            "INSERT INTO knowledge_fts "
                            "(chunk_id, document_id, rel_path, group_name, project_name, sensitivity, content) "
                            "VALUES (:cid, :did, :rp, :gn, :pn, :sens, :content)"
                        ),
                        {
                            "cid": ch["id"],
                            "did": final_id,
                            "rp": rel_path,
                            "gn": group_name,
                            "pn": project_name or "",
                            "sens": sensitivity,
                            "content": ch["content"],
                        },
                    )
                await session.flush()
                return doc_to_dict(row)

    async def mark_deleted(self, doc_id: str) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(KnowledgeDocumentModel, doc_id)
                if row is not None:
                    row.status = "deleted"
                    row.chunk_count = 0
                    row.indexed_at = utc_now()
                await session.execute(
                    delete(KnowledgeChunkModel).where(KnowledgeChunkModel.document_id == doc_id)
                )
                await session.execute(
                    text("DELETE FROM knowledge_fts WHERE document_id = :doc_id"),
                    {"doc_id": doc_id},
                )

    async def list_documents(
        self, *, root_path: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(KnowledgeDocumentModel)
            if root_path:
                stmt = stmt.where(KnowledgeDocumentModel.root_path == root_path)
            if status:
                stmt = stmt.where(KnowledgeDocumentModel.status == status)
            stmt = stmt.order_by(KnowledgeDocumentModel.rel_path.asc())
            rows = (await session.execute(stmt)).scalars().all()
            return [doc_to_dict(r) for r in rows]

    async def all_chunks(self) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (await session.execute(select(KnowledgeChunkModel))).scalars().all()
            return [
                {
                    "id": r.id,
                    "document_id": r.document_id,
                    "chunk_index": r.chunk_index,
                    "content": r.content,
                    "metadata": json.loads(r.metadata_json or "{}"),
                }
                for r in rows
            ]

    async def rebuild_fts_from_chunks(self) -> int:
        chunks = await self.all_chunks()
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(text("DELETE FROM knowledge_fts"))
                for ch in chunks:
                    meta = ch["metadata"]
                    await session.execute(
                        text(
                            "INSERT INTO knowledge_fts "
                            "(chunk_id, document_id, rel_path, group_name, project_name, sensitivity, content) "
                            "VALUES (:cid, :did, :rp, :gn, :pn, :sens, :content)"
                        ),
                        {
                            "cid": ch["id"],
                            "did": ch["document_id"],
                            "rp": meta.get("rel_path", ""),
                            "gn": meta.get("group_name", "General"),
                            "pn": meta.get("project_name") or "",
                            "sens": meta.get("sensitivity", "internal"),
                            "content": ch["content"],
                        },
                    )
        return len(chunks)

    async def keyword_search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        safe_q = _safe_fts_query(query)
        if not safe_q:
            return []
        sql = text(
            """
            SELECT chunk_id, document_id, rel_path, group_name, project_name, sensitivity, content, bm25(knowledge_fts) AS score
            FROM knowledge_fts
            WHERE knowledge_fts MATCH :q
            ORDER BY score ASC
            LIMIT :limit
            """
        )
        async with self._session_factory() as session:
            rows = (await session.execute(sql, {"q": safe_q, "limit": limit})).all()
            return [
                {
                    "chunk_id": r[0],
                    "document_id": r[1],
                    "rel_path": r[2],
                    "group_name": r[3],
                    "project_name": r[4] or None,
                    "sensitivity": r[5],
                    "content": r[6],
                    "bm25": float(r[7]),
                }
                for r in rows
            ]

    async def save_eval_run(
        self,
        *,
        label: str,
        total_questions: int,
        hit_rate: float,
        recall_at_k: float,
        mrr: float,
        details: list[dict[str, Any]],
    ) -> dict[str, Any]:
        row = RagEvalRunModel(
            id=new_id("eval"),
            label=label,
            total_questions=int(total_questions),
            hit_rate=round(float(hit_rate), 4),
            recall_at_k=round(float(recall_at_k), 4),
            mrr=round(float(mrr), 4),
            details_json=json.dumps(details, ensure_ascii=False),
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return {
            "id": row.id,
            "label": row.label,
            "total_questions": row.total_questions,
            "hit_rate": row.hit_rate,
            "recall_at_k": row.recall_at_k,
            "mrr": row.mrr,
            "details": details,
            "created_at": _iso(row.created_at),
        }

    async def list_eval_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(RagEvalRunModel).order_by(RagEvalRunModel.created_at.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "label": r.label,
                    "total_questions": r.total_questions,
                    "hit_rate": r.hit_rate,
                    "recall_at_k": r.recall_at_k,
                    "mrr": r.mrr,
                    "created_at": _iso(r.created_at),
                }
                for r in rows
            ]
