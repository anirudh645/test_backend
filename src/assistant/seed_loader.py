"""Loaders for local seed data (M1 profile/settings/samples + M2 notes/tasks/events/conversations)."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from .domain import (
    ConversationRecord,
    EventRecord,
    NoteRecord,
    SettingsProfile,
    TaskRecord,
    TaskStatus,
    UserProfile,
)
from .storage import read_json_file


def load_user_profile(seed_root: str | Path) -> UserProfile | None:
    """Load `profile/profile.json` if present under `seed_root`."""
    path = Path(seed_root) / "profile" / "profile.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in '{path}'")
    return UserProfile.from_dict(raw)


def load_raw_profile_dict(seed_root: str | Path) -> dict[str, Any] | None:
    """Load raw dict from `profile/profile.json` for feeding into `load_settings`."""
    path = Path(seed_root) / "profile" / "profile.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in '{path}'")
    return raw


def load_settings_profiles(seed_root: str | Path) -> dict[str, SettingsProfile]:
    """Load named presets from `profile/settings-profiles.json` keyed by profile id."""
    path = Path(seed_root) / "profile" / "settings-profiles.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return {}
    entries = raw.get("profiles", []) if isinstance(raw, dict) else []
    return {
        item["id"]: SettingsProfile.from_dict(item)
        for item in entries
        if isinstance(item, dict) and "id" in item
    }


def load_settings_utterances(seed_root: str | Path) -> list[str]:
    """Load non-empty lines from `profile/settings-utterances.txt`."""
    path = Path(seed_root) / "profile" / "settings-utterances.txt"
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_text_snippets(seed_root: str | Path) -> list[str]:
    """Load paragraph snippets from `samples/text-snippets-mixed.txt`."""
    path = Path(seed_root) / "samples" / "text-snippets-mixed.txt"
    if not path.exists():
        return []
    content = path.read_text(encoding="utf-8")
    return [block.strip() for block in content.split("\n\n") if block.strip()]


def load_notes(seed_root: str | Path) -> list[NoteRecord]:
    """Load `notes/notes.json` (`body` maps to `content`)."""
    path = Path(seed_root) / "notes" / "notes.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return []
    items = raw.get("notes", []) if isinstance(raw, dict) else raw
    return [NoteRecord.from_dict(item) for item in items if isinstance(item, dict)]


def load_tasks(seed_root: str | Path) -> list[TaskRecord]:
    """Load `tasks/tasks.json` (`due` -> `due_at`, `recurrence` -> `recurrence_rule`)."""
    path = Path(seed_root) / "tasks" / "tasks.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return []
    items = raw.get("tasks", []) if isinstance(raw, dict) else raw
    return [TaskRecord.from_dict(item) for item in items if isinstance(item, dict)]


def load_old_todo_csv(seed_root: str | Path) -> list[TaskRecord]:
    """Load legacy `tasks/old-todo-export.csv` defensively (preserving loose due strings in extra)."""
    path = Path(seed_root) / "tasks" / "old-todo-export.csv"
    if not path.exists():
        return []
    records: list[TaskRecord] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            title = (row.get("Task") or "").strip()
            if not title:
                continue
            done_flag = (row.get("Done") or "").strip().lower() in {"x", "yes", "true", "1", "done"}
            raw_due = (row.get("Due") or "").strip()
            list_name = (row.get("List") or "").strip() or None
            notes = (row.get("Notes") or "").strip()
            extra: dict[str, Any] = {"source": "old-todo-export.csv"}
            if raw_due:
                extra["raw_due"] = raw_due
            records.append(
                TaskRecord(
                    title=title,
                    description=notes,
                    status=TaskStatus.DONE if done_flag else TaskStatus.OPEN,
                    project=list_name,
                    tags=[list_name.lower()] if list_name else [],
                    extra=extra,
                )
            )
    return records


def load_events(seed_root: str | Path) -> list[EventRecord]:
    """Load `calendar/events.json` preserving timezone, recurrence rule, and exdates."""
    path = Path(seed_root) / "calendar" / "events.json"
    raw = read_json_file(path, default=None)
    if raw is None:
        return []
    default_tz = raw.get("default_timezone", "Asia/Kolkata") if isinstance(raw, dict) else "Asia/Kolkata"
    items = raw.get("events", []) if isinstance(raw, dict) else raw
    events: list[EventRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        data = dict(item)
        data.setdefault("timezone", default_tz)
        events.append(EventRecord.from_dict(data))
    return events


def load_conversations(seed_root: str | Path) -> list[ConversationRecord]:
    """Load all `conversations/*.json` transcripts sorted by filename."""
    conv_dir = Path(seed_root) / "conversations"
    if not conv_dir.exists():
        return []
    convs: list[ConversationRecord] = []
    for path in sorted(conv_dir.glob("*.json")):
        raw = read_json_file(path, default=None)
        if isinstance(raw, dict):
            raw.setdefault("title", path.stem)
            convs.append(ConversationRecord.from_dict(raw))
    return convs

