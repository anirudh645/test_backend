"""Persistent background job worker, concurrency limiter, retries/dead-letter, and missed-job scheduler."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

from ..domain import ensure_utc, parse_datetime, utc_now
from ..observability import get_observer
from ..repositories.jobs_uploads import JobsUploadsRepository
from .progress import ProgressHub

JobHandler = Callable[[dict[str, Any], "JobContext"], Awaitable[Any]]


class JobCancelledError(asyncio.CancelledError):
    """Raised when a running job observes a cancellation request."""


class JobContext:
    """Handle passed into every job handler for reporting progress and checking cancellation."""

    def __init__(
        self,
        job_id: str,
        repo: JobsUploadsRepository,
        progress: ProgressHub,
    ) -> None:
        self.job_id = job_id
        self._repo = repo
        self._progress = progress

    async def report_progress(self, fraction: float, message: str = "") -> None:
        await self._progress.publish(
            channel="job",
            item_id=self.job_id,
            status="running",
            progress=max(0.0, min(1.0, fraction)),
            message=message,
        )

    async def check_cancelled(self) -> None:
        row = await self._repo.get_job(self.job_id)
        if row and row["cancel_requested"]:
            raise JobCancelledError(f"Job {self.job_id} cancelled by user.")


class JobService:
    """Coordinates persistent SQLite job execution with bounded concurrency."""

    def __init__(
        self,
        repo: JobsUploadsRepository,
        progress: ProgressHub,
        *,
        max_concurrency: int = 2,
    ) -> None:
        self._repo = repo
        self._progress = progress
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._max_concurrency = max_concurrency
        self._handlers: dict[str, JobHandler] = {}
        self._paused_types: set[str] = set()
        self._all_paused = False
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    def pause_queue(self, job_type: str | None = None) -> None:
        if job_type is None:
            self._all_paused = True
        else:
            self._paused_types.add(job_type)

    def resume_queue(self, job_type: str | None = None) -> None:
        if job_type is None:
            self._all_paused = False
            self._paused_types.clear()
        else:
            self._paused_types.discard(job_type)

    def queue_state(self) -> dict[str, Any]:
        return {
            "all_paused": self._all_paused,
            "paused_types": sorted(self._paused_types),
            "max_concurrency": self._max_concurrency,
        }

    def enrich_job(self, job: dict[str, Any]) -> dict[str, Any]:
        latest = self._progress.latest(job["id"])
        if latest is None:
            fallback_progress = 1.0 if job["status"] == "completed" else 0.0
            return {
                **job,
                "progress": fallback_progress,
                "progress_message": job.get("status_reason") or "",
            }
        return {
            **job,
            "progress": latest["progress"] if latest["progress"] is not None else (
                1.0 if job["status"] == "completed" else 0.0
            ),
            "progress_message": latest.get("message") or job.get("status_reason") or "",
        }

    def start_background(self, job: dict[str, Any]) -> asyncio.Task[Any]:
        """Dispatch a queued job immediately on the event loop without blocking the HTTP response."""
        task = asyncio.create_task(self._run_one(job), name=f"job-{job['id']}")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        priority: int = 5,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
        run_after: datetime | None = None,
        missed: bool = False,
        status_reason: str | None = None,
        schedule_id: str | None = None,
    ) -> dict[str, Any]:
        job = await self._repo.create_job(
            job_type=job_type,
            payload=payload,
            priority=priority,
            max_attempts=max_attempts,
            backoff_seconds=backoff_seconds,
            run_after=run_after,
            missed=missed,
            status_reason=status_reason,
            schedule_id=schedule_id,
        )
        await self._progress.publish(
            channel="job",
            item_id=job["id"],
            status="queued",
            progress=0.0,
            message=status_reason or f"Queued {job_type}",
            data={"job_type": job_type, "priority": priority, "missed": missed},
        )
        return job

    async def cancel(self, job_id: str) -> dict[str, Any] | None:
        job = await self._repo.get_job(job_id)
        if job is None:
            return None
        if job["status"] in {"queued", "retrying"}:
            updated = await self._repo.update_job(
                job_id,
                cancel_requested=True,
                status="cancelled",
                status_reason="Cancelled before execution.",
                finished_at=utc_now(),
            )
            await self._progress.publish(channel="job", item_id=job_id, status="cancelled", message="Cancelled")
            return updated
        return await self._repo.update_job(job_id, cancel_requested=True)

    async def retry_dead_letter(self, job_id: str) -> dict[str, Any] | None:
        job = await self._repo.get_job(job_id)
        if job is None:
            return None
        updated = await self._repo.update_job(
            job_id,
            status="queued",
            attempts=0,
            cancel_requested=False,
            last_error=None,
            status_reason="Manually re-queued from dead_letter.",
            run_after=utc_now(),
            finished_at=None,
        )
        await self._progress.publish(channel="job", item_id=job_id, status="queued", message="Manual retry queued")
        return updated

    async def _run_one(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = job["id"]
        job_type = job["job_type"]
        handler = self._handlers.get(job_type)
        observer = get_observer()

        async with self._semaphore:
            attempt = job["attempts"] + 1
            started = utc_now()
            created_at = parse_datetime(job["created_at"])
            wait_ms = max(0.0, (started - created_at).total_seconds() * 1000.0)

            await self._repo.update_job(
                job_id,
                status="running",
                attempts=attempt,
                started_at=started,
            )
            await self._progress.publish(
                channel="job",
                item_id=job_id,
                status="running",
                progress=0.05,
                message=f"Running {job_type} (attempt {attempt}/{job['max_attempts']})",
            )

            with observer.span(
                "jobs",
                f"run:{job_type}",
                metadata={"job_id": job_id, "attempt": attempt, "wait_ms": round(wait_ms, 2)},
            ) as span:
                if handler is None:
                    err = f"No handler registered for job_type='{job_type}'"
                    span.status = "error"
                    updated = await self._repo.update_job(
                        job_id,
                        status="dead_letter",
                        last_error=err,
                        status_reason=err,
                        finished_at=utc_now(),
                    )
                    await self._progress.publish(channel="job", item_id=job_id, status="dead_letter", message=err)
                    return updated  # type: ignore[return-value]

                ctx = JobContext(job_id, self._repo, self._progress)
                try:
                    await ctx.check_cancelled()
                    result = await handler(job["payload"], ctx)
                    updated = await self._repo.update_job(
                        job_id,
                        status="completed",
                        result=result,
                        last_error=None,
                        finished_at=utc_now(),
                    )
                    await self._progress.publish(
                        channel="job",
                        item_id=job_id,
                        status="completed",
                        progress=1.0,
                        message=f"Completed {job_type}",
                    )
                    return updated  # type: ignore[return-value]
                except JobCancelledError:
                    span.status = "cancelled"
                    updated = await self._repo.update_job(
                        job_id,
                        status="cancelled",
                        status_reason="Cancelled while running.",
                        finished_at=utc_now(),
                    )
                    await self._progress.publish(channel="job", item_id=job_id, status="cancelled", message="Cancelled")
                    return updated  # type: ignore[return-value]
                except Exception as exc:
                    span.status = "error"
                    err_text = f"{type(exc).__name__}: {exc}"
                    if attempt >= job["max_attempts"]:
                        updated = await self._repo.update_job(
                            job_id,
                            status="dead_letter",
                            last_error=err_text,
                            status_reason=f"Moved to dead_letter after {attempt} failed attempts.",
                            finished_at=utc_now(),
                        )
                        await self._progress.publish(
                            channel="job",
                            item_id=job_id,
                            status="dead_letter",
                            message=err_text,
                        )
                        return updated  # type: ignore[return-value]

                    delay = float(job["backoff_seconds"]) * (2 ** (attempt - 1))
                    next_time = utc_now() + timedelta(seconds=delay)
                    updated = await self._repo.update_job(
                        job_id,
                        status="retrying",
                        last_error=err_text,
                        status_reason=f"Attempt {attempt} failed; retrying in {delay:.1f}s.",
                        run_after=next_time,
                    )
                    await self._progress.publish(
                        channel="job",
                        item_id=job_id,
                        status="retrying",
                        message=f"Retry in {delay:.1f}s: {err_text}",
                    )
                    return updated  # type: ignore[return-value]

    async def run_due_once(self, *, now: datetime | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Poll and execute due jobs concurrently up to `max_concurrency`."""
        if self._all_paused:
            return []
        ref = ensure_utc(now) if now else utc_now()
        due = await self._repo.fetch_due_jobs(
            now=ref, excluded_types=self._paused_types or None, limit=limit
        )
        if not due:
            return []
        return list(await asyncio.gather(*(self._run_one(j) for j in due)))

    async def reconcile_schedules(self, *, now: datetime | None = None) -> dict[str, list[dict[str, Any]]]:
        """Reconcile due/missed scheduled jobs using each schedule's policy (run_late/merge/drop)."""
        ref = ensure_utc(now) if now else utc_now()
        schedules = await self._repo.list_schedules(enabled_only=True)
        outcomes: dict[str, list[dict[str, Any]]] = {"enqueued": [], "dropped": []}

        for sch in schedules:
            next_run = parse_datetime(sch["next_run_at"])
            if next_run > ref:
                continue

            tz = ZoneInfo(sch["timezone"])
            missed_runs: list[datetime] = []
            new_next_run: datetime | None = None

            if sch["recurrence_rule"]:
                naive_start = next_run.astimezone(tz).replace(tzinfo=None)
                naive_ref = ref.astimezone(tz).replace(tzinfo=None)
                rule = rrulestr(sch["recurrence_rule"], dtstart=naive_start)
                due_list = rule.between(naive_start, naive_ref, inc=True)
                missed_runs = [d.replace(tzinfo=tz).astimezone(timezone.utc) for d in due_list]
                after = rule.after(naive_ref, inc=False)
                new_next_run = after.replace(tzinfo=tz).astimezone(timezone.utc) if after else None
            else:
                missed_runs = [next_run]
                new_next_run = None

            if not missed_runs:
                continue

            policy = sch["missed_policy"]
            is_late = (ref - missed_runs[0]) > timedelta(minutes=1)

            if policy == "drop":
                for occ in missed_runs:
                    dropped = await self._repo.create_job(
                        job_type=sch["job_type"],
                        payload=sch["payload"],
                        priority=sch["priority"],
                        status="dropped",
                        missed=True,
                        schedule_id=sch["id"],
                        status_reason=f"Dropped missed run from {occ.isoformat()} (policy=drop).",
                    )
                    outcomes["dropped"].append(dropped)
            elif policy == "merge":
                reason = (
                    f"Merged {len(missed_runs)} missed runs into 1 (policy=merge)."
                    if len(missed_runs) > 1
                    else "Scheduled run due."
                )
                job = await self.enqueue(
                    sch["job_type"],
                    sch["payload"],
                    priority=sch["priority"],
                    missed=is_late,
                    schedule_id=sch["id"],
                    status_reason=reason,
                )
                outcomes["enqueued"].append(job)
            else:  # run_late
                for occ in missed_runs:
                    reason = (
                        f"Running late for missed time {occ.isoformat()} (policy=run_late)."
                        if is_late
                        else "Scheduled run due."
                    )
                    job = await self.enqueue(
                        sch["job_type"],
                        sch["payload"],
                        priority=sch["priority"],
                        missed=is_late,
                        schedule_id=sch["id"],
                        status_reason=reason,
                    )
                    outcomes["enqueued"].append(job)

            if new_next_run is not None:
                await self._repo.update_schedule(
                    sch["id"], last_run_at=ref, next_run_at=new_next_run
                )
            else:
                await self._repo.update_schedule(
                    sch["id"], last_run_at=ref, enabled=False
                )

        return outcomes
