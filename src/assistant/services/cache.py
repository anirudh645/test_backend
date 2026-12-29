"""TTL + tag-invalidation in-memory cache so reuse never returns stale data."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float
    tags: frozenset[str]


class TTLCache:
    """Thread-safe cache supporting per-entry TTL and instant tag-based invalidation."""

    def __init__(self, *, default_ttl_seconds: float = 60.0) -> None:
        self._default_ttl = float(default_ttl_seconds)
        self._lock = threading.Lock()
        self._entries: dict[str, _CacheEntry] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                self.misses += 1
                return None
            self.hits += 1
            return entry.value

    def set(
        self,
        key: str,
        value: Any,
        *,
        ttl_seconds: float | None = None,
        tags: Iterable[str] = (),
    ) -> None:
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        with self._lock:
            self._entries[key] = _CacheEntry(
                value=value,
                expires_at=time.monotonic() + ttl,
                tags=frozenset(tags),
            )

    def invalidate_key(self, key: str) -> bool:
        with self._lock:
            return self._entries.pop(key, None) is not None

    def invalidate_tag(self, tag: str) -> int:
        with self._lock:
            stale_keys = [k for k, v in self._entries.items() if tag in v.tags]
            for k in stale_keys:
                self._entries.pop(k, None)
            return len(stale_keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "size": len(self._entries),
                "hits": self.hits,
                "misses": self.misses,
            }
