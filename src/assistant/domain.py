"""Shared domain models, enums, and timezone-safe datetime helpers.

Every persisted record carries `schema_version` and preserves unknown future keys in
`extra` so older saved records remain readable across releases.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

MODEL_SCHEMA_VERSION = 1


class Priority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class TaskStatus(str, Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    CANCELLED = "cancelled"


class SensitivityLevel(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class ActorType(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    SCRIPT = "script"


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    token = uuid4().hex
    return f"{prefix}_{token}" if prefix else token


def ensure_utc(dt: datetime, *, assume_tz: str = "Asia/Kolkata") -> datetime:
    """Convert any datetime to timezone-aware UTC.

    Naive datetimes are interpreted in `assume_tz` (default Asia/Kolkata) rather than
    silently trusting the host machine's local clock.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(assume_tz))
    return dt.astimezone(timezone.utc)


def parse_datetime(value: str | datetime, *, default_tz: str = "Asia/Kolkata") -> datetime:
    """Parse an ISO-8601 string (or datetime) into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        return ensure_utc(value, assume_tz=default_tz)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return ensure_utc(parsed, assume_tz=default_tz)


def to_user_timezone(dt: datetime, tz_name: str = "Asia/Kolkata") -> datetime:
    """Convert a datetime into the specified IANA timezone."""
    return ensure_utc(dt, assume_tz=tz_name).astimezone(ZoneInfo(tz_name))


def _split_known_extra(
    data: dict[str, Any], known_fields: set[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    known = {k: v for k, v in data.items() if k in known_fields}
    extra = {k: v for k, v in data.items() if k not in known_fields and k != "extra"}
    if isinstance(data.get("extra"), dict):
        extra = {**data["extra"], **extra}
    return known, extra


def _jsonify_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return ensure_utc(val).isoformat()
    if isinstance(val, Enum):
        return val.value
    if isinstance(val, dict):
        return {k: _jsonify_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_jsonify_value(item) for item in val]
    return val


@dataclass
class VersionedRecord:
    """Base mixin providing forward-compatible JSON dict serialization."""

    schema_version: int = MODEL_SCHEMA_VERSION
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        extra = raw.pop("extra", {}) or {}
        serialized = {k: _jsonify_value(v) for k, v in raw.items()}
        # Keep unknown future fields at top level so round-tripping loses nothing
        for k, v in extra.items():
            serialized.setdefault(k, _jsonify_value(v))
        return serialized


@dataclass
class NoteRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("note"))
    title: str = ""
    content: str = ""
    tags: list[str] = field(default_factory=list)
    project_id: str | None = None
    sensitivity: SensitivityLevel = SensitivityLevel.INTERNAL
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NoteRecord":
        known_fields = {
            "id",
            "title",
            "content",
            "body",
            "tags",
            "project_id",
            "sensitivity",
            "created_at",
            "updated_at",
            "version",
            "deleted_at",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        created = parse_datetime(known["created_at"]) if known.get("created_at") else utc_now()
        updated = parse_datetime(known["updated_at"]) if known.get("updated_at") else created
        deleted = parse_datetime(known["deleted_at"]) if known.get("deleted_at") else None
        raw_sens = known.get("sensitivity", SensitivityLevel.INTERNAL.value)
        text = known.get("content")
        if text is None:
            text = known.get("body", "")
        return cls(
            id=str(known.get("id") or new_id("note")),
            title=str(known.get("title", "")),
            content=str(text),
            tags=list(known.get("tags") or []),
            project_id=known.get("project_id"),
            sensitivity=SensitivityLevel(raw_sens),
            created_at=created,
            updated_at=updated,
            version=int(known.get("version", 1)),
            deleted_at=deleted,
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class TaskRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("task"))
    title: str = ""
    description: str = ""
    status: TaskStatus = TaskStatus.OPEN
    priority: Priority = Priority.MEDIUM
    due_at: datetime | None = None
    timezone: str = "Asia/Kolkata"
    tags: list[str] = field(default_factory=list)
    project: str | None = None
    project_id: str | None = None
    recurrence_rule: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskRecord":
        known_fields = {
            "id",
            "title",
            "description",
            "status",
            "priority",
            "due_at",
            "due",
            "timezone",
            "tags",
            "project",
            "project_id",
            "recurrence_rule",
            "recurrence",
            "created_at",
            "updated_at",
            "version",
            "deleted_at",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        tz_name = str(known.get("timezone") or "Asia/Kolkata")
        created = parse_datetime(known["created_at"], default_tz=tz_name) if known.get("created_at") else utc_now()
        updated = parse_datetime(known["updated_at"], default_tz=tz_name) if known.get("updated_at") else created
        raw_due = known.get("due_at") or known.get("due")
        due = parse_datetime(raw_due, default_tz=tz_name) if raw_due else None
        deleted = parse_datetime(known["deleted_at"], default_tz=tz_name) if known.get("deleted_at") else None
        recur = known.get("recurrence_rule") or known.get("recurrence")
        return cls(
            id=str(known.get("id") or new_id("task")),
            title=str(known.get("title", "")),
            description=str(known.get("description", "")),
            status=TaskStatus(known.get("status", TaskStatus.OPEN.value)),
            priority=Priority(known.get("priority", Priority.MEDIUM.value)),
            due_at=due,
            timezone=tz_name,
            tags=list(known.get("tags") or []),
            project=known.get("project"),
            project_id=known.get("project_id"),
            recurrence_rule=str(recur) if recur else None,
            created_at=created,
            updated_at=updated,
            version=int(known.get("version", 1)),
            deleted_at=deleted,
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class EventRecord(VersionedRecord):
    """Calendar event storing UTC start/end alongside original IANA timezone.

    Supports events that cross midnight (e.g. late-night flights) safely because
    both endpoints are stored as full timezone-aware UTC datetimes.
    """

    id: str = field(default_factory=lambda: new_id("evt"))
    title: str = ""
    start_at: datetime = field(default_factory=utc_now)
    end_at: datetime = field(default_factory=utc_now)
    timezone: str = "Asia/Kolkata"
    end_timezone: str | None = None
    all_day: bool = False
    description: str = ""
    location: str = ""
    attendees: list[str] = field(default_factory=list)
    project_id: str | None = None
    recurrence_rule: str | None = None
    exceptions: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None

    def __post_init__(self) -> None:
        self.start_at = ensure_utc(self.start_at, assume_tz=self.timezone)
        self.end_at = ensure_utc(self.end_at, assume_tz=self.end_timezone or self.timezone)
        if self.end_at < self.start_at:
            raise ValueError(
                f"Event '{self.title}' end_at ({self.end_at.isoformat()}) cannot be before "
                f"start_at ({self.start_at.isoformat()})"
            )

    @property
    def crosses_midnight_local(self) -> bool:
        """Return True if start and end fall on different calendar dates in the event's timezone."""
        start_local = to_user_timezone(self.start_at, self.timezone)
        end_local = to_user_timezone(self.end_at, self.end_timezone or self.timezone)
        return start_local.date() != end_local.date()

    @property
    def duration_minutes(self) -> float:
        return (self.end_at - self.start_at).total_seconds() / 60.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EventRecord":
        known_fields = {
            "id",
            "title",
            "start_at",
            "start",
            "end_at",
            "end",
            "timezone",
            "end_timezone",
            "all_day",
            "description",
            "notes",
            "location",
            "attendees",
            "project_id",
            "recurrence_rule",
            "recurrence",
            "exceptions",
            "created_at",
            "updated_at",
            "version",
            "deleted_at",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        tz_name = str(known.get("timezone") or "Asia/Kolkata")
        end_tz = known.get("end_timezone")
        raw_start = known.get("start_at") or known.get("start")
        raw_end = known.get("end_at") or known.get("end")
        start_dt = parse_datetime(raw_start, default_tz=tz_name)
        end_dt = parse_datetime(raw_end, default_tz=end_tz or tz_name)
        created = parse_datetime(known["created_at"], default_tz=tz_name) if known.get("created_at") else utc_now()
        updated = parse_datetime(known["updated_at"], default_tz=tz_name) if known.get("updated_at") else created
        deleted = parse_datetime(known["deleted_at"], default_tz=tz_name) if known.get("deleted_at") else None
        rrule = known.get("recurrence_rule")
        exceptions = list(known.get("exceptions") or [])
        rec_obj = known.get("recurrence")
        if isinstance(rec_obj, dict):
            rrule = rrule or rec_obj.get("rrule")
            exceptions = exceptions or list(rec_obj.get("exdates") or [])
        elif isinstance(rec_obj, str) and not rrule:
            rrule = rec_obj
        desc = known.get("description")
        if desc is None:
            desc = known.get("notes", "")
        return cls(
            id=str(known.get("id") or new_id("evt")),
            title=str(known.get("title", "")),
            start_at=start_dt,
            end_at=end_dt,
            timezone=tz_name,
            end_timezone=str(end_tz) if end_tz else None,
            all_day=bool(known.get("all_day", False)),
            description=str(desc),
            location=str(known.get("location", "")),
            attendees=list(known.get("attendees") or []),
            project_id=known.get("project_id"),
            recurrence_rule=str(rrule) if rrule else None,
            exceptions=exceptions,
            created_at=created,
            updated_at=updated,
            version=int(known.get("version", 1)),
            deleted_at=deleted,
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class MessageRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("msg"))
    conversation_id: str = ""
    role: ActorType = ActorType.USER
    content: str = ""
    created_at: datetime = field(default_factory=utc_now)
    deleted_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MessageRecord":
        known_fields = {
            "id",
            "conversation_id",
            "role",
            "content",
            "created_at",
            "ts",
            "deleted_at",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        raw_created = known.get("created_at") or known.get("ts")
        created = parse_datetime(raw_created) if raw_created else utc_now()
        deleted = parse_datetime(known["deleted_at"]) if known.get("deleted_at") else None
        return cls(
            id=str(known.get("id") or new_id("msg")),
            conversation_id=str(known.get("conversation_id", "")),
            role=ActorType(known.get("role", ActorType.USER.value)),
            content=str(known.get("content", "")),
            created_at=created,
            deleted_at=deleted,
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class ConversationRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("conv"))
    title: str = ""
    project_id: str | None = None
    scope: dict[str, Any] = field(default_factory=dict)
    incognito: bool = False
    learning_paused: bool = False
    messages: list[MessageRecord] = field(default_factory=list)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConversationRecord":
        known_fields = {
            "id",
            "title",
            "project_id",
            "scope",
            "incognito",
            "learning_paused",
            "messages",
            "created_at",
            "started_at",
            "updated_at",
            "version",
            "deleted_at",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        raw_created = known.get("created_at") or known.get("started_at")
        created = parse_datetime(raw_created) if raw_created else utc_now()
        updated = parse_datetime(known["updated_at"]) if known.get("updated_at") else created
        deleted = parse_datetime(known["deleted_at"]) if known.get("deleted_at") else None
        conv_id = str(known.get("id") or new_id("conv"))
        msgs = []
        for m in known.get("messages") or []:
            msg_data = dict(m)
            msg_data.setdefault("conversation_id", conv_id)
            msgs.append(MessageRecord.from_dict(msg_data))
        return cls(
            id=conv_id,
            title=str(known.get("title", "")),
            project_id=known.get("project_id"),
            scope=dict(known.get("scope") or {}),
            incognito=bool(known.get("incognito", False)),
            learning_paused=bool(known.get("learning_paused", False)),
            messages=msgs,
            created_at=created,
            updated_at=updated,
            version=int(known.get("version", 1)),
            deleted_at=deleted,
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class ProjectRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("proj"))
    name: str = ""
    description: str = ""
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None


@dataclass
class WorkflowRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("wf"))
    name: str = ""
    description: str = ""
    definition: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    project_id: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None


@dataclass
class MemoryEntryRecord(VersionedRecord):
    id: str = field(default_factory=lambda: new_id("mem"))
    key: str = ""
    content: str = ""
    category: str = "preference"
    source_type: str = "manual"
    source_id: str | None = None
    confidence: float = 1.0
    sensitivity: SensitivityLevel = SensitivityLevel.INTERNAL
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 1
    deleted_at: datetime | None = None


@dataclass
class RevisionRecord:
    id: str
    entity_type: str
    entity_id: str
    version: int
    operation: str
    actor: str
    snapshot: dict[str, Any]
    changed_fields: list[str]
    created_at: datetime


@dataclass
class WorkingHours:
    days: list[str] = field(default_factory=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri"])
    start: str = "10:00"
    end: str = "18:00"


@dataclass
class LocaleFormats:
    date: str = "DD/MM/YYYY"
    time: str = "24h"
    currency: str = "INR"
    number_grouping: str = "lakh-crore"
    example_number: str = "1,85,000"


@dataclass
class CommunicationStyle:
    tone: str = "friendly-professional"
    verbosity: str = "concise"
    formality: str = "medium"


@dataclass
class UserProfile(VersionedRecord):
    name: str = ""
    display_name: str = ""
    title: str = ""
    organization: str = ""
    location: str = ""
    language: str = "en-IN"
    timezone: str = "Asia/Kolkata"
    working_hours: WorkingHours = field(default_factory=WorkingHours)
    week_starts_on: str = "Monday"
    locale_formats: LocaleFormats = field(default_factory=LocaleFormats)
    communication_style: CommunicationStyle = field(default_factory=CommunicationStyle)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UserProfile":
        known_fields = {
            "name",
            "display_name",
            "title",
            "organization",
            "location",
            "language",
            "timezone",
            "working_hours",
            "week_starts_on",
            "locale_formats",
            "communication_style",
            "schema_version",
        }
        known, extra = _split_known_extra(data, known_fields)
        wh_raw = known.get("working_hours") or {}
        lf_raw = known.get("locale_formats") or {}
        cs_raw = known.get("communication_style") or {}
        return cls(
            name=str(known.get("name", "")),
            display_name=str(known.get("display_name", "")),
            title=str(known.get("title", "")),
            organization=str(known.get("organization", "")),
            location=str(known.get("location", "")),
            language=str(known.get("language", "en-IN")),
            timezone=str(known.get("timezone", "Asia/Kolkata")),
            working_hours=WorkingHours(
                days=list(wh_raw.get("days", ["Mon", "Tue", "Wed", "Thu", "Fri"])),
                start=str(wh_raw.get("start", "10:00")),
                end=str(wh_raw.get("end", "18:00")),
            ),
            week_starts_on=str(known.get("week_starts_on", "Monday")),
            locale_formats=LocaleFormats(
                date=str(lf_raw.get("date", "DD/MM/YYYY")),
                time=str(lf_raw.get("time", "24h")),
                currency=str(lf_raw.get("currency", "INR")),
                number_grouping=str(lf_raw.get("number_grouping", "lakh-crore")),
                example_number=str(lf_raw.get("example_number", "1,85,000")),
            ),
            communication_style=CommunicationStyle(
                tone=str(cs_raw.get("tone", "friendly-professional")),
                verbosity=str(cs_raw.get("verbosity", "concise")),
                formality=str(cs_raw.get("formality", "medium")),
            ),
            schema_version=int(known.get("schema_version", MODEL_SCHEMA_VERSION)),
            extra=extra,
        )


@dataclass
class SettingsProfile:
    """Named preset of hot-reloadable preferences (e.g., deep-work, weekend, travel)."""

    id: str
    name: str
    description: str
    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SettingsProfile":
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data.get("label") or data["id"]),
            description=str(data.get("description", "")),
            settings=dict(data.get("settings") or {}),
        )
