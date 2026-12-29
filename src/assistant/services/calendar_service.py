"""Calendar service with DST-safe recurring event expansion, EXDATE exceptions, and conflict detection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

from ..domain import EventRecord, ensure_utc, to_user_timezone
from ..repositories import DataStore, EntityNotFoundError
from .hook_service import HookService


@dataclass(frozen=True)
class EventOccurrence:
    """Single expanded occurrence of a one-off or recurring event."""

    event_id: str
    title: str
    start_at: datetime  # UTC
    end_at: datetime  # UTC
    timezone: str
    location: str
    is_recurring: bool
    start_local: str
    end_local: str


@dataclass(frozen=True)
class EventConflict:
    """Two occurrences whose UTC intervals overlap."""

    event_a_id: str
    event_a_title: str
    event_b_id: str
    event_b_title: str
    overlap_start: datetime
    overlap_end: datetime


def _parse_exdates(exdates: list[str], tz_name: str) -> set[str]:
    """Normalize exception entries to local YYYY-MM-DD date keys in the event's timezone."""
    keys: set[str] = set()
    for raw in exdates:
        text = str(raw).strip()
        if not text:
            continue
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            keys.add(text)
            continue
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                keys.add(dt.strftime("%Y-%m-%d"))
            else:
                keys.add(dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d"))
        except ValueError:
            # Handle basic ICS format YYYYMMDDTHHMMSS
            if len(text) >= 8 and text[:8].isdigit():
                keys.add(f"{text[0:4]}-{text[4:6]}-{text[6:8]}")
    return keys


def expand_event_occurrences(
    event: EventRecord,
    window_start: datetime,
    window_end: datetime,
) -> list[EventOccurrence]:
    """Expand an event across `[window_start, window_end]` preserving wall-clock time across DST.

    Recurring rules are evaluated against naive local wall-clock datetimes inside
    `event.timezone` (e.g. `America/New_York`), then converted back to UTC — so a
    10:00 AM New York meeting stays 10:00 AM New York after spring-forward DST even
    though its UTC/IST timestamp shifts by 1 hour.
    """
    win_start_utc = ensure_utc(window_start)
    win_end_utc = ensure_utc(window_end)
    duration = event.end_at - event.start_at
    tz = ZoneInfo(event.timezone)

    if not event.recurrence_rule:
        if event.end_at > win_start_utc and event.start_at < win_end_utc:
            return [
                EventOccurrence(
                    event_id=event.id,
                    title=event.title,
                    start_at=event.start_at,
                    end_at=event.end_at,
                    timezone=event.timezone,
                    location=event.location,
                    is_recurring=False,
                    start_local=to_user_timezone(event.start_at, event.timezone).isoformat(),
                    end_local=to_user_timezone(event.end_at, event.end_timezone or event.timezone).isoformat(),
                )
            ]
        return []

    local_start_naive = event.start_at.astimezone(tz).replace(tzinfo=None)
    local_win_start_naive = win_start_utc.astimezone(tz).replace(tzinfo=None)
    local_win_end_naive = win_end_utc.astimezone(tz).replace(tzinfo=None)
    exdate_keys = _parse_exdates(event.exceptions, event.timezone)

    rule = rrulestr(event.recurrence_rule, dtstart=local_start_naive)
    # Pad window slightly by event duration so an event starting just before window_start still appears
    raw_starts = rule.between(
        local_win_start_naive - duration,
        local_win_end_naive,
        inc=True,
    )

    occurrences: list[EventOccurrence] = []
    for naive_occ in raw_starts:
        if naive_occ.strftime("%Y-%m-%d") in exdate_keys:
            continue
        occ_start_local = naive_occ.replace(tzinfo=tz)
        occ_start_utc = occ_start_local.astimezone(timezone.utc)
        occ_end_utc = occ_start_utc + duration
        if occ_end_utc > win_start_utc and occ_start_utc < win_end_utc:
            occurrences.append(
                EventOccurrence(
                    event_id=event.id,
                    title=event.title,
                    start_at=occ_start_utc,
                    end_at=occ_end_utc,
                    timezone=event.timezone,
                    location=event.location,
                    is_recurring=True,
                    start_local=occ_start_local.isoformat(),
                    end_local=occ_end_utc.astimezone(tz).isoformat(),
                )
            )
    return occurrences


def detect_conflicts(occurrences: list[EventOccurrence]) -> list[EventConflict]:
    """Detect all pairwise overlapping occurrences across mixed time zones."""
    ordered = sorted(occurrences, key=lambda o: (o.start_at, o.end_at))
    conflicts: list[EventConflict] = []
    for i in range(len(ordered)):
        a = ordered[i]
        for j in range(i + 1, len(ordered)):
            b = ordered[j]
            if b.start_at >= a.end_at:
                break
            if a.event_id == b.event_id:
                continue
            conflicts.append(
                EventConflict(
                    event_a_id=a.event_id,
                    event_a_title=a.title,
                    event_b_id=b.event_id,
                    event_b_title=b.title,
                    overlap_start=max(a.start_at, b.start_at),
                    overlap_end=min(a.end_at, b.end_at),
                )
            )
    return conflicts


class CalendarService:
    def __init__(self, store: DataStore, hooks: HookService | None = None) -> None:
        self._store = store
        self._hooks = hooks

    async def _emit(self, event_type: str, evt: EventRecord) -> None:
        if self._hooks is not None:
            await self._hooks.emit(event_type, evt.to_dict())

    async def create(self, evt: EventRecord, *, actor: str = "user") -> EventRecord:
        created = await self._store.create_event(evt, actor=actor)
        await self._emit("event.created", created)
        return created

    async def get(self, event_id: str, *, include_deleted: bool = False) -> EventRecord:
        evt = await self._store.get_event(event_id, include_deleted=include_deleted)
        if evt is None:
            raise EntityNotFoundError("event", event_id)
        return evt

    async def list(self, *, include_deleted: bool = False) -> list[EventRecord]:
        return await self._store.list_events(include_deleted=include_deleted)

    async def update(
        self,
        event_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int,
        actor: str = "user",
    ) -> EventRecord:
        updated = await self._store.update_event(
            event_id, changes, expected_version=expected_version, actor=actor
        )
        await self._emit("event.updated", updated)
        return updated

    async def add_exception(
        self, event_id: str, exdate: str, *, expected_version: int, actor: str = "user"
    ) -> EventRecord:
        evt = await self.get(event_id)
        exdates = list(evt.exceptions)
        if exdate not in exdates:
            exdates.append(exdate)
        return await self.update(
            event_id, {"exceptions": exdates}, expected_version=expected_version, actor=actor
        )

    async def delete(
        self, event_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> EventRecord:
        deleted = await self._store.delete_event(event_id, expected_version=expected_version, actor=actor)
        await self._emit("event.deleted", deleted)
        return deleted

    async def restore(
        self, event_id: str, *, expected_version: int | None = None, actor: str = "user"
    ) -> EventRecord:
        restored = await self._store.restore_event(event_id, expected_version=expected_version, actor=actor)
        await self._emit("event.restored", restored)
        return restored

    async def agenda(
        self, window_start: datetime, window_end: datetime
    ) -> tuple[list[EventOccurrence], list[EventConflict]]:
        """Return expanded DST-safe occurrences and conflict hints inside the given window."""
        events = await self._store.list_events(include_deleted=False)
        occurrences: list[EventOccurrence] = []
        for evt in events:
            occurrences.extend(expand_event_occurrences(evt, window_start, window_end))
        occurrences.sort(key=lambda o: o.start_at)
        return occurrences, detect_conflicts(occurrences)
