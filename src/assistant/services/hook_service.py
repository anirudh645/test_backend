"""Local-only event hook registry and delivery logger for task/event changes."""

from __future__ import annotations

import ipaddress
import json
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import EventHookModel, HookDeliveryModel
from ..domain import new_id, utc_now
from ..observability import get_observer

HookCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]


class HookValidationError(ValueError):
    """Raised when a hook tries to register a non-local target URL."""


def validate_local_hook_url(url: str) -> str:
    """Enforce the ground rule: only LLM calls leave the machine. Hooks must target localhost."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise HookValidationError(f"Hook URL must use http or https scheme, got '{parsed.scheme}'.")
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        return url.strip()
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback:
            return url.strip()
    except ValueError:
        pass
    raise HookValidationError(
        f"Hook target '{host}' is not local. Only localhost/127.0.0.1/::1 hooks are permitted."
    )


class HookService:
    """Manages local script hooks, in-process listeners, and persistent delivery logs."""

    def __init__(
        self,
        db: Database | async_sessionmaker[AsyncSession],
        *,
        http_timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db
        self._http_timeout = http_timeout
        self._transport = transport
        self._in_process: list[tuple[set[str], HookCallback]] = []

    def subscribe(self, event_types: list[str], callback: HookCallback) -> None:
        """Register an in-process listener (used by tests and internal M4/M9 triggers)."""
        self._in_process.append((set(event_types), callback))

    async def register_hook(
        self, *, name: str, event_types: list[str], target_url: str, enabled: bool = True
    ) -> dict[str, Any]:
        clean_url = validate_local_hook_url(target_url)
        hook_id = new_id("hook")
        async with self._session_factory() as session:
            async with session.begin():
                row = EventHookModel(
                    id=hook_id,
                    name=name.strip(),
                    event_types_json=json.dumps(sorted(set(event_types))),
                    target_url=clean_url,
                    enabled=enabled,
                    created_at=utc_now(),
                )
                session.add(row)
        return {
            "id": hook_id,
            "name": name.strip(),
            "event_types": sorted(set(event_types)),
            "target_url": clean_url,
            "enabled": enabled,
        }

    async def list_hooks(self) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (await session.execute(select(EventHookModel))).scalars().all()
            return [
                {
                    "id": r.id,
                    "name": r.name,
                    "event_types": json.loads(r.event_types_json or "[]"),
                    "target_url": r.target_url,
                    "enabled": r.enabled,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]

    async def list_deliveries(
        self, *, hook_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(HookDeliveryModel)
            if hook_id:
                stmt = stmt.where(HookDeliveryModel.hook_id == hook_id)
            stmt = stmt.order_by(HookDeliveryModel.created_at.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "hook_id": r.hook_id,
                    "event_type": r.event_type,
                    "payload": json.loads(r.payload_json or "{}"),
                    "status": r.status,
                    "status_code": r.status_code,
                    "error_message": r.error_message,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]

    async def emit(self, event_type: str, payload: dict[str, Any]) -> int:
        """Notify all matching in-process listeners and registered localhost webhooks."""
        dispatched = 0
        for types, callback in list(self._in_process):
            if "*" in types or event_type in types:
                result = callback(event_type, payload)
                if hasattr(result, "__await__"):
                    await result
                dispatched += 1

        async with self._session_factory() as session:
            hooks = (
                await session.execute(
                    select(EventHookModel).where(EventHookModel.enabled.is_(True))
                )
            ).scalars().all()

        matching = [
            h
            for h in hooks
            if (lambda ts: "*" in ts or event_type in ts)(
                set(json.loads(h.event_types_json or "[]"))
            )
        ]

        for hook in matching:
            status = "delivered"
            status_code: int | None = None
            err_msg: str | None = None
            body = {"event_type": event_type, "payload": payload, "sent_at": utc_now().isoformat()}
            with get_observer().span(
                "hooks",
                "dispatch",
                metadata={"hook_id": hook.id, "event_type": event_type},
            ) as span:
                try:
                    async with httpx.AsyncClient(
                        timeout=self._http_timeout,
                        transport=self._transport,
                    ) as client:
                        resp = await client.post(hook.target_url, json=body)
                        status_code = resp.status_code
                        if resp.status_code >= 400:
                            status = "failed"
                            err_msg = f"HTTP {resp.status_code}"
                            span.status = "error"
                except Exception as exc:
                    status = "failed"
                    err_msg = str(exc)
                    span.status = "error"

            async with self._session_factory() as session:
                async with session.begin():
                    session.add(
                        HookDeliveryModel(
                            id=new_id("dlv"),
                            hook_id=hook.id,
                            event_type=event_type,
                            payload_json=json.dumps(body, ensure_ascii=False),
                            status=status,
                            status_code=status_code,
                            error_message=err_msg,
                            created_at=utc_now(),
                        )
                    )
            dispatched += 1
        return dispatched
