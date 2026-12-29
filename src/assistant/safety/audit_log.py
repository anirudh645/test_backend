"""Tamper-evident append-only SHA-256 hash-chained audit log."""

from __future__ import annotations

import hashlib
import json
from datetime import timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import AuditLogModel
from ..domain import new_id, utc_now
from ..logging_setup import redact_data
from ..observability import current_run_id

GENESIS_HASH = "0" * 64


def _compute_entry_hash(
    *,
    prev_hash: str,
    entry_id: str,
    actor: str,
    action: str,
    resource: str,
    decision: str,
    reason: str,
    details_json: str,
    created_at_iso: str,
) -> str:
    body = json.dumps(
        {
            "prev_hash": prev_hash,
            "id": entry_id,
            "actor": actor,
            "action": action,
            "resource": resource,
            "decision": decision,
            "reason": reason,
            "details_json": details_json,
            "created_at": created_at_iso,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _iso(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class AuditLogService:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    async def record(
        self,
        *,
        actor: str,
        action: str,
        resource: str = "",
        decision: str = "allow",
        reason: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry_id = new_id("aud")
        now = utc_now()
        safe_details = json.dumps(redact_data(details or {}), ensure_ascii=False, sort_keys=True)

        async with self._session_factory() as session:
            async with session.begin():
                last = (
                    await session.execute(
                        select(AuditLogModel).order_by(AuditLogModel.seq.desc()).limit(1)
                    )
                ).scalar_one_or_none()
                prev_hash = last.entry_hash if last else GENESIS_HASH
                entry_hash = _compute_entry_hash(
                    prev_hash=prev_hash,
                    entry_id=entry_id,
                    actor=actor,
                    action=action,
                    resource=resource,
                    decision=decision,
                    reason=reason,
                    details_json=safe_details,
                    created_at_iso=now.isoformat(),
                )
                row = AuditLogModel(
                    id=entry_id,
                    run_id=current_run_id(),
                    actor=actor,
                    action=action,
                    resource=resource,
                    decision=decision,
                    reason=reason,
                    details_json=safe_details,
                    prev_hash=prev_hash,
                    entry_hash=entry_hash,
                    created_at=now,
                )
                session.add(row)
                await session.flush()
                return {
                    "seq": row.seq,
                    "id": row.id,
                    "run_id": row.run_id,
                    "actor": row.actor,
                    "action": row.action,
                    "resource": row.resource,
                    "decision": row.decision,
                    "reason": row.reason,
                    "details": json.loads(row.details_json),
                    "prev_hash": row.prev_hash,
                    "entry_hash": row.entry_hash,
                    "created_at": _iso(row.created_at),
                }

    async def list_entries(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        decision: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(AuditLogModel)
            if actor:
                stmt = stmt.where(AuditLogModel.actor == actor)
            if action:
                stmt = stmt.where(AuditLogModel.action == action)
            if decision:
                stmt = stmt.where(AuditLogModel.decision == decision)
            stmt = stmt.order_by(AuditLogModel.seq.asc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "seq": r.seq,
                    "id": r.id,
                    "run_id": r.run_id,
                    "actor": r.actor,
                    "action": r.action,
                    "resource": r.resource,
                    "decision": r.decision,
                    "reason": r.reason,
                    "details": json.loads(r.details_json or "{}"),
                    "prev_hash": r.prev_hash,
                    "entry_hash": r.entry_hash,
                    "created_at": _iso(r.created_at),
                }
                for r in rows
            ]

    async def verify_integrity(self) -> dict[str, Any]:
        """Recompute the SHA-256 hash chain from genesis to detect tampering or deletions."""
        async with self._session_factory() as session:
            rows = (
                await session.execute(select(AuditLogModel).order_by(AuditLogModel.seq.asc()))
            ).scalars().all()

        expected_prev = GENESIS_HASH
        for row in rows:
            if row.prev_hash != expected_prev:
                return {
                    "valid": False,
                    "checked_entries": len(rows),
                    "broken_at_seq": row.seq,
                    "broken_at_id": row.id,
                    "reason": "Hash chain link mismatch (row deleted or reordered).",
                }
            recomputed = _compute_entry_hash(
                prev_hash=row.prev_hash,
                entry_id=row.id,
                actor=row.actor,
                action=row.action,
                resource=row.resource,
                decision=row.decision,
                reason=row.reason,
                details_json=row.details_json,
                created_at_iso=_iso(row.created_at),
            )
            if row.entry_hash != recomputed:
                return {
                    "valid": False,
                    "checked_entries": len(rows),
                    "broken_at_seq": row.seq,
                    "broken_at_id": row.id,
                    "reason": "Entry payload hash mismatch (historical record altered).",
                }
            expected_prev = row.entry_hash

        return {
            "valid": True,
            "checked_entries": len(rows),
            "head_hash": expected_prev,
        }
