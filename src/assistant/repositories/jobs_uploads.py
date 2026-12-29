"""SQLite repository for persistent background jobs, scheduled jobs, and resumable uploads."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import JobModel, ScheduledJobModel, UploadSessionModel
from ..domain import ensure_utc, new_id, utc_now


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def job_row_to_dict(row: JobModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "job_type": row.job_type,
        "payload": json.loads(row.payload_json or "{}"),
        "priority": row.priority,
        "status": row.status,
        "attempts": row.attempts,
        "max_attempts": row.max_attempts,
        "backoff_seconds": row.backoff_seconds,
        "run_after": _iso(row.run_after),
        "missed": row.missed,
        "status_reason": row.status_reason,
        "last_error": row.last_error,
        "result": json.loads(row.result_json) if row.result_json else None,
        "schedule_id": row.schedule_id,
        "cancel_requested": row.cancel_requested,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


def schedule_row_to_dict(row: ScheduledJobModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "job_type": row.job_type,
        "payload": json.loads(row.payload_json or "{}"),
        "priority": row.priority,
        "timezone": row.timezone,
        "next_run_at": _iso(row.next_run_at),
        "recurrence_rule": row.recurrence_rule,
        "missed_policy": row.missed_policy,
        "enabled": row.enabled,
        "last_run_at": _iso(row.last_run_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def upload_row_to_dict(row: UploadSessionModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "filename": row.filename,
        "expected_size": row.expected_size,
        "received_bytes": row.received_bytes,
        "expected_sha256": row.expected_sha256,
        "final_path": row.final_path,
        "status": row.status,
        "inspection": json.loads(row.inspection_json) if row.inspection_json else None,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


class JobsUploadsRepository:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    async def create_job(
        self,
        *,
        job_type: str,
        payload: dict[str, Any] | None = None,
        priority: int = 5,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
        run_after: datetime | None = None,
        status: str = "queued",
        missed: bool = False,
        status_reason: str | None = None,
        schedule_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        row = JobModel(
            id=new_id("job"),
            job_type=job_type,
            payload_json=json.dumps(payload or {}, ensure_ascii=False),
            priority=int(priority),
            status=status,
            attempts=0,
            max_attempts=int(max_attempts),
            backoff_seconds=float(backoff_seconds),
            run_after=ensure_utc(run_after) if run_after else now,
            missed=missed,
            status_reason=status_reason,
            schedule_id=schedule_id,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return job_row_to_dict(row)

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.get(JobModel, job_id)
            return job_row_to_dict(row) if row else None

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(JobModel)
            if status:
                stmt = stmt.where(JobModel.status == status)
            if job_type:
                stmt = stmt.where(JobModel.job_type == job_type)
            stmt = stmt.order_by(JobModel.priority.asc(), JobModel.created_at.asc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [job_row_to_dict(r) for r in rows]

    async def fetch_due_jobs(
        self, *, now: datetime, excluded_types: set[str] | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(JobModel).where(
                JobModel.status.in_(["queued", "retrying"]),
                JobModel.run_after <= ensure_utc(now),
            )
            if excluded_types:
                stmt = stmt.where(~JobModel.job_type.in_(excluded_types))
            stmt = stmt.order_by(JobModel.priority.asc(), JobModel.run_after.asc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [job_row_to_dict(r) for r in rows]

    async def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(JobModel, job_id)
                if row is None:
                    return None
                for k, v in fields.items():
                    if k == "result":
                        row.result_json = json.dumps(v, ensure_ascii=False, default=str) if v is not None else None
                    elif k == "payload":
                        row.payload_json = json.dumps(v, ensure_ascii=False, default=str)
                    else:
                        setattr(row, k, v)
                row.updated_at = utc_now()
            return job_row_to_dict(row)

    # ------------------------------------------------------------------
    # Scheduled Jobs
    # ------------------------------------------------------------------
    async def create_schedule(
        self,
        *,
        name: str,
        job_type: str,
        next_run_at: datetime,
        timezone: str = "Asia/Kolkata",
        recurrence_rule: str | None = None,
        missed_policy: str = "run_late",
        priority: int = 5,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        row = ScheduledJobModel(
            id=new_id("sch"),
            name=name.strip(),
            job_type=job_type,
            payload_json=json.dumps(payload or {}, ensure_ascii=False),
            priority=priority,
            timezone=timezone,
            next_run_at=ensure_utc(next_run_at, assume_tz=timezone),
            recurrence_rule=recurrence_rule,
            missed_policy=missed_policy,
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return schedule_row_to_dict(row)

    async def list_schedules(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(ScheduledJobModel)
            if enabled_only:
                stmt = stmt.where(ScheduledJobModel.enabled.is_(True))
            stmt = stmt.order_by(ScheduledJobModel.next_run_at.asc())
            rows = (await session.execute(stmt)).scalars().all()
            return [schedule_row_to_dict(r) for r in rows]

    async def delete_schedule(self, schedule_id: str) -> bool:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(ScheduledJobModel, schedule_id)
                if row is None:
                    return False
                await session.delete(row)
                return True

    async def update_schedule(self, schedule_id: str, **fields: Any) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(ScheduledJobModel, schedule_id)
                if row is None:
                    return None
                for k, v in fields.items():
                    setattr(row, k, v)
                row.updated_at = utc_now()
            return schedule_row_to_dict(row)

    # ------------------------------------------------------------------
    # Upload Sessions
    # ------------------------------------------------------------------
    async def create_upload(
        self,
        *,
        upload_id: str,
        filename: str,
        expected_size: int,
        expected_sha256: str | None,
        temp_path: str,
    ) -> dict[str, Any]:
        now = utc_now()
        row = UploadSessionModel(
            id=upload_id,
            filename=filename,
            expected_size=int(expected_size),
            received_bytes=0,
            expected_sha256=expected_sha256,
            temp_path=temp_path,
            status="uploading",
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return upload_row_to_dict(row)

    async def get_upload_raw(self, upload_id: str) -> UploadSessionModel | None:
        async with self._session_factory() as session:
            return await session.get(UploadSessionModel, upload_id)

    async def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        row = await self.get_upload_raw(upload_id)
        return upload_row_to_dict(row) if row else None

    async def update_upload(self, upload_id: str, **fields: Any) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(UploadSessionModel, upload_id)
                if row is None:
                    return None
                for k, v in fields.items():
                    if k == "inspection":
                        row.inspection_json = json.dumps(v, ensure_ascii=False) if v is not None else None
                    else:
                        setattr(row, k, v)
                row.updated_at = utc_now()
            return upload_row_to_dict(row)
