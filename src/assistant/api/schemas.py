"""Separate Create / Update / Read Pydantic v2 schemas for the local API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ..domain import Priority, SensitivityLevel, TaskStatus


# ------------------------------------------------------------------
# Settings (hot-reload API)
# ------------------------------------------------------------------
class SettingsPatchRequest(BaseModel):
    changes: dict[str, Any] = Field(default_factory=dict)


class SettingsReadResponse(BaseModel):
    schema_version: int
    settings: dict[str, Any]
    metadata: dict[str, dict[str, Any]]
    can_undo: bool


# ------------------------------------------------------------------
# Notes
# ------------------------------------------------------------------
class NoteCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    content: str = ""
    tags: list[str] = Field(default_factory=list)
    project_id: str | None = None
    sensitivity: SensitivityLevel = SensitivityLevel.INTERNAL


class NoteUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    title: str | None = None
    content: str | None = None
    tags: list[str] | None = None
    project_id: str | None = None
    sensitivity: SensitivityLevel | None = None


class NoteReadResponse(BaseModel):
    id: str
    title: str
    content: str
    tags: list[str]
    project_id: str | None
    sensitivity: str
    version: int
    created_at: str
    updated_at: str
    deleted_at: str | None = None
    schema_version: int = 1


class RestoreVersionRequest(BaseModel):
    target_version: int = Field(..., ge=1)
    expected_version: int | None = Field(default=None, ge=1)


# ------------------------------------------------------------------
# Tasks
# ------------------------------------------------------------------
class TaskCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    description: str = ""
    status: TaskStatus = TaskStatus.OPEN
    priority: Priority = Priority.MEDIUM
    due_at: datetime | None = None
    timezone: str = "Asia/Kolkata"
    tags: list[str] = Field(default_factory=list)
    project: str | None = None
    project_id: str | None = None
    recurrence_rule: str | None = None


class TaskUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    title: str | None = None
    description: str | None = None
    status: TaskStatus | None = None
    priority: Priority | None = None
    due_at: datetime | None = None
    timezone: str | None = None
    tags: list[str] | None = None
    project: str | None = None
    project_id: str | None = None
    recurrence_rule: str | None = None


class TaskReadResponse(BaseModel):
    id: str
    title: str
    description: str
    status: str
    priority: str
    due_at: str | None
    timezone: str
    tags: list[str]
    project: str | None
    project_id: str | None
    recurrence_rule: str | None
    version: int
    created_at: str
    updated_at: str
    deleted_at: str | None = None
    schema_version: int = 1


# ------------------------------------------------------------------
# Calendar Events
# ------------------------------------------------------------------
class EventCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    start_at: datetime
    end_at: datetime
    timezone: str = "Asia/Kolkata"
    end_timezone: str | None = None
    all_day: bool = False
    description: str = ""
    location: str = ""
    attendees: list[str] = Field(default_factory=list)
    project_id: str | None = None
    recurrence_rule: str | None = None
    exceptions: list[str] = Field(default_factory=list)


class EventUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    title: str | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    timezone: str | None = None
    end_timezone: str | None = None
    all_day: bool | None = None
    description: str | None = None
    location: str | None = None
    attendees: list[str] | None = None
    project_id: str | None = None
    recurrence_rule: str | None = None
    exceptions: list[str] | None = None


class EventExceptionRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    exdate: str = Field(..., min_length=8)


class EventReadResponse(BaseModel):
    id: str
    title: str
    start_at: str
    end_at: str
    timezone: str
    end_timezone: str | None
    all_day: bool
    description: str
    location: str
    attendees: list[str]
    project_id: str | None
    recurrence_rule: str | None
    exceptions: list[str]
    version: int
    created_at: str
    updated_at: str
    deleted_at: str | None = None
    schema_version: int = 1


# ------------------------------------------------------------------
# Files (sandboxed)
# ------------------------------------------------------------------
class FileWriteRequest(BaseModel):
    path: str = Field(..., min_length=1)
    content: str
    root_index: int = 0


class FileMoveRequest(BaseModel):
    source: str = Field(..., min_length=1)
    destination: str = Field(..., min_length=1)


# ------------------------------------------------------------------
# Hooks (local-only)
# ------------------------------------------------------------------
class HookCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    event_types: list[str] = Field(..., min_length=1)
    target_url: str = Field(..., min_length=1)
    enabled: bool = True


# ------------------------------------------------------------------
# Generic version-checked delete / restore
# ------------------------------------------------------------------
class VersionedActionRequest(BaseModel):
    expected_version: int | None = Field(default=None, ge=1)
