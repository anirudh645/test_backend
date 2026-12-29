"""Repository for meeting commitments, long-term memory facts/conflicts, and workflow runs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import (
    CommitmentModel,
    MemoryConflictModel,
    MemoryFactModel,
    WorkflowRunModel,
)
from ..domain import new_id, utc_now


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _commitment_dict(r: CommitmentModel) -> dict[str, Any]:
    return {
        "id": r.id,
        "source_hash": r.source_hash,
        "meeting_title": r.meeting_title,
        "meeting_date": r.meeting_date,
        "speaker": r.speaker,
        "owner": r.owner,
        "statement": r.statement,
        "due_hint": r.due_hint,
        "status": r.status,
        "task_id": r.task_id,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
    }


def _fact_dict(r: MemoryFactModel) -> dict[str, Any]:
    return {
        "id": r.id,
        "fact_key": r.fact_key,
        "value": r.value,
        "category": r.category,
        "source_type": r.source_type,
        "source_id": r.source_id,
        "source_excerpt": r.source_excerpt,
        "confidence": float(r.confidence),
        "status": r.status,
        "superseded_by_id": r.superseded_by_id,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
        "expires_at": _iso(r.expires_at),
    }


def _run_dict(r: WorkflowRunModel) -> dict[str, Any]:
    return {
        "id": r.id,
        "thread_id": r.thread_id,
        "parent_thread_id": r.parent_thread_id,
        "parent_checkpoint_id": r.parent_checkpoint_id,
        "workflow_name": r.workflow_name,
        "status": r.status,
        "input": json.loads(r.input_json or "{}"),
        "output": json.loads(r.output_json) if r.output_json else None,
        "error_message": r.error_message,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
    }


class WorkflowMemoryRepository:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    # ------------------------------------------------------------------
    # Commitments (idempotent by source_hash)
    # ------------------------------------------------------------------
    async def get_commitment_by_hash(self, source_hash: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            stmt = select(CommitmentModel).where(CommitmentModel.source_hash == source_hash)
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _commitment_dict(row) if row else None

    async def create_commitment(
        self,
        *,
        source_hash: str,
        meeting_title: str,
        meeting_date: str,
        speaker: str,
        owner: str | None,
        statement: str,
        due_hint: str | None,
        task_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a commitment if its source_hash does not exist yet. Returns `(row, created)`."""
        existing = await self.get_commitment_by_hash(source_hash)
        if existing is not None:
            return existing, False
        now = utc_now()
        row = CommitmentModel(
            id=new_id("cmt"),
            source_hash=source_hash,
            meeting_title=meeting_title,
            meeting_date=meeting_date,
            speaker=speaker,
            owner=owner,
            statement=statement,
            due_hint=due_hint,
            status="open",
            task_id=task_id,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return _commitment_dict(row), True

    async def list_commitments(self, *, status: str | None = None) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(CommitmentModel)
            if status:
                stmt = stmt.where(CommitmentModel.status == status)
            stmt = stmt.order_by(CommitmentModel.created_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [_commitment_dict(r) for r in rows]

    async def close_commitment(self, commitment_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(CommitmentModel, commitment_id)
                if row is None:
                    return None
                row.status = "closed"
                row.updated_at = utc_now()
                return _commitment_dict(row)

    # ------------------------------------------------------------------
    # Long-term memory facts & conflicts
    # ------------------------------------------------------------------
    async def create_fact(
        self,
        *,
        fact_key: str,
        value: str,
        category: str,
        source_type: str,
        source_id: str,
        source_excerpt: str,
        confidence: float,
        status: str = "active",
        expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        row = MemoryFactModel(
            id=new_id("fact"),
            fact_key=fact_key.strip().lower(),
            value=value.strip(),
            category=category,
            source_type=source_type,
            source_id=source_id,
            source_excerpt=source_excerpt[:500],
            confidence=max(0.0, min(1.0, float(confidence))),
            status=status,
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return _fact_dict(row)

    async def get_fact(self, fact_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.get(MemoryFactModel, fact_id)
            return _fact_dict(row) if row else None

    async def list_facts(
        self, *, fact_key: str | None = None, status: str | None = "active"
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(MemoryFactModel)
            if fact_key:
                stmt = stmt.where(MemoryFactModel.fact_key == fact_key.strip().lower())
            if status:
                stmt = stmt.where(MemoryFactModel.status == status)
            stmt = stmt.order_by(MemoryFactModel.updated_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [_fact_dict(r) for r in rows]

    async def update_fact(self, fact_id: str, **fields: Any) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(MemoryFactModel, fact_id)
                if row is None:
                    return None
                for k, v in fields.items():
                    setattr(row, k, v)
                row.updated_at = utc_now()
                return _fact_dict(row)

    async def create_conflict(
        self, *, fact_key: str, fact_a_id: str, fact_b_id: str, reason: str
    ) -> dict[str, Any]:
        row = MemoryConflictModel(
            id=new_id("mcf"),
            fact_key=fact_key.strip().lower(),
            fact_a_id=fact_a_id,
            fact_b_id=fact_b_id,
            reason=reason,
            resolved=False,
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return {
            "id": row.id,
            "fact_key": row.fact_key,
            "fact_a_id": row.fact_a_id,
            "fact_b_id": row.fact_b_id,
            "reason": row.reason,
            "resolved": row.resolved,
        }

    async def list_conflicts(self, *, unresolved_only: bool = True) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(MemoryConflictModel)
            if unresolved_only:
                stmt = stmt.where(MemoryConflictModel.resolved.is_(False))
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "fact_key": r.fact_key,
                    "fact_a_id": r.fact_a_id,
                    "fact_b_id": r.fact_b_id,
                    "reason": r.reason,
                    "resolved": r.resolved,
                }
                for r in rows
            ]

    # ------------------------------------------------------------------
    # Workflow runs (replay, branch, side-by-side comparison)
    # ------------------------------------------------------------------
    async def create_run(
        self,
        *,
        thread_id: str,
        workflow_name: str,
        input_data: dict[str, Any],
        parent_thread_id: str | None = None,
        parent_checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        row = WorkflowRunModel(
            id=new_id("wfr"),
            thread_id=thread_id,
            parent_thread_id=parent_thread_id,
            parent_checkpoint_id=parent_checkpoint_id,
            workflow_name=workflow_name,
            status="running",
            input_json=json.dumps(input_data, ensure_ascii=False, default=str),
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return _run_dict(row)

    async def finish_run(
        self, run_id: str, *, status: str, output_data: dict[str, Any] | None = None, error_message: str | None = None
    ) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(WorkflowRunModel, run_id)
                if row is None:
                    return None
                row.status = status
                row.output_json = json.dumps(output_data, ensure_ascii=False, default=str) if output_data is not None else None
                row.error_message = error_message
                row.updated_at = utc_now()
                return _run_dict(row)

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.get(WorkflowRunModel, run_id)
            return _run_dict(row) if row else None

    async def list_runs(self, *, workflow_name: str | None = None) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(WorkflowRunModel)
            if workflow_name:
                stmt = stmt.where(WorkflowRunModel.workflow_name == workflow_name)
            stmt = stmt.order_by(WorkflowRunModel.created_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [_run_dict(r) for r in rows]
