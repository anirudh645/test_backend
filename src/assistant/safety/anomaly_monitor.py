"""Anomaly alerting for unusual API spend, unusual file-access bursts, and prompt injections."""

from __future__ import annotations

import json
import time
from collections import deque
from datetime import timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import SafetyAlertModel
from ..domain import new_id, utc_now


def _iso(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class AnomalyMonitor:
    def __init__(
        self,
        db: Database | async_sessionmaker[AsyncSession],
        *,
        file_burst_limit: int = 20,
        file_burst_window_seconds: float = 60.0,
    ) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db
        self.file_burst_limit = file_burst_limit
        self.file_burst_window_seconds = file_burst_window_seconds
        self._file_reads: dict[str, deque[float]] = {}

    async def raise_alert(
        self,
        *,
        alert_type: str,
        severity: str = "warning",
        actor: str = "system",
        message: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = SafetyAlertModel(
            id=new_id("alt"),
            alert_type=alert_type,
            severity=severity,
            actor=actor,
            message=message,
            details_json=json.dumps(details or {}, ensure_ascii=False),
            acknowledged=False,
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return {
            "id": row.id,
            "alert_type": row.alert_type,
            "severity": row.severity,
            "actor": row.actor,
            "message": row.message,
            "details": details or {},
            "acknowledged": False,
            "created_at": _iso(row.created_at),
        }

    async def check_spend(
        self, *, total_spend_usd: float, threshold_usd: float, actor: str = "llm_gateway"
    ) -> dict[str, Any] | None:
        if threshold_usd > 0 and total_spend_usd >= threshold_usd:
            return await self.raise_alert(
                alert_type="spend_spike",
                severity="warning",
                actor=actor,
                message=(
                    f"LLM spend (${total_spend_usd:.4f}) reached/exceeded alert threshold "
                    f"(${threshold_usd:.4f})."
                ),
                details={"total_spend_usd": total_spend_usd, "threshold_usd": threshold_usd},
            )
        return None

    async def record_file_access(self, actor: str, resource: str) -> dict[str, Any] | None:
        now = time.monotonic()
        cutoff = now - self.file_burst_window_seconds
        bucket = self._file_reads.setdefault(actor, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        bucket.append(now)
        if len(bucket) > self.file_burst_limit:
            return await self.raise_alert(
                alert_type="file_burst",
                severity="warning",
                actor=actor,
                message=(
                    f"Unusual file access burst by '{actor}': {len(bucket)} reads within "
                    f"{int(self.file_burst_window_seconds)}s (latest: {resource})."
                ),
                details={"count": len(bucket), "limit": self.file_burst_limit, "latest": resource},
            )
        return None

    async def list_alerts(self, *, unacknowledged_only: bool = False) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(SafetyAlertModel)
            if unacknowledged_only:
                stmt = stmt.where(SafetyAlertModel.acknowledged.is_(False))
            stmt = stmt.order_by(SafetyAlertModel.created_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "alert_type": r.alert_type,
                    "severity": r.severity,
                    "actor": r.actor,
                    "message": r.message,
                    "details": json.loads(r.details_json or "{}"),
                    "acknowledged": r.acknowledged,
                    "created_at": _iso(r.created_at),
                }
                for r in rows
            ]
