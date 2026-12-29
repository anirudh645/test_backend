"""M2 tests: Alembic migrations, CRUD, soft delete, 30-day retention purge, FTS5 search, revision history, version concurrency, FK rules, and M2 seed loaders."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from assistant.db import Database
from assistant.db.migrate import current_revision, downgrade_db, upgrade_db
from assistant.domain import (
    ActorType,
    ConversationRecord,
    EventRecord,
    MemoryEntryRecord,
    MessageRecord,
    NoteRecord,
    Priority,
    ProjectRecord,
    TaskRecord,
    TaskStatus,
    WorkflowRecord,
)
from assistant.observability import ObservabilityRecorder, reset_observer
from assistant.repositories import DataStore, RetentionPolicy, VersionConflictError
from assistant.seed_loader import (
    load_conversations,
    load_events,
    load_notes,
    load_old_todo_csv,
    load_tasks,
)


@pytest.fixture
async def store(tmp_path: Path):
    db_path = tmp_path / "test_assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    data_store = DataStore(db, retention_policy=RetentionPolicy(soft_delete_retention_days=30))
    try:
        yield data_store, db_path
    finally:
        await db.dispose()
        reset_observer()


def test_alembic_upgrade_downgrade_upgrade_cycle(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_test.db"
    assert current_revision(db_path) is None

    upgrade_db(db_path, "001_m2_initial")
    assert current_revision(db_path) == "001_m2_initial"

    upgrade_db(db_path, "head")
    head_rev = current_revision(db_path)
    assert head_rev is not None

    downgrade_db(db_path, "001_m2_initial")
    assert current_revision(db_path) == "001_m2_initial"

    downgrade_db(db_path, "base")
    assert current_revision(db_path) is None

    upgrade_db(db_path, "head")
    assert current_revision(db_path) == head_rev


async def test_crud_all_core_entities_persist_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    upgrade_db(db_path)

    db1 = Database(db_path)
    s1 = DataStore(db1)
    proj = await s1.create_project(ProjectRecord(id="proj_alpha", name="Alpha"))
    note = await s1.create_note(NoteRecord(id="nt-001", title="Orion naming", content="Orion = warehouse", project_id=proj.id))
    task = await s1.create_task(TaskRecord(id="tk-001", title="Weekly summary", priority=Priority.HIGH, project_id=proj.id))
    evt = await s1.create_event(
        EventRecord(
            id="ev-001",
            title="Team standup",
            start_at=datetime(2026, 1, 5, 4, 45, tzinfo=timezone.utc),
            end_at=datetime(2026, 1, 5, 5, 0, tzinfo=timezone.utc),
            recurrence_rule="FREQ=WEEKLY;BYDAY=MO",
            exceptions=["2026-01-26"],
            project_id=proj.id,
        )
    )
    conv = await s1.create_conversation(
        ConversationRecord(
            id="c01",
            title="Weekly routine",
            project_id=proj.id,
            scope={"group": "Work", "project": "Alpha"},
            messages=[
                MessageRecord(id="m1", conversation_id="c01", role=ActorType.USER, content="Plan my week")
            ],
        )
    )
    wf = await s1.create_workflow(WorkflowRecord(id="wf-1", name="Friday brief", project_id=proj.id))
    mem = await s1.create_memory(MemoryEntryRecord(id="mem-1", key="meeting_pref", content="No Friday meetings after 3pm"))
    await db1.dispose()

    # Reopen from disk in a fresh engine (simulates restart / recovery)
    db2 = Database(db_path)
    s2 = DataStore(db2)
    try:
        assert (await s2.get_note(note.id)).content == "Orion = warehouse"
        assert (await s2.get_task(task.id)).priority == Priority.HIGH
        assert (await s2.get_event(evt.id)).exceptions == ["2026-01-26"]
        loaded_conv = await s2.get_conversation(conv.id)
        assert loaded_conv is not None and len(loaded_conv.messages) == 1
        assert (await s2.get_workflow(wf.id)).name == "Friday brief"
        assert (await s2.get_memory(mem.id)).key == "meeting_pref"
    finally:
        await db2.dispose()


async def test_version_number_optimistic_concurrency(store) -> None:
    s, _ = store
    note = await s.create_note(NoteRecord(id="n_conc", title="Draft", content="v1 text"))
    assert note.version == 1

    # Simulate two concurrent writers both reading version 1
    async def writer(text_val: str):
        return await s.update_note("n_conc", {"content": text_val}, expected_version=1)

    results = await asyncio.gather(writer("writer A"), writer("writer B"), return_exceptions=True)
    successes = [r for r in results if isinstance(r, NoteRecord)]
    conflicts = [r for r in results if isinstance(r, VersionConflictError)]

    assert len(successes) == 1
    assert len(conflicts) == 1
    assert successes[0].version == 2
    assert conflicts[0].expected_version == 1
    assert conflicts[0].actual_version == 2
    assert conflicts[0].current_snapshot["content"] == successes[0].content


async def test_revision_history_and_restore_creates_new_version(store) -> None:
    s, _ = store
    note = await s.create_note(NoteRecord(id="n_hist", title="Routine", content="Original body"))
    v2 = await s.update_note("n_hist", {"content": "Rewritten body"}, expected_version=note.version)
    assert v2.version == 2

    revs = await s.list_revisions("note", "n_hist")
    assert [r.version for r in revs] == [1, 2]
    assert revs[1].changed_fields == ["content"]

    restored = await s.restore_revision("note", "n_hist", target_version=1, expected_version=2)
    assert restored.version == 3
    assert restored.content == "Original body"

    revs_after = await s.list_revisions("note", "n_hist")
    assert [r.operation for r in revs_after] == ["create", "update", "restore"]


async def test_fts5_search_across_notes_tasks_messages_and_soft_delete(store) -> None:
    s, _ = store
    note = await s.create_note(NoteRecord(id="n_fts", title="Beacon metrics", content="Use forecast error instead of MAPE"))
    await s.create_task(TaskRecord(id="t_fts", title="Helio forecast check", description="Prepare Beacon extract"))
    conv = await s.create_conversation(
        ConversationRecord(id="c_fts", title="Helio chat")
    )
    await s.add_message(
        MessageRecord(id="m_fts", conversation_id=conv.id, role=ActorType.USER, content="Send forecast summary to Anita")
    )
    # Also test Unicode / Devanagari indexing and safe punctuation query
    await s.create_note(NoteRecord(id="n_unicode", title="केरल यात्रा", content="Alleppey houseboat!!"))

    hits = await s.search("forecast")
    hit_types = {h.entity_type for h in hits}
    assert hit_types == {"note", "task", "message"}

    # Special punctuation query must not crash FTS5
    punct_hits = await s.search("houseboat!!")
    assert len(punct_hits) == 1 and punct_hits[0].entity_id == "n_unicode"

    # Soft-deleting hides item from FTS5; restoring brings it back
    deleted = await s.delete_note(note.id, expected_version=1)
    assert deleted.deleted_at is not None
    assert await s.get_note(note.id) is None
    assert all(h.entity_id != note.id for h in await s.search("MAPE"))

    restored = await s.restore_note(note.id, expected_version=deleted.version)
    assert restored.deleted_at is None
    assert any(h.entity_id == note.id for h in await s.search("MAPE"))


async def test_soft_delete_30_day_retention_and_fk_rules(store) -> None:
    s, _ = store
    now = datetime(2026, 3, 27, 12, 0, tzinfo=timezone.utc)
    old_deleted_at = now - timedelta(days=35)
    recent_deleted_at = now - timedelta(days=10)

    assert "30 days" in s.explain_retention_policy()

    # Project with linked note & task -> purging project sets project_id=NULL (keeps items!)
    proj = await s.create_project(ProjectRecord(id="p_old", name="Old Project"))
    linked_note = await s.create_note(NoteRecord(id="n_keep", title="Keep me", content="important", project_id=proj.id))
    linked_task = await s.create_task(TaskRecord(id="t_keep", title="Keep task", project_id=proj.id))
    await s.delete_project(proj.id, expected_version=1, deleted_at=old_deleted_at)

    # Conversation with message -> purging conversation CASCADES to message + cleans FTS
    old_conv = await s.create_conversation(
        ConversationRecord(
            id="c_old",
            title="Old chat",
            messages=[MessageRecord(id="m_old", conversation_id="c_old", role=ActorType.USER, content="ephemeralword")],
        )
    )
    await s.delete_conversation(old_conv.id, expected_version=1, deleted_at=old_deleted_at)

    # Recently deleted note (10 days ago) must NOT be purged yet
    recent_note = await s.create_note(NoteRecord(id="n_recent", title="Recent trash", content="still recoverable"))
    await s.delete_note(recent_note.id, expected_version=1, deleted_at=recent_deleted_at)

    preview = await s.preview_expiring(now=now, within_days=7)
    assert any(item["id"] == "p_old" and item["expired"] for item in preview["project"])
    assert any(item["id"] == "c_old" and item["expired"] for item in preview["conversation"])
    assert "note" not in preview

    purged = await s.purge_expired(now=now)
    assert purged["project"] == 1
    assert purged["conversation"] == 1
    assert "note" not in purged

    # Project is permanently gone, linked note & task survive with project_id=None
    assert await s.get_project(proj.id, include_deleted=True) is None
    assert (await s.get_note(linked_note.id)).project_id is None
    assert (await s.get_task(linked_task.id)).project_id is None

    # Conversation & message are gone, FTS clean, recent trash still restorable
    assert await s.get_conversation(old_conv.id, include_deleted=True) is None
    assert await s.search("ephemeralword") == []
    assert await s.get_note(recent_note.id, include_deleted=True) is not None


def test_m2_seed_loaders_match_sample_schemas(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "notes.json").write_text(
        json.dumps(
            {
                "owner": "Meera Iyer",
                "notes": [
                    {
                        "id": "nt-001",
                        "title": "Meetings - how I like my week",
                        "body": "Mornings for meetings, afternoons for deep work.",
                        "tags": ["routine", "calendar"],
                        "created_at": "2026-01-14T10:05:00+05:30",
                        "updated_at": "2026-01-14T10:05:00+05:30",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "tasks.json").write_text(
        json.dumps(
            {
                "owner": "Meera Iyer",
                "tasks": [
                    {
                        "id": "tk-001",
                        "title": "Weekly summary to Anita",
                        "description": "Email, one screen, no jargon. Friday by 4pm.",
                        "status": "open",
                        "priority": "high",
                        "due": "2026-03-06T16:00:00+05:30",
                        "tags": ["beacon", "helio"],
                        "project": "Beacon",
                        "recurrence": "FREQ=WEEKLY;BYDAY=FR",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "tasks" / "old-todo-export.csv").write_text(
        "\n".join(
            [
                "Task,Due,Done,List,Notes",
                "Send Karan tracker,27/02/2026,,Work,",
                "Charter v2 sign off,25/02/2026,x,Work,",
                "Retest sugar (July),Jul 2026,,Health,",
            ]
        ),
        encoding="utf-8",
    )

    (tmp_path / "calendar").mkdir()
    (tmp_path / "calendar" / "events.json").write_text(
        json.dumps(
            {
                "owner": "Meera Iyer",
                "default_timezone": "Asia/Kolkata",
                "events": [
                    {
                        "id": "ev-001",
                        "title": "Team standup",
                        "start": "2026-01-05T10:15:00",
                        "end": "2026-01-05T10:30:00",
                        "timezone": "Asia/Kolkata",
                        "location": "Room 4B / video",
                        "attendees": ["priya.raman@lumora.example"],
                        "recurrence": {"rrule": "FREQ=WEEKLY;BYDAY=MO", "exdates": ["2026-01-26"]},
                        "notes": "No standup on 26 Jan (public holiday).",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / "conversations").mkdir()
    (tmp_path / "conversations" / "c10-alpha-working-session.json").write_text(
        json.dumps(
            {
                "id": "c10",
                "started_at": "2026-02-19T10:10:00+05:30",
                "scope": {"group": "Work", "project": "Alpha"},
                "incognito": False,
                "learning_paused": False,
                "messages": [
                    {"role": "user", "content": "Steering committee outcomes", "ts": "2026-02-19T10:10:00+05:30"},
                    {"role": "assistant", "content": "Ready.", "ts": "2026-02-19T10:11:00+05:30"},
                ],
            }
        ),
        encoding="utf-8",
    )

    notes = load_notes(tmp_path)
    assert len(notes) == 1 and "Mornings for meetings" in notes[0].content

    tasks = load_tasks(tmp_path)
    assert len(tasks) == 1 and tasks[0].recurrence_rule == "FREQ=WEEKLY;BYDAY=FR"

    legacy = load_old_todo_csv(tmp_path)
    assert len(legacy) == 3
    assert legacy[1].status == TaskStatus.DONE
    assert legacy[2].extra["raw_due"] == "Jul 2026"

    events = load_events(tmp_path)
    assert len(events) == 1 and events[0].exceptions == ["2026-01-26"]
    assert events[0].attendees == ["priya.raman@lumora.example"]

    convs = load_conversations(tmp_path)
    assert len(convs) == 1 and convs[0].scope["project"] == "Alpha"
    assert len(convs[0].messages) == 2
