"""Single multiplexed live progress hub feeding WebSocket clients across jobs, uploads, and runs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any


class ProgressHub:
    """In-memory asyncio pub/sub broadcasting progress events for every subsystem."""

    def __init__(self, *, history_size: int = 200) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._history: list[dict[str, Any]] = []
        self._latest_by_item: dict[str, dict[str, Any]] = {}
        self._history_size = history_size

    def subscribe(self, *, max_queue: int = 100) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(
        self,
        *,
        channel: str,  # "job", "upload", "stream", "workflow", "rag"
        item_id: str,
        status: str,
        progress: float | None = None,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "channel": channel,
            "item_id": item_id,
            "status": status,
            "progress": round(progress, 3) if progress is not None else None,
            "message": message,
            "data": data or {},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._history.append(event)
        self._latest_by_item[item_id] = event
        if len(self._latest_by_item) > self._history_size * 2:
            oldest = next(iter(self._latest_by_item))
            self._latest_by_item.pop(oldest, None)
        if len(self._history) > self._history_size:
            self._history.pop(0)
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    def recent(self, *, channel: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = self._history if channel is None else [e for e in self._history if e["channel"] == channel]
        return items[-limit:]

    def latest(self, item_id: str) -> dict[str, Any] | None:
        return self._latest_by_item.get(item_id)
