"""M1 tests for local storage layout, migration, domain forward-compatibility, timezones, and seed loading."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from assistant.domain import (
    EventRecord,
    NoteRecord,
    Priority,
    TaskRecord,
    TaskStatus,
    to_user_timezone,
)
from assistant.seed_loader import (
    load_settings_profiles,
    load_settings_utterances,
    load_user_profile,
)
from assistant.storage import (
    StorageError,
    atomic_write_json,
    ensure_data_layout,
    migrate_data_dir,
    read_json_file,
)


def test_data_layout_and_migration_to_external_location(tmp_path: Path) -> None:
    src = tmp_path / "laptop_data"
    dst = tmp_path / "external_drive_data"
    paths = ensure_data_layout(src)

    sample_note = NoteRecord(title="Day 1", content="केरल सूची — café reservation").to_dict()
    atomic_write_json(paths.db_dir / "note_v1.json", sample_note, wrap_envelope=True)

    migrated = migrate_data_dir(src, dst)
    data, schema_version = read_json_file(
        migrated.db_dir / "note_v1.json", unwrap_envelope=True
    )
    assert schema_version == 1
    assert data["content"] == "केरल सूची — café reservation"

    # Non-empty target without overwrite fails safely
    with pytest.raises(StorageError, match="not empty"):
        migrate_data_dir(src, dst, overwrite=False)

    # Target inside source fails safely
    with pytest.raises(StorageError, match="inside source"):
        migrate_data_dir(src, src / "nested")


def test_note_forward_compatibility_across_releases() -> None:
    # Old note saved without newer optional fields (tags, sensitivity, version, deleted_at)
    old_payload = {
        "id": "note_old1",
        "title": "First Note",
        "content": "Saved on release 0.1 with café & हिन्दी text",
        "created_at": "2026-01-05T09:00:00+05:30",
    }
    loaded_old = NoteRecord.from_dict(old_payload)
    assert loaded_old.title == "First Note"
    assert loaded_old.tags == []
    assert loaded_old.version == 1

    # Future note with unknown fields round-trips without losing them
    future_payload = {
        **old_payload,
        "schema_version": 3,
        "future_pin_color": "amber",
    }
    loaded_future = NoteRecord.from_dict(future_payload)
    assert loaded_future.extra["future_pin_color"] == "amber"
    assert loaded_future.to_dict()["future_pin_color"] == "amber"


def test_late_night_flight_crossing_midnight_and_timezones() -> None:
    ist = ZoneInfo("Asia/Kolkata")
    depart = datetime(2026, 3, 14, 23, 30, tzinfo=ist)
    arrive = datetime(2026, 3, 15, 2, 15, tzinfo=ist)

    flight = EventRecord(
        title="BLR -> DEL late flight",
        start_at=depart,
        end_at=arrive,
        timezone="Asia/Kolkata",
    )
    assert flight.crosses_midnight_local is True
    assert flight.duration_minutes == 165.0
    assert to_user_timezone(flight.start_at, "Asia/Kolkata").day == 14
    assert to_user_timezone(flight.end_at, "Asia/Kolkata").day == 15

    # Round-trip preserves exact UTC instants
    reloaded = EventRecord.from_dict(flight.to_dict())
    assert reloaded.start_at == flight.start_at
    assert reloaded.end_at == flight.end_at

    # End before start is rejected clearly
    with pytest.raises(ValueError, match="cannot be before"):
        EventRecord(title="Broken", start_at=arrive, end_at=depart)


def test_task_round_trip_with_enums() -> None:
    task = TaskRecord(
        title="Send Helio summary",
        priority=Priority.HIGH,
        status=TaskStatus.IN_PROGRESS,
        project="Beacon",
    )
    reloaded = TaskRecord.from_dict(task.to_dict())
    assert reloaded.priority == Priority.HIGH
    assert reloaded.status == TaskStatus.IN_PROGRESS
    assert reloaded.project == "Beacon"


def test_seed_loader_reads_profile_and_presets(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / "profile.json").write_text(
        json.dumps(
            {
                "name": "Meera Iyer",
                "display_name": "Meera",
                "timezone": "Asia/Kolkata",
                "language": "en-IN",
                "locale_formats": {"date": "DD/MM/YYYY", "time": "24h", "currency": "INR"},
                "communication_style": {
                    "tone": "friendly-professional",
                    "verbosity": "concise",
                    "formality": "medium",
                },
            }
        ),
        encoding="utf-8",
    )
    (profile_dir / "settings-profiles.json").write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "id": "deep-work",
                        "name": "Deep Work",
                        "description": "Minimal interruptions while focusing.",
                        "settings": {"tone": "neutral", "verbosity": "minimal"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (profile_dir / "settings-utterances.txt").write_text(
        "Be more concise from now on.\nSwitch to Deep Work mode.\n",
        encoding="utf-8",
    )

    user = load_user_profile(tmp_path)
    assert user is not None
    assert user.name == "Meera Iyer"
    assert user.timezone == "Asia/Kolkata"

    presets = load_settings_profiles(tmp_path)
    assert "deep-work" in presets
    assert presets["deep-work"].settings["verbosity"] == "minimal"

    utterances = load_settings_utterances(tmp_path)
    assert len(utterances) == 2
