"""FastAPI route handlers wired strictly to the M3 service layer and M1 SettingsManager."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Awaitable

from fastapi import APIRouter, Body, Header, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from ..db.models import IdempotencyKeyModel
from ..domain import EventRecord, TaskStatus, parse_datetime, utc_now
from ..observability import get_observer
from .errors import IdempotencyConflictError
from .schemas import (
    EventCreateRequest,
    EventExceptionRequest,
    EventReadResponse,
    EventUpdateRequest,
    FileMoveRequest,
    FileWriteRequest,
    HookCreateRequest,
    NoteCreateRequest,
    NoteReadResponse,
    NoteUpdateRequest,
    RestoreVersionRequest,
    SettingsPatchRequest,
    SettingsReadResponse,
    TaskCreateRequest,
    TaskReadResponse,
    TaskUpdateRequest,
)


def _hash_payload(method: str, path: str, body: dict[str, Any]) -> str:
    canonical = json.dumps({"method": method, "path": path, "body": body}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _run_idempotent(
    request: Request,
    *,
    idempotency_key: str | None,
    payload: dict[str, Any],
    status_code: int,
    action: Callable[[], Awaitable[dict[str, Any]]],
) -> JSONResponse:
    if not idempotency_key:
        data = await action()
        return JSONResponse(status_code=status_code, content=data)

    container = request.app.state.container
    req_hash = _hash_payload(request.method, request.url.path, payload)

    async with container.db.session_factory() as session:
        existing = await session.get(IdempotencyKeyModel, idempotency_key)
        if existing is not None:
            if existing.request_hash != req_hash:
                raise IdempotencyConflictError(
                    f"Idempotency-Key '{idempotency_key}' was already used with a different request payload."
                )
            cached = json.loads(existing.response_json)
            return JSONResponse(
                status_code=existing.status_code,
                content=cached,
                headers={"X-Idempotent-Replay": "true"},
            )

    result = await action()
    async with container.db.session_factory() as session:
        async with session.begin():
            session.add(
                IdempotencyKeyModel(
                    key=idempotency_key,
                    method=request.method,
                    path=request.url.path,
                    request_hash=req_hash,
                    status_code=status_code,
                    response_json=json.dumps(result, ensure_ascii=False, default=str),
                    created_at=utc_now(),
                )
            )
    return JSONResponse(status_code=status_code, content=result)


def build_router() -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Health (public)
    # ------------------------------------------------------------------
    @router.get("/health", tags=["system"])
    async def health(request: Request) -> dict[str, Any]:
        c = request.app.state.container
        settings = c.settings_manager.get()
        return {
            "status": "ok",
            "api_version": "1",
            "observability_dir": str(settings.paths.observability_dir),
            "logs_dir": str(settings.paths.logs_dir),
        }

    # ------------------------------------------------------------------
    # Settings hot-reload API (wraps M1 SettingsManager directly)
    # ------------------------------------------------------------------
    @router.get("/api/v1/settings", response_model=SettingsReadResponse, tags=["settings"])
    async def get_settings(request: Request) -> dict[str, Any]:
        return request.app.state.container.settings_manager.export_safe()

    @router.patch("/api/v1/settings", tags=["settings"])
    async def patch_settings(body: SettingsPatchRequest, request: Request) -> dict[str, Any]:
        manager = request.app.state.container.settings_manager
        diff = manager.update(body.changes, source="api_patch")
        return {
            "changed": {k: {"old": v[0], "new": v[1]} for k, v in diff.items()},
            **manager.export_safe(),
        }

    @router.post("/api/v1/settings/reload", tags=["settings"])
    async def reload_settings(request: Request) -> dict[str, Any]:
        manager = request.app.state.container.settings_manager
        diff = manager.reload()
        return {
            "changed": {k: {"old": v[0], "new": v[1]} for k, v in diff.items()},
            **manager.export_safe(),
        }

    @router.post("/api/v1/settings/undo", tags=["settings"])
    async def undo_settings(request: Request) -> dict[str, Any]:
        manager = request.app.state.container.settings_manager
        diff = manager.undo()
        return {
            "changed": {k: {"old": v[0], "new": v[1]} for k, v in diff.items()},
            **manager.export_safe(),
        }

    def _resolve_profile_root(request: Request):
        from pathlib import Path

        data_root = request.app.state.container.settings_manager.get().paths.root
        if (data_root / "profile" / "settings-profiles.json").is_file() or (
            data_root / "profile" / "profile.json"
        ).is_file():
            return data_root
        return Path(__file__).resolve().parents[4] / "seed_data"

    @router.get("/api/v1/settings/profiles", tags=["settings"])
    async def list_settings_profiles(request: Request) -> dict[str, Any]:
        from ..seed_loader import load_raw_profile_dict, load_settings_profiles

        manager = request.app.state.container.settings_manager
        active_id = manager.get().active_profile
        seed_root = _resolve_profile_root(request)
        profiles = load_settings_profiles(seed_root)
        user_profile = load_raw_profile_dict(seed_root) or {}
        return {
            "active_profile": active_id,
            "user_profile": {
                "name": user_profile.get("name"),
                "display_name": user_profile.get("display_name"),
                "title": user_profile.get("title"),
            },
            "profiles": [
                {
                    "id": pid,
                    "label": p.name,
                    "settings": dict(p.settings),
                    "is_active": pid == active_id,
                }
                for pid, p in profiles.items()
            ],
        }

    @router.post("/api/v1/settings/profiles/{profile_id}/apply", tags=["settings"])
    async def apply_settings_profile(profile_id: str, request: Request) -> dict[str, Any]:
        from ..seed_loader import load_settings_profiles

        seed_root = _resolve_profile_root(request)
        profiles = load_settings_profiles(seed_root)
        preset = profiles.get(profile_id)
        if preset is None:
            raise FileNotFoundError(f"Settings profile '{profile_id}' not found.")

        manager = request.app.state.container.settings_manager
        changes: dict[str, Any] = {"active_profile": profile_id, **preset.settings}
        diff = manager.update(changes, source="profile")
        return {
            "active_profile": profile_id,
            "label": preset.name,
            "applied": dict(preset.settings),
            "changed": {k: {"old": v[0], "new": v[1]} for k, v in diff.items()},
            **manager.export_safe(),
        }

    # ------------------------------------------------------------------
    # Notes
    # ------------------------------------------------------------------
    @router.post("/api/v1/notes", response_model=NoteReadResponse, status_code=201, tags=["notes"])
    async def create_note(
        body: NoteCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        svc = request.app.state.container.notes
        return await _run_idempotent(
            request,
            idempotency_key=idempotency_key,
            payload=body.model_dump(mode="json"),
            status_code=201,
            action=lambda: _create_note_dict(svc, body),
        )

    async def _create_note_dict(svc, body: NoteCreateRequest) -> dict[str, Any]:
        note = await svc.create(
            title=body.title,
            content=body.content,
            tags=body.tags,
            project_id=body.project_id,
            sensitivity=body.sensitivity,
        )
        return note.to_dict()

    @router.get("/api/v1/notes", response_model=list[NoteReadResponse], tags=["notes"])
    async def list_notes(
        request: Request,
        include_deleted: bool = False,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        notes = await request.app.state.container.notes.list(
            include_deleted=include_deleted, project_id=project_id
        )
        return [n.to_dict() for n in notes]

    @router.get("/api/v1/notes/{note_id}", response_model=NoteReadResponse, tags=["notes"])
    async def get_note(note_id: str, request: Request, include_deleted: bool = False) -> dict[str, Any]:
        return (await request.app.state.container.notes.get(note_id, include_deleted=include_deleted)).to_dict()

    @router.patch("/api/v1/notes/{note_id}", response_model=NoteReadResponse, tags=["notes"])
    async def update_note(note_id: str, body: NoteUpdateRequest, request: Request) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        note = await request.app.state.container.notes.update(
            note_id, changes, expected_version=body.expected_version
        )
        return note.to_dict()

    @router.delete("/api/v1/notes/{note_id}", response_model=NoteReadResponse, tags=["notes"])
    async def delete_note(
        note_id: str,
        request: Request,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        return (await request.app.state.container.notes.delete(note_id, expected_version=expected_version)).to_dict()

    @router.post("/api/v1/notes/{note_id}/restore", response_model=NoteReadResponse, tags=["notes"])
    async def restore_note(
        note_id: str,
        request: Request,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        return (await request.app.state.container.notes.restore(note_id, expected_version=expected_version)).to_dict()

    @router.get("/api/v1/notes/{note_id}/history", tags=["notes"])
    async def note_history(note_id: str, request: Request) -> list[dict[str, Any]]:
        revs = await request.app.state.container.notes.history(note_id)
        return [
            {
                "id": r.id,
                "version": r.version,
                "operation": r.operation,
                "actor": r.actor,
                "changed_fields": r.changed_fields,
                "snapshot": r.snapshot,
                "created_at": r.created_at.isoformat(),
            }
            for r in revs
        ]

    @router.post("/api/v1/notes/{note_id}/restore-version", response_model=NoteReadResponse, tags=["notes"])
    async def restore_note_version(
        note_id: str, body: RestoreVersionRequest, request: Request
    ) -> dict[str, Any]:
        note = await request.app.state.container.notes.restore_version(
            note_id, body.target_version, expected_version=body.expected_version
        )
        return note.to_dict()

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    @router.post("/api/v1/tasks", response_model=TaskReadResponse, status_code=201, tags=["tasks"])
    async def create_task(
        body: TaskCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        svc = request.app.state.container.tasks
        return await _run_idempotent(
            request,
            idempotency_key=idempotency_key,
            payload=body.model_dump(mode="json"),
            status_code=201,
            action=lambda: _create_task_dict(svc, body),
        )

    async def _create_task_dict(svc, body: TaskCreateRequest) -> dict[str, Any]:
        task = await svc.create(
            title=body.title,
            description=body.description,
            status=body.status,
            priority=body.priority,
            due_at=body.due_at,
            timezone=body.timezone,
            tags=body.tags,
            project=body.project,
            project_id=body.project_id,
            recurrence_rule=body.recurrence_rule,
        )
        return task.to_dict()

    @router.get("/api/v1/tasks", response_model=list[TaskReadResponse], tags=["tasks"])
    async def list_tasks(
        request: Request,
        include_deleted: bool = False,
        status: TaskStatus | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        tasks = await request.app.state.container.tasks.list(
            include_deleted=include_deleted, status=status, project_id=project_id
        )
        return [t.to_dict() for t in tasks]

    @router.get("/api/v1/tasks/{task_id}", response_model=TaskReadResponse, tags=["tasks"])
    async def get_task(task_id: str, request: Request, include_deleted: bool = False) -> dict[str, Any]:
        return (await request.app.state.container.tasks.get(task_id, include_deleted=include_deleted)).to_dict()

    @router.patch("/api/v1/tasks/{task_id}", response_model=TaskReadResponse, tags=["tasks"])
    async def update_task(task_id: str, body: TaskUpdateRequest, request: Request) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        task = await request.app.state.container.tasks.update(
            task_id, changes, expected_version=body.expected_version
        )
        return task.to_dict()

    @router.delete("/api/v1/tasks/{task_id}", response_model=TaskReadResponse, tags=["tasks"])
    async def delete_task(
        task_id: str,
        request: Request,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        return (await request.app.state.container.tasks.delete(task_id, expected_version=expected_version)).to_dict()

    @router.post("/api/v1/tasks/{task_id}/restore", response_model=TaskReadResponse, tags=["tasks"])
    async def restore_task(
        task_id: str,
        request: Request,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        return (await request.app.state.container.tasks.restore(task_id, expected_version=expected_version)).to_dict()

    # ------------------------------------------------------------------
    # Calendar Events & DST-safe recurring agenda
    # ------------------------------------------------------------------
    @router.post("/api/v1/events", response_model=EventReadResponse, status_code=201, tags=["calendar"])
    async def create_event(
        body: EventCreateRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        svc = request.app.state.container.calendar
        return await _run_idempotent(
            request,
            idempotency_key=idempotency_key,
            payload=body.model_dump(mode="json"),
            status_code=201,
            action=lambda: _create_event_dict(svc, body),
        )

    async def _create_event_dict(svc, body: EventCreateRequest) -> dict[str, Any]:
        evt = EventRecord(
            title=body.title,
            start_at=body.start_at,
            end_at=body.end_at,
            timezone=body.timezone,
            end_timezone=body.end_timezone,
            all_day=body.all_day,
            description=body.description,
            location=body.location,
            attendees=body.attendees,
            project_id=body.project_id,
            recurrence_rule=body.recurrence_rule,
            exceptions=body.exceptions,
        )
        return (await svc.create(evt)).to_dict()

    @router.get("/api/v1/events", response_model=list[EventReadResponse], tags=["calendar"])
    async def list_events(request: Request, include_deleted: bool = False) -> list[dict[str, Any]]:
        events = await request.app.state.container.calendar.list(include_deleted=include_deleted)
        return [e.to_dict() for e in events]

    @router.get("/api/v1/events/{event_id}", response_model=EventReadResponse, tags=["calendar"])
    async def get_event(event_id: str, request: Request, include_deleted: bool = False) -> dict[str, Any]:
        return (await request.app.state.container.calendar.get(event_id, include_deleted=include_deleted)).to_dict()

    @router.patch("/api/v1/events/{event_id}", response_model=EventReadResponse, tags=["calendar"])
    async def update_event(event_id: str, body: EventUpdateRequest, request: Request) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        evt = await request.app.state.container.calendar.update(
            event_id, changes, expected_version=body.expected_version
        )
        return evt.to_dict()

    @router.post("/api/v1/events/{event_id}/exceptions", response_model=EventReadResponse, tags=["calendar"])
    async def add_event_exception(
        event_id: str, body: EventExceptionRequest, request: Request
    ) -> dict[str, Any]:
        evt = await request.app.state.container.calendar.add_exception(
            event_id, body.exdate, expected_version=body.expected_version
        )
        return evt.to_dict()

    @router.delete("/api/v1/events/{event_id}", response_model=EventReadResponse, tags=["calendar"])
    async def delete_event(
        event_id: str,
        request: Request,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        return (await request.app.state.container.calendar.delete(event_id, expected_version=expected_version)).to_dict()

    @router.get("/api/v1/calendar/agenda", tags=["calendar"])
    async def calendar_agenda(
        request: Request,
        start: str = Query(..., description="ISO-8601 window start"),
        end: str = Query(..., description="ISO-8601 window end"),
    ) -> dict[str, Any]:
        win_start = parse_datetime(start)
        win_end = parse_datetime(end)
        occurrences, conflicts = await request.app.state.container.calendar.agenda(
            win_start, win_end
        )
        return {
            "occurrences": [
                {
                    **asdict(o),
                    "start_at": o.start_at.isoformat(),
                    "end_at": o.end_at.isoformat(),
                }
                for o in occurrences
            ],
            "conflicts": [
                {
                    **asdict(c),
                    "overlap_start": c.overlap_start.isoformat(),
                    "overlap_end": c.overlap_end.isoformat(),
                }
                for c in conflicts
            ],
        }

    # ------------------------------------------------------------------
    # Sandboxed files
    # ------------------------------------------------------------------
    @router.get("/api/v1/files", tags=["files"])
    async def list_files(
        request: Request,
        path: str = ".",
        include_hidden: bool = False,
        recursive: bool = False,
        root_index: int = 0,
    ) -> list[dict[str, Any]]:
        entries = request.app.state.container.files.list_dir(
            path,
            include_hidden=include_hidden,
            recursive=recursive,
            root_index=root_index,
        )
        return [asdict(e) for e in entries]

    @router.get("/api/v1/files/content", tags=["files"])
    async def read_file_content(
        request: Request, path: str = Query(...), root_index: int = 0
    ) -> dict[str, str]:
        content = request.app.state.container.files.read_text(path, root_index=root_index)
        return {"path": path, "content": content}

    @router.put("/api/v1/files/content", tags=["files"])
    async def write_file_content(body: FileWriteRequest, request: Request) -> dict[str, Any]:
        entry = request.app.state.container.files.write_text(
            body.path, body.content, root_index=body.root_index
        )
        return asdict(entry)

    @router.delete("/api/v1/files/content", status_code=204, response_class=Response, tags=["files"])
    async def delete_file_content(
        request: Request, path: str = Query(...), root_index: int = 0
    ) -> Response:
        request.app.state.container.files.delete_file(path, root_index=root_index)
        return Response(status_code=204)

    @router.post("/api/v1/files/move", tags=["files"])
    async def move_file(body: FileMoveRequest, request: Request) -> dict[str, Any]:
        entry = request.app.state.container.files.move(body.source, body.destination)
        return asdict(entry)

    # ------------------------------------------------------------------
    # Search (FTS5 across notes, tasks, messages)
    # ------------------------------------------------------------------
    @router.get("/api/v1/search", tags=["search"])
    async def search_all(
        request: Request,
        q: str = Query(..., min_length=1),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        hits = await request.app.state.container.store.search(q, limit=limit)
        return [asdict(h) for h in hits]

    # ------------------------------------------------------------------
    # Local event hooks & delivery log
    # ------------------------------------------------------------------
    @router.post("/api/v1/hooks", status_code=201, tags=["hooks"])
    async def register_hook(body: HookCreateRequest, request: Request) -> dict[str, Any]:
        return await request.app.state.container.hooks.register_hook(
            name=body.name,
            event_types=body.event_types,
            target_url=body.target_url,
            enabled=body.enabled,
        )

    @router.get("/api/v1/hooks", tags=["hooks"])
    async def list_hooks(request: Request) -> list[dict[str, Any]]:
        return await request.app.state.container.hooks.list_hooks()

    @router.get("/api/v1/hooks/deliveries", tags=["hooks"])
    async def list_hook_deliveries(
        request: Request,
        hook_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return await request.app.state.container.hooks.list_deliveries(hook_id=hook_id, limit=limit)

    # ------------------------------------------------------------------
    # Retention policy & soft-delete purge
    # ------------------------------------------------------------------
    @router.get("/api/v1/retention/policy", tags=["retention"])
    async def retention_policy(request: Request) -> dict[str, Any]:
        store = request.app.state.container.store
        return {
            "soft_delete_retention_days": store.retention_policy.soft_delete_retention_days,
            "explanation": store.explain_retention_policy(),
        }

    @router.get("/api/v1/retention/expiring", tags=["retention"])
    async def retention_expiring(
        request: Request,
        within_days: int = Query(default=7, ge=0, le=365),
    ) -> dict[str, Any]:
        return await request.app.state.container.store.preview_expiring(within_days=within_days)

    @router.post("/api/v1/retention/purge", tags=["retention"])
    async def retention_purge(request: Request) -> dict[str, int]:
        return await request.app.state.container.store.purge_expired()

    # ------------------------------------------------------------------
    # Observability run lookup
    # ------------------------------------------------------------------
    @router.get("/api/v1/observability/runs", tags=["observability"])
    async def list_obs_runs() -> list[dict[str, Any]]:
        return get_observer().list_runs()

    @router.get("/api/v1/observability/runs/{run_id}", tags=["observability"])
    async def get_obs_run(run_id: str) -> list[dict[str, Any]]:
        return get_observer().read_run(run_id)

    # ------------------------------------------------------------------
    # M4: Background jobs, schedules, pause/resume, missed-job reconcile
    # ------------------------------------------------------------------
    @router.post("/api/v1/jobs", status_code=201, tags=["jobs"])
    async def enqueue_job(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        job_type = str(payload.get("job_type", "")).strip()
        if not job_type:
            raise ValueError("job_type is required.")
        run_after = parse_datetime(payload["run_after"]) if payload.get("run_after") else None
        return await c.jobs.enqueue(
            job_type,
            payload.get("payload") or {},
            priority=int(payload.get("priority", 5)),
            max_attempts=int(payload.get("max_attempts", 3)),
            backoff_seconds=float(payload.get("backoff_seconds", 1.0)),
            run_after=run_after,
        )

    @router.get("/api/v1/jobs", tags=["jobs"])
    async def list_jobs(
        request: Request, status: str | None = None, job_type: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        c = request.app.state.container
        jobs = await c.jobs_repo.list_jobs(status=status, job_type=job_type, limit=limit)
        return [c.jobs.enrich_job(j) for j in jobs]

    @router.get("/api/v1/jobs/queue/state", tags=["jobs"])
    async def job_queue_state(request: Request) -> dict[str, Any]:
        return request.app.state.container.jobs.queue_state()

    @router.post("/api/v1/jobs/queue/pause", tags=["jobs"])
    async def pause_job_queue(request: Request, job_type: str | None = None) -> dict[str, Any]:
        c = request.app.state.container
        c.jobs.pause_queue(job_type)
        return c.jobs.queue_state()

    @router.post("/api/v1/jobs/queue/resume", tags=["jobs"])
    async def resume_job_queue(request: Request, job_type: str | None = None) -> dict[str, Any]:
        c = request.app.state.container
        c.jobs.resume_queue(job_type)
        return c.jobs.queue_state()

    @router.post("/api/v1/jobs/run-due", tags=["jobs"])
    async def run_due_jobs(request: Request, limit: int = 10) -> list[dict[str, Any]]:
        return await request.app.state.container.jobs.run_due_once(limit=limit)

    @router.post("/api/v1/jobs/reconcile-missed", tags=["jobs"])
    async def reconcile_missed_jobs(request: Request) -> dict[str, Any]:
        return await request.app.state.container.jobs.reconcile_schedules()

    @router.get("/api/v1/jobs/{job_id}", tags=["jobs"])
    async def get_job(job_id: str, request: Request) -> dict[str, Any]:
        c = request.app.state.container
        job = await c.jobs_repo.get_job(job_id)
        if job is None:
            raise FileNotFoundError(f"Job '{job_id}' not found.")
        return c.jobs.enrich_job(job)

    @router.post("/api/v1/jobs/{job_id}/cancel", tags=["jobs"])
    async def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
        updated = await request.app.state.container.jobs.cancel(job_id)
        if updated is None:
            raise FileNotFoundError(f"Job '{job_id}' not found.")
        return updated

    @router.post("/api/v1/jobs/{job_id}/retry", tags=["jobs"])
    async def retry_job(job_id: str, request: Request) -> dict[str, Any]:
        updated = await request.app.state.container.jobs.retry_dead_letter(job_id)
        if updated is None:
            raise FileNotFoundError(f"Job '{job_id}' not found.")
        return updated

    @router.post("/api/v1/schedules", status_code=201, tags=["jobs"])
    async def create_schedule(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        tz_name = str(payload.get("timezone", "Asia/Kolkata"))
        return await c.jobs_repo.create_schedule(
            name=str(payload["name"]),
            job_type=str(payload["job_type"]),
            next_run_at=parse_datetime(payload["next_run_at"], default_tz=tz_name),
            timezone=tz_name,
            recurrence_rule=payload.get("recurrence_rule"),
            missed_policy=str(payload.get("missed_policy", "run_late")),
            priority=int(payload.get("priority", 5)),
            payload=payload.get("payload") or {},
        )

    @router.get("/api/v1/schedules", tags=["jobs"])
    async def list_schedules(request: Request, enabled_only: bool = False) -> list[dict[str, Any]]:
        return await request.app.state.container.jobs_repo.list_schedules(enabled_only=enabled_only)

    @router.delete("/api/v1/schedules/{schedule_id}", status_code=204, response_class=Response, tags=["jobs"])
    async def delete_schedule(schedule_id: str, request: Request) -> Response:
        deleted = await request.app.state.container.jobs_repo.delete_schedule(schedule_id)
        if not deleted:
            raise FileNotFoundError(f"Schedule '{schedule_id}' not found.")
        return Response(status_code=204)

    # ------------------------------------------------------------------
    # M4: Resumable uploads with safety inspection
    # ------------------------------------------------------------------
    @router.post("/api/v1/uploads", status_code=201, tags=["uploads"])
    async def start_upload(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.uploads.start(
            filename=str(payload["filename"]),
            expected_size=int(payload["expected_size"]),
            expected_sha256=payload.get("expected_sha256"),
        )

    @router.get("/api/v1/uploads/{upload_id}", tags=["uploads"])
    async def get_upload(upload_id: str, request: Request) -> dict[str, Any]:
        session = await request.app.state.container.uploads.get(upload_id)
        if session is None:
            raise FileNotFoundError(f"Upload session '{upload_id}' not found.")
        return session

    @router.put("/api/v1/uploads/{upload_id}/chunk", tags=["uploads"])
    async def upload_chunk(
        upload_id: str,
        request: Request,
        offset: int = Query(..., ge=0),
        data: bytes = Body(..., media_type="application/octet-stream"),
    ) -> dict[str, Any]:
        return await request.app.state.container.uploads.upload_chunk(
            upload_id, offset=offset, data=data
        )

    @router.post("/api/v1/uploads/{upload_id}/complete", tags=["uploads"])
    async def complete_upload(upload_id: str, request: Request) -> dict[str, Any]:
        return await request.app.state.container.uploads.complete(upload_id)

    @router.post("/api/v1/uploads/{upload_id}/cancel", tags=["uploads"])
    async def cancel_upload(upload_id: str, request: Request) -> dict[str, Any]:
        return await request.app.state.container.uploads.cancel(upload_id)

    # ------------------------------------------------------------------
    # M4: Bit-by-bit cancellable SSE streaming + live WebSocket feed
    # ------------------------------------------------------------------
    @router.get("/api/v1/stream/text", tags=["streaming"])
    async def stream_text(
        request: Request,
        text: str = Query(default="Local desktop assistant streaming test."),
        delay_ms: int = Query(default=10, ge=0, le=500),
    ) -> StreamingResponse:
        tokens = text.split(" ")

        async def _generator():
            for idx, word in enumerate(tokens):
                if await request.is_disconnected():
                    break
                chunk = word if idx == 0 else f" {word}"
                yield f"data: {json.dumps({'token': chunk, 'index': idx})}\n\n"
                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000.0)
            else:
                yield "data: [DONE]\n\n"

        return StreamingResponse(_generator(), media_type="text/event-stream")

    @router.get("/api/v1/progress/recent", tags=["streaming"])
    async def recent_progress(
        request: Request, channel: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        return request.app.state.container.progress.recent(channel=channel, limit=limit)

    @router.websocket("/api/v1/ws/progress")
    async def ws_progress(websocket: WebSocket) -> None:
        container = websocket.app.state.container
        expected = container.settings_manager.get().api_token
        provided = websocket.query_params.get("token") or websocket.headers.get("x-api-token") or ""
        if not expected or not hmac.compare_digest(provided, expected):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue = container.progress.subscribe()
        try:
            while True:
                event = await queue.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            container.progress.unsubscribe(queue)

    # ------------------------------------------------------------------
    # M5: LLM Gateway, model catalog, usage/costs, and first assistants
    # ------------------------------------------------------------------
    @router.get("/api/v1/llm/status", tags=["llm"])
    async def llm_provider_status(request: Request) -> dict[str, Any]:
        from ..llm.providers import safe_provider_status

        return safe_provider_status(request.app.state.container.settings_manager.get())

    @router.get("/api/v1/llm/models", tags=["llm"])
    async def list_llm_models(request: Request, enabled_only: bool = False) -> list[dict[str, Any]]:
        return await request.app.state.container.llm_repo.list_models(enabled_only=enabled_only)

    @router.post("/api/v1/llm/models", status_code=201, tags=["llm"])
    async def upsert_llm_model(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.llm_repo.upsert_model(
            model_id=str(payload["id"]),
            provider=str(payload.get("provider", "anthropic")),
            display_name=str(payload.get("display_name", payload["id"])),
            input_price_per_1m=float(payload.get("input_price_per_1m", 0.0)),
            output_price_per_1m=float(payload.get("output_price_per_1m", 0.0)),
            capability_tier=int(payload.get("capability_tier", 2)),
            enabled=bool(payload.get("enabled", True)),
        )

    @router.post("/api/v1/llm/default-model", tags=["llm"])
    async def set_default_llm_model(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        model_id = str(payload.get("model_id", "")).strip()
        return await request.app.state.container.gateway.set_default_model(model_id)

    @router.get("/api/v1/llm/usage", tags=["llm"])
    async def list_llm_usage(request: Request, limit: int = 100) -> list[dict[str, Any]]:
        return await request.app.state.container.llm_repo.list_usage(limit=limit)

    @router.get("/api/v1/llm/usage/summary", tags=["llm"])
    async def llm_usage_summary(request: Request) -> dict[str, Any]:
        return await request.app.state.container.gateway.total_cost_summary()

    @router.get("/api/v1/assistants", tags=["assistants"])
    async def list_assistants(request: Request) -> dict[str, list[str]]:
        return {"assistants": request.app.state.container.assistants.list_names()}

    @router.post("/api/v1/assistants/{assistant_name}/chat", tags=["assistants"])
    async def chat_with_assistant(
        assistant_name: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        try:
            asst = request.app.state.container.assistants.get(assistant_name)
        except KeyError as exc:
            raise FileNotFoundError(str(exc)) from exc
        reply = await asst.chat(
            str(payload.get("message", "")),
            conversation_id=payload.get("conversation_id"),
            model_id=payload.get("model_id"),
        )
        return asdict(reply)

    # ------------------------------------------------------------------
    # M6: Knowledge base, hybrid RAG, recovery, evals, doc/tabular agents
    # ------------------------------------------------------------------
    @router.post("/api/v1/knowledge/index", tags=["knowledge"])
    async def index_knowledge_folder(
        payload: dict[str, Any],
        request: Request,
        response: Response,
        background: bool = False,
    ) -> dict[str, Any]:
        c = request.app.state.container
        folder_path = str(payload.get("folder_path", "."))
        group_name = str(payload.get("group_name", "Work"))
        project_name = payload.get("project_name")
        sensitivity = str(payload.get("sensitivity", "internal"))

        # Validate sandbox, existence, and directory status upfront before queuing a worker job
        c.knowledge.validate_folder(folder_path)

        if background:
            job = await c.jobs.enqueue(
                "knowledge_index",
                {
                    "folder_path": folder_path,
                    "group_name": group_name,
                    "project_name": project_name,
                    "sensitivity": sensitivity,
                },
                max_attempts=1,
                status_reason=f"Queued indexing for {folder_path}",
            )
            c.jobs.start_background(job)
            response.status_code = 202
            return c.jobs.enrich_job(job)

        return await c.knowledge.index_folder(
            folder_path,
            group_name=group_name,
            project_name=project_name,
            sensitivity=sensitivity,
        )

    @router.get("/api/v1/knowledge/status", tags=["knowledge"])
    async def knowledge_status(request: Request) -> dict[str, Any]:
        return await request.app.state.container.knowledge.index_status()

    @router.post("/api/v1/knowledge/recover", tags=["knowledge"])
    async def recover_knowledge_index(
        request: Request,
        response: Response,
        background: bool = False,
    ) -> dict[str, Any]:
        c = request.app.state.container
        if background:
            job = await c.jobs.enqueue(
                "knowledge_recover",
                {},
                max_attempts=1,
                status_reason="Queued index repair",
            )
            c.jobs.start_background(job)
            response.status_code = 202
            return c.jobs.enrich_job(job)
        return await c.knowledge.recover_index()

    @router.post("/api/v1/knowledge/retrieve", tags=["knowledge"])
    async def retrieve_knowledge(payload: dict[str, Any], request: Request) -> list[dict[str, Any]]:
        hits = await request.app.state.container.knowledge.hybrid_retrieve(
            str(payload.get("query", "")),
            top_k=int(payload.get("top_k", 5)),
            allowed_groups=payload.get("allowed_groups"),
            max_sensitivity=payload.get("max_sensitivity"),
        )
        return [asdict(h) for h in hits]

    @router.post("/api/v1/knowledge/ask", tags=["knowledge"])
    async def ask_documents(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.doc_qa.answer(
            str(payload.get("question", "")),
            top_k=int(payload.get("top_k", 5)),
            allowed_groups=payload.get("allowed_groups"),
            max_sensitivity=payload.get("max_sensitivity"),
        )

    @router.post("/api/v1/knowledge/research", tags=["knowledge"])
    async def research_documents(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.research.synthesize(
            str(payload.get("topic", "")),
            top_k=int(payload.get("top_k", 8)),
            allowed_groups=payload.get("allowed_groups"),
            max_sensitivity=payload.get("max_sensitivity"),
        )

    @router.post("/api/v1/knowledge/tabular", tags=["knowledge"])
    async def summarize_tabular(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return request.app.state.container.tabular.summarize(
            str(payload["path"]),
            value_column=str(payload["value_column"]),
            group_by=payload.get("group_by"),
        )

    @router.post("/api/v1/knowledge/eval", tags=["knowledge"])
    async def run_rag_eval(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.knowledge.evaluate_retrieval(
            payload.get("questions") or [],
            label=str(payload.get("label", "eval")),
            top_k=int(payload.get("top_k", 5)),
        )

    @router.get("/api/v1/knowledge/evals", tags=["knowledge"])
    async def list_rag_evals(request: Request, limit: int = 50) -> list[dict[str, Any]]:
        return await request.app.state.container.knowledge_repo.list_eval_runs(limit=limit)

    # ------------------------------------------------------------------
    # M7: LangGraph workflows (meeting, presentation, email) & memory
    # ------------------------------------------------------------------
    @router.post("/api/v1/workflows/meeting/analyze", tags=["workflows"])
    async def analyze_meeting(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        return await c.runner.execute(
            workflow_name="meeting_analyzer",
            input_data=payload,
            coro_fn=lambda data: c.meeting_analyzer.analyze(
                str(data.get("transcript", "")),
                meeting_title=data.get("meeting_title"),
                meeting_date=data.get("meeting_date"),
                simulate_trend_failure=bool(data.get("simulate_trend_failure", False)),
            ),
        )

    @router.get("/api/v1/workflows/commitments", tags=["workflows"])
    async def list_commitments(request: Request, status: str | None = None) -> list[dict[str, Any]]:
        return await request.app.state.container.wf_repo.list_commitments(status=status)

    @router.post("/api/v1/workflows/commitments/{commitment_id}/close", tags=["workflows"])
    async def close_commitment(commitment_id: str, request: Request) -> dict[str, Any]:
        updated = await request.app.state.container.wf_repo.close_commitment(commitment_id)
        if updated is None:
            raise FileNotFoundError(f"Commitment '{commitment_id}' not found.")
        return updated

    @router.post("/api/v1/workflows/presentation/create", tags=["workflows"])
    async def create_presentation(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        return await c.runner.execute(
            workflow_name="presentation_creator",
            input_data=payload,
            coro_fn=lambda data: c.presentation_creator.create(
                topic=str(data.get("topic", "Presentation")),
                bullet_points=list(data.get("bullet_points") or []),
                chart_data=data.get("chart_data"),
                template=str(data.get("template", "lumora-corporate")),
                max_revisions=int(data.get("max_revisions", 2)),
            ),
        )

    @router.post("/api/v1/workflows/email/draft", tags=["workflows"])
    async def draft_email_reply(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        return await c.runner.execute(
            workflow_name="email_assistant",
            input_data=payload,
            coro_fn=lambda data: c.email_assistant.prepare_reply(str(data.get("raw_email", ""))),
        )

    @router.get("/api/v1/workflows/runs", tags=["workflows"])
    async def list_workflow_runs(
        request: Request, workflow_name: str | None = None
    ) -> list[dict[str, Any]]:
        return await request.app.state.container.wf_repo.list_runs(workflow_name=workflow_name)

    @router.post("/api/v1/workflows/runs/compare", tags=["workflows"])
    async def compare_workflow_runs(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.runner.compare_runs(
            str(payload["run_a_id"]), str(payload["run_b_id"])
        )

    @router.post("/api/v1/memory", status_code=201, tags=["memory"])
    async def remember_fact(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.memory.remember(
            fact_key=str(payload["fact_key"]),
            value=str(payload["value"]),
            source_type=str(payload.get("source_type", "manual")),
            source_id=str(payload.get("source_id", "")),
            source_excerpt=str(payload.get("source_excerpt", "")),
            category=str(payload.get("category", "preference")),
            confidence=float(payload.get("confidence", 0.8)),
        )

    @router.get("/api/v1/memory", tags=["memory"])
    async def list_memories(request: Request, fact_key: str | None = None) -> list[dict[str, Any]]:
        return await request.app.state.container.memory.list_active(fact_key=fact_key)

    @router.get("/api/v1/memory/conflicts", tags=["memory"])
    async def list_memory_conflicts(request: Request) -> list[dict[str, Any]]:
        return await request.app.state.container.memory.list_conflicts()

    @router.get("/api/v1/memory/{fact_id}/why", tags=["memory"])
    async def why_memory_fact(fact_id: str, request: Request) -> dict[str, Any]:
        return await request.app.state.container.memory.why_do_you_believe(fact_id)

    @router.delete("/api/v1/memory/{fact_id}", tags=["memory"])
    async def forget_memory_fact(fact_id: str, request: Request) -> dict[str, Any]:
        updated = await request.app.state.container.memory.forget(fact_id)
        if updated is None:
            raise FileNotFoundError(f"Memory fact '{fact_id}' not found.")
        return updated

    # ------------------------------------------------------------------
    # M8: Safety, injection guard, policy/approvals, PII vault, audit, export/erase
    # ------------------------------------------------------------------
    @router.post("/api/v1/safety/scan", tags=["safety"])
    async def scan_content(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        from ..safety import scan_untrusted_content

        res = scan_untrusted_content(
            str(payload.get("content", "")),
            source=str(payload.get("source", "untrusted")),
        )
        if res.suspicious:
            c = request.app.state.container
            await c.anomaly.raise_alert(
                alert_type="prompt_injection",
                severity="warning",
                actor=str(payload.get("actor", "scanner")),
                message=f"Prompt-injection text detected in '{payload.get('source', 'untrusted')}'.",
                details={"finding_count": len(res.findings)},
            )
            await c.audit_log.record(
                actor=str(payload.get("actor", "scanner")),
                action="scan_untrusted_content",
                resource=str(payload.get("source", "untrusted")),
                decision="flagged",
                reason="Suspicious instruction-like payload isolated.",
                details={"finding_count": len(res.findings)},
            )
        return res.as_dict()

    @router.get("/api/v1/safety/rules", tags=["safety"])
    async def list_safety_rules(request: Request) -> dict[str, Any]:
        c = request.app.state.container
        return {
            "rules": c.policy.list_rules(),
            "spend_limits": dict(c.policy.per_assistant_spend_limits),
        }

    @router.post("/api/v1/safety/check-action", tags=["safety"])
    async def check_policy_action(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        decision = c.policy.evaluate(
            assistant_name=str(payload.get("assistant_name", "general")),
            action=str(payload.get("action", "")),
            resource=str(payload.get("resource", "")),
            sensitivity=str(payload.get("sensitivity", "internal")),
            estimated_cost_usd=float(payload.get("estimated_cost_usd", 0.0)),
            current_spend_usd=float(payload.get("current_spend_usd", 0.0)),
            payload=payload.get("payload") or {},
        )
        dry_run = bool(payload.get("dry_run", False))
        approval = None
        if decision.decision == "ask" and not dry_run:
            approval = await c.policy.queue_approval(
                assistant_name=str(payload.get("assistant_name", "general")),
                action=str(payload.get("action", "")),
                resource=str(payload.get("resource", "")),
                payload=payload.get("payload") or {},
                preview=decision.dry_run_preview,
                reason=decision.reason,
            )
        await c.audit_log.record(
            actor=str(payload.get("assistant_name", "general")),
            action=str(payload.get("action", "")),
            resource=str(payload.get("resource", "")),
            decision=decision.decision,
            reason=decision.reason,
            details={"rule_id": decision.rule_id, "dry_run": dry_run},
        )
        return {
            "decision": decision.decision,
            "rule_id": decision.rule_id,
            "reason": decision.reason,
            "dry_run_preview": decision.dry_run_preview,
            "approval_request": approval,
        }

    @router.get("/api/v1/approvals", tags=["safety"])
    async def list_approvals(request: Request, status: str | None = "pending") -> list[dict[str, Any]]:
        return await request.app.state.container.policy.list_approvals(status=status)

    @router.post("/api/v1/approvals/{approval_id}/resolve", tags=["safety"])
    async def resolve_approval(approval_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        c = request.app.state.container
        approved = bool(payload.get("approved", False))
        resolved = await c.policy.resolve_approval(
            approval_id, approved=approved, resolved_by=str(payload.get("resolved_by", "user"))
        )
        if resolved is None:
            raise FileNotFoundError(f"Approval request '{approval_id}' not found.")
        await c.audit_log.record(
            actor=str(payload.get("resolved_by", "user")),
            action="resolve_approval",
            resource=approval_id,
            decision="approved" if approved else "rejected",
            reason=resolved["reason"],
        )
        return resolved

    @router.post("/api/v1/safety/pii/mask", tags=["safety"])
    async def mask_pii(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        masked, mapping = request.app.state.container.pii_vault.mask(
            str(payload.get("text", "")),
            conversation_id=str(payload.get("conversation_id", "default")),
        )
        return {"masked_text": masked, "placeholder_count": len(mapping)}

    @router.post("/api/v1/safety/pii/unmask", tags=["safety"])
    async def unmask_pii(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        restored = request.app.state.container.pii_vault.unmask(
            str(payload.get("text", "")),
            conversation_id=str(payload.get("conversation_id", "default")),
        )
        return {"restored_text": restored}

    @router.get("/api/v1/audit", tags=["safety"])
    async def list_audit_entries(
        request: Request,
        actor: str | None = None,
        action: str | None = None,
        decision: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return await request.app.state.container.audit_log.list_entries(
            actor=actor, action=action, decision=decision, limit=limit
        )

    @router.get("/api/v1/audit/verify", tags=["safety"])
    async def verify_audit_chain(request: Request) -> dict[str, Any]:
        return await request.app.state.container.audit_log.verify_integrity()

    @router.get("/api/v1/safety/alerts", tags=["safety"])
    async def list_safety_alerts(request: Request, unacknowledged_only: bool = False) -> list[dict[str, Any]]:
        return await request.app.state.container.anomaly.list_alerts(
            unacknowledged_only=unacknowledged_only
        )

    @router.get("/api/v1/privacy/export", tags=["privacy"])
    async def export_all_user_data(request: Request) -> dict[str, Any]:
        return await request.app.state.container.privacy.export_all()

    @router.post("/api/v1/privacy/erase", tags=["privacy"])
    async def erase_all_user_data(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        if payload.get("confirm") != "ERASE_ALL_LOCAL_DATA":
            raise ValueError("Pass {'confirm': 'ERASE_ALL_LOCAL_DATA'} to execute permanent erasure.")
        return await request.app.state.container.privacy.erase_all_verified()

    # ------------------------------------------------------------------
    # M9: Multi-agent router, custom assistants, MCP bridge, DSL workflows
    # ------------------------------------------------------------------
    @router.post("/api/v1/orchestrate/route", tags=["orchestration"])
    async def route_message(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.router.route(str(payload.get("message", "")))

    @router.post("/api/v1/orchestrate/correction", tags=["orchestration"])
    async def record_routing_correction(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.router.record_correction(
            utterance=str(payload["utterance"]),
            corrected_assistants=list(payload.get("corrected_assistants") or []),
            original_assistants=payload.get("original_assistants"),
        )

    @router.post("/api/v1/orchestrate/custom-assistants", status_code=201, tags=["orchestration"])
    async def create_custom_assistant(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.router.register_custom_assistant(
            name=str(payload["name"]),
            description=str(payload.get("description", "")),
            system_prompt=str(payload["system_prompt"]),
            keywords=payload.get("keywords"),
            allowed_groups=payload.get("allowed_groups"),
        )

    @router.get("/api/v1/orchestrate/custom-assistants", tags=["orchestration"])
    async def list_custom_assistants(
        request: Request, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        return await request.app.state.container.router.list_custom_assistants(
            include_disabled=include_disabled
        )

    @router.patch("/api/v1/orchestrate/custom-assistants/{assistant_id}", tags=["orchestration"])
    async def toggle_custom_assistant(
        assistant_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        updated = await request.app.state.container.router.set_custom_assistant_enabled(
            assistant_id, bool(payload.get("enabled", True))
        )
        if updated is None:
            raise FileNotFoundError(f"Custom assistant '{assistant_id}' not found.")
        return updated

    @router.delete(
        "/api/v1/orchestrate/custom-assistants/{assistant_id}",
        status_code=204,
        response_class=Response,
        tags=["orchestration"],
    )
    async def delete_custom_assistant(assistant_id: str, request: Request) -> Response:
        deleted = await request.app.state.container.router.delete_custom_assistant(assistant_id)
        if not deleted:
            raise FileNotFoundError(f"Custom assistant '{assistant_id}' not found.")
        return Response(status_code=204)

    @router.get("/api/v1/mcp/tools", tags=["mcp"])
    async def list_mcp_tools(request: Request) -> list[dict[str, Any]]:
        return request.app.state.container.mcp.list_tools()

    @router.post("/api/v1/mcp/tools", status_code=201, tags=["mcp"])
    async def register_mcp_tool(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return request.app.state.container.mcp.register_tool(
            name=str(payload["name"]),
            description=str(payload.get("description", "")),
            input_schema=payload.get("input_schema"),
            server=str(payload.get("server", "external-mcp")),
            permission=str(payload.get("permission", "read_only")),
            is_plugin=False,
            no_network=bool(payload.get("no_network", False)),
            enabled=bool(payload.get("enabled", True)),
        )

    @router.patch("/api/v1/mcp/tools/{tool_name}", tags=["mcp"])
    async def toggle_mcp_tool(
        tool_name: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        return request.app.state.container.mcp.set_tool_enabled(
            tool_name, bool(payload.get("enabled", True))
        )

    @router.get("/api/v1/mcp/plugins", tags=["mcp"])
    async def list_mcp_plugins(request: Request) -> dict[str, Any]:
        mcp = request.app.state.container.mcp
        return {
            "sandbox_dir": mcp.sandbox_root_display(),
            "manifests": mcp.list_plugin_files(),
            "plugins": [t for t in mcp.list_tools() if t.get("is_plugin")],
        }

    @router.post("/api/v1/mcp/plugins", status_code=201, tags=["mcp"])
    async def create_mcp_plugin(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return request.app.state.container.mcp.create_plugin_manifest(
            name=str(payload["name"]),
            description=str(payload.get("description", "User plug-in tool")),
            rel_path=payload.get("rel_path"),
            permission=str(payload.get("permission", "read_only")),
            input_schema=payload.get("input_schema"),
        )

    @router.post("/api/v1/mcp/invoke", tags=["mcp"])
    async def invoke_mcp_tool(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.mcp.invoke_tool(
            name=str(payload["name"]),
            arguments=payload.get("arguments") or {},
            caller=str(payload.get("caller", "orchestrator")),
            dry_run=bool(payload.get("dry_run", False)),
        )

    @router.post("/api/v1/workflow-defs", status_code=201, tags=["workflows"])
    async def create_workflow_def(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        from ..domain import WorkflowRecord

        wf = await request.app.state.container.store.create_workflow(
            WorkflowRecord(
                name=str(payload["name"]),
                description=str(payload.get("description", "")),
                definition=dict(payload.get("definition") or {}),
            )
        )
        return wf.to_dict()

    @router.get("/api/v1/workflow-defs", tags=["workflows"])
    async def list_workflow_defs(request: Request) -> list[dict[str, Any]]:
        wfs = await request.app.state.container.store.list_workflows()
        return [wf.to_dict() for wf in wfs]

    @router.get("/api/v1/workflow-defs/{workflow_id}", tags=["workflows"])
    async def get_workflow_def(workflow_id: str, request: Request) -> dict[str, Any]:
        wf = await request.app.state.container.store.get_workflow(workflow_id)
        if wf is None:
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
        return wf.to_dict()

    @router.patch("/api/v1/workflow-defs/{workflow_id}", tags=["workflows"])
    async def update_workflow_def(
        workflow_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for field in ("name", "description", "definition", "enabled", "project_id"):
            if field in payload:
                changes[field] = payload[field]
        expected_version = payload.get("expected_version")
        if expected_version is None:
            current = await request.app.state.container.store.get_workflow(workflow_id)
            if current is None:
                raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
            expected_version = current.version
        wf = await request.app.state.container.store.update_workflow(
            workflow_id, changes, expected_version=int(expected_version)
        )
        return wf.to_dict()

    @router.get("/api/v1/workflow-defs/{workflow_id}/history", tags=["workflows"])
    async def workflow_history(workflow_id: str, request: Request) -> list[dict[str, Any]]:
        revs = await request.app.state.container.store.list_revisions("workflow", workflow_id)
        return [
            {
                "id": r.id,
                "version": r.version,
                "operation": r.operation,
                "actor": r.actor,
                "changed_fields": r.changed_fields,
                "snapshot": r.snapshot,
                "created_at": r.created_at.isoformat(),
            }
            for r in revs
        ]

    @router.post("/api/v1/workflow-defs/{workflow_id}/restore-version", tags=["workflows"])
    async def restore_workflow_version(
        workflow_id: str, body: RestoreVersionRequest, request: Request
    ) -> dict[str, Any]:
        wf = await request.app.state.container.store.restore_revision(
            "workflow",
            workflow_id,
            body.target_version,
            expected_version=body.expected_version,
        )
        return wf.to_dict()

    @router.get("/api/v1/workflow-defs/{workflow_id}/triggers", tags=["workflows"])
    async def list_workflow_triggers(workflow_id: str, request: Request) -> list[dict[str, str]]:
        return request.app.state.container.workflow_engine.list_triggers(workflow_id=workflow_id)

    @router.post("/api/v1/workflow-defs/{workflow_id}/triggers", status_code=201, tags=["workflows"])
    async def register_workflow_trigger(
        workflow_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        c = request.app.state.container
        wf = await c.store.get_workflow(workflow_id)
        if wf is None:
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
        trigger_type = str(payload.get("trigger_type", "")).strip()
        c.workflow_engine.register_trigger(trigger_type, workflow_id)
        return {"workflow_id": workflow_id, "trigger_type": trigger_type}

    @router.post("/api/v1/workflow-defs/triggers/{trigger_type}/fire", tags=["workflows"])
    async def fire_workflow_trigger(
        trigger_type: str, request: Request, payload: dict[str, Any] = Body(default_factory=dict)
    ) -> list[dict[str, Any]]:
        return await request.app.state.container.workflow_engine.fire_trigger(
            trigger_type, payload.get("context") or {}
        )

    @router.post("/api/v1/workflow-defs/{workflow_id}/explain", tags=["workflows"])
    async def explain_workflow_plan(workflow_id: str, request: Request) -> dict[str, Any]:
        c = request.app.state.container
        wf = await c.store.get_workflow(workflow_id)
        if wf is None:
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
        return {"workflow_id": workflow_id, "plan": c.workflow_engine.explain_plan(wf.definition)}

    @router.post("/api/v1/workflow-defs/{workflow_id}/run", tags=["workflows"])
    async def run_workflow_def(workflow_id: str, payload: dict[str, Any], request: Request) -> dict[str, Any]:
        return await request.app.state.container.workflow_engine.run(
            workflow_id,
            initial_vars=payload.get("variables") or {},
            trigger_type=str(payload.get("trigger_type", "manual")),
            dry_run=bool(payload.get("dry_run", False)),
            approval_granted=bool(payload.get("approval_granted", False)),
            approval_timed_out=bool(payload.get("approval_timed_out", False)),
        )

    @router.get("/api/v1/workflow-defs/{workflow_id}/executions", tags=["workflows"])
    async def list_workflow_executions(workflow_id: str, request: Request) -> list[dict[str, Any]]:
        return await request.app.state.container.workflow_engine.list_executions(workflow_id=workflow_id)

    @router.get("/api/v1/workflow-defs/{workflow_id}/export", tags=["workflows"])
    async def export_workflow_def(workflow_id: str, request: Request) -> dict[str, Any]:
        c = request.app.state.container
        wf = await c.store.get_workflow(workflow_id)
        if wf is None:
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
        return c.workflow_engine.export_portable(wf)

    @router.post("/api/v1/workflow-defs/import", status_code=201, tags=["workflows"])
    async def import_workflow_def(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        wf = await request.app.state.container.workflow_engine.import_portable(payload)
        return wf.to_dict()

    # ------------------------------------------------------------------
    # M10: Monitoring, forecasting, statistical eval compare, crash reports
    # ------------------------------------------------------------------
    @router.get("/api/v1/monitoring/health", tags=["monitoring"])
    async def monitoring_health(request: Request) -> dict[str, Any]:
        from ..monitoring import plain_english_health

        c = request.app.state.container
        pending = len(await c.policy.list_approvals(status="pending"))
        return await plain_english_health(
            c.db,
            c.audit_log,
            llm_key_configured=c.settings_manager.get().has_llm_key(),
            pending_approvals=pending,
        )

    @router.get("/api/v1/monitoring/forecast", tags=["monitoring"])
    async def monitoring_forecast(
        request: Request,
        observed_days: int = Query(30, ge=1, le=365),
        horizon_days: int = Query(30, ge=1, le=365),
        what_if_multiplier: float = Query(1.0, ge=0.1, le=10.0),
    ) -> dict[str, Any]:
        from ..monitoring import forecast_usage_cost

        return await forecast_usage_cost(
            request.app.state.container.llm_repo,
            observed_days=observed_days,
            horizon_days=horizon_days,
            what_if_multiplier=what_if_multiplier,
        )

    @router.post("/api/v1/monitoring/evals/synthetic", tags=["monitoring"])
    async def monitoring_synthetic_evals(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        from ..monitoring import DEFAULT_EVAL_CATEGORIES, generate_synthetic_cases

        cats = payload.get("categories") or list(DEFAULT_EVAL_CATEGORIES)
        count = int(payload.get("count_per_category", 2))
        cases: list[dict[str, Any]] = []
        for cat in cats:
            cases.extend(generate_synthetic_cases(str(cat), count=count))
        return {"categories": [str(c) for c in cats], "cases": cases}

    @router.post("/api/v1/monitoring/evals/compare", tags=["monitoring"])
    async def monitoring_eval_compare(payload: dict[str, Any]) -> dict[str, Any]:
        from ..monitoring import check_regression_gate

        baseline = [float(x) for x in (payload.get("baseline_scores") or [])]
        candidate = [float(x) for x in (payload.get("candidate_scores") or [])]
        max_drop = float(payload.get("max_drop", 0.05))
        z_threshold = float(payload.get("z_threshold", 1.96))
        return check_regression_gate(
            baseline, candidate, max_drop=max_drop, z_threshold=z_threshold
        )

    @router.get("/api/v1/monitoring/crash-reports", tags=["monitoring"])
    async def list_crash_reports(request: Request, limit: int = Query(20, ge=1, le=200)) -> list[dict[str, Any]]:
        path = request.app.state.container.settings_manager.get().paths.logs_dir / "crashes.jsonl"
        if not path.is_file():
            return []
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        items = [json.loads(ln) for ln in lines[-limit:]]
        items.reverse()
        return items

    @router.post("/api/v1/monitoring/crash-reports", status_code=201, tags=["monitoring"])
    async def create_crash_report(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        from ..monitoring import record_local_crash

        logs_dir = request.app.state.container.settings_manager.get().paths.logs_dir
        msg = str(payload.get("error_message", "Client crash report"))
        exc_type = str(payload.get("error_type", "ClientError"))
        exc = type(exc_type, (RuntimeError,), {})(msg)
        return record_local_crash(
            logs_dir,
            exc,
            context=dict(payload.get("context") or {}),
            opt_in_upload=bool(payload.get("opt_in_upload", False)),
        )

    return router
