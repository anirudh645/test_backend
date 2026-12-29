"""M3 tests: sandbox boundaries, DST recurrence & clashes, idempotency, auth, limits, hooks, settings API, and request observability."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from assistant.api import AppContainer, create_app
from assistant.config import SettingsManager, load_settings
from assistant.db import Database
from assistant.db.migrate import upgrade_db
from assistant.domain import EventRecord
from assistant.observability import configure_observer, reset_observer
from assistant.services import (
    AccessDeniedError,
    FileService,
    HookService,
    HookValidationError,
    WorkspaceSandbox,
    expand_event_occurrences,
)

TEST_TOKEN = "local-test-token-abc123"


@pytest.fixture
async def api_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    workspace = tmp_path / "files" / "workspace"
    forbidden_sibling = tmp_path / "files" / "workspace-old"
    forbidden_accountant = tmp_path / "files" / "accountant"
    workspace.mkdir(parents=True)
    forbidden_sibling.mkdir(parents=True)
    forbidden_accountant.mkdir(parents=True)
    (forbidden_sibling / "secret.txt").write_text("old secret", encoding="utf-8")
    (forbidden_accountant / "bank.txt").write_text("bank data", encoding="utf-8")

    settings = load_settings(
        overrides={
            "data_dir": str(data_dir),
            "workspace_roots": [str(workspace)],
        },
        env={"ASSISTANT_API_TOKEN": TEST_TOKEN},
    )
    observer = configure_observer(settings)
    db_path = settings.paths.db_dir / "assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    manager = SettingsManager(settings, env={"ASSISTANT_API_TOKEN": TEST_TOKEN})

    # In-memory mock transport for localhost webhook testing (zero network)
    delivered_requests: list[dict] = []

    async def _mock_handler(request: httpx.Request) -> httpx.Response:
        import json

        delivered_requests.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(200, json={"ok": True})

    hooks = HookService(db, transport=httpx.MockTransport(_mock_handler))
    container = AppContainer.build(manager, db, hooks=hooks)
    app = create_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield {
            "client": client,
            "workspace": workspace,
            "forbidden_sibling": forbidden_sibling,
            "forbidden_accountant": forbidden_accountant,
            "container": container,
            "observer": observer,
            "delivered": delivered_requests,
        }

    await db.dispose()
    reset_observer()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


def test_sandbox_blocks_traversal_prefix_collision_and_handles_unicode(tmp_path: Path) -> None:
    ws = tmp_path / "files" / "workspace"
    ws_old = tmp_path / "files" / "workspace-old"
    ws.mkdir(parents=True)
    ws_old.mkdir(parents=True)
    (ws_old / "old.txt").write_text("nope", encoding="utf-8")

    sandbox = WorkspaceSandbox([ws])
    files = FileService(sandbox)

    # Allowed Unicode / accents / spaces / deep path
    files.write_text("trip/café-reservation.txt", "Table for 2")
    files.write_text("trip/केरल सूची.txt", "Houseboat")
    deep_rel = "projects/alpha/2026/03/week-2/notes/review notes (Mar).txt"
    files.write_text(deep_rel, "Alpha notes")
    assert files.read_text("trip/केरल सूची.txt") == "Houseboat"
    assert len(files.list_dir("trip")) == 2

    # Forbidden: traversal & prefix-collision sibling
    for bad_path in (
        "../workspace-old/old.txt",
        str(ws_old / "old.txt"),
        str(tmp_path / "files" / "workspace-old" / "nonexistent.txt"),
    ):
        with pytest.raises(AccessDeniedError) as exc_info:
            files.read_text(bad_path)
        # Must not leak whether file exists
        assert "nonexistent" not in str(exc_info.value)
        assert "old.txt" not in str(exc_info.value)


def test_recurring_event_dst_transition_and_exdate() -> None:
    # Matches partner-calendar-export.ics: US DST springs forward Sun 2026-03-08
    evt = EventRecord(
        id="vd-weekly-0001",
        title="Veridian + Lumora weekly check-in",
        start_at=datetime.fromisoformat("2026-03-02T10:00:00-05:00"),
        end_at=datetime.fromisoformat("2026-03-02T10:30:00-05:00"),
        timezone="America/New_York",
        recurrence_rule="FREQ=WEEKLY;BYDAY=MO;COUNT=8",
        exceptions=["2026-03-16"],
    )
    occs = expand_event_occurrences(
        evt,
        datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 3, 31, 23, 59, tzinfo=timezone.utc),
    )
    # 2026-03-02 (EST=15:00Z), 2026-03-09 (EDT=14:00Z), 2026-03-16 excluded, 2026-03-23 (EDT=14:00Z), 2026-03-30 (EDT=14:00Z)
    assert len(occs) == 4
    assert occs[0].start_at.isoformat() == "2026-03-02T15:00:00+00:00"
    assert occs[1].start_at.isoformat() == "2026-03-09T14:00:00+00:00"
    assert all("2026-03-16" not in o.start_local for o in occs)
    assert occs[2].start_at.isoformat() == "2026-03-23T14:00:00+00:00"


async def test_auth_observability_and_version_headers(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]
    obs = api_env["observer"]

    # Health is public
    h = await client.get("/health")
    assert h.status_code == 200
    assert h.headers["X-API-Version"] == "1"
    run_id = h.headers["X-Run-ID"]
    assert len(obs.read_run(run_id)) == 1

    # Protected route rejects missing or wrong token
    no_auth = await client.get("/api/v1/notes")
    assert no_auth.status_code == 401
    assert no_auth.json()["error"]["code"] == "unauthorized"

    bad_auth = await client.get("/api/v1/notes", headers={"X-API-Token": "wrong"})
    assert bad_auth.status_code == 401


async def test_idempotency_and_version_conflict_over_api(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]
    headers = {**_auth(), "Idempotency-Key": "import-note-001"}

    r1 = await client.post("/api/v1/notes", json={"title": "Charter", "content": "v1"}, headers=headers)
    assert r1.status_code == 201
    note_id = r1.json()["id"]

    # Exact retry returns cached response without duplicating
    r2 = await client.post("/api/v1/notes", json={"title": "Charter", "content": "v1"}, headers=headers)
    assert r2.status_code == 201
    assert r2.headers["X-Idempotent-Replay"] == "true"
    assert r2.json()["id"] == note_id
    assert len((await client.get("/api/v1/notes", headers=_auth())).json()) == 1

    # Same key with different payload -> 409
    r_bad = await client.post("/api/v1/notes", json={"title": "Different", "content": "x"}, headers=headers)
    assert r_bad.status_code == 409
    assert r_bad.json()["error"]["code"] == "idempotency_conflict"

    # Update to v2, then try stale update with expected_version=1 -> 409
    upd = await client.patch(
        f"/api/v1/notes/{note_id}",
        json={"expected_version": 1, "content": "v2"},
        headers=_auth(),
    )
    assert upd.status_code == 200 and upd.json()["version"] == 2

    stale = await client.patch(
        f"/api/v1/notes/{note_id}",
        json={"expected_version": 1, "content": "stale overwrite"},
        headers=_auth(),
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"
    assert stale.json()["error"]["details"]["actual_version"] == 2


async def test_settings_hot_reload_api_and_limits(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]

    # Secret must be redacted in GET settings
    s = await client.get("/api/v1/settings", headers=_auth())
    assert s.status_code == 200
    assert s.json()["settings"]["api_token"] == "[REDACTED]"

    # Restart-required field blocked
    blocked = await client.patch(
        "/api/v1/settings",
        json={"changes": {"api_port": 9999}},
        headers=_auth(),
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "restart_required"

    # Hot-reload tone live
    patched = await client.patch(
        "/api/v1/settings",
        json={"changes": {"tone": "neutral"}},
        headers=_auth(),
    )
    assert patched.status_code == 200
    assert patched.json()["settings"]["tone"] == "neutral"

    # Undo works via API
    undone = await client.post("/api/v1/settings/undo", headers=_auth())
    assert undone.status_code == 200
    assert undone.json()["settings"]["tone"] == "friendly-professional"

    # Tight body size limit triggers 413
    await client.patch(
        "/api/v1/settings",
        json={"changes": {"max_request_size_bytes": 1024}},
        headers=_auth(),
    )
    big = await client.post(
        "/api/v1/notes",
        json={"title": "Big", "content": "x" * 2048},
        headers=_auth(),
    )
    assert big.status_code == 413
    assert big.json()["error"]["code"] == "payload_too_large"


async def test_rate_limit_returns_429_with_retry_after(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]
    await client.patch(
        "/api/v1/settings",
        json={"changes": {"rate_limit_per_minute": 2}},
        headers=_auth(),
    )
    r1 = await client.get("/api/v1/notes", headers=_auth())
    r2 = await client.get("/api/v1/notes", headers=_auth())
    assert r1.status_code == 200
    assert r2.status_code == 429
    assert "Retry-After" in r2.headers


async def test_calendar_agenda_conflicts_and_hooks(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]
    delivered = api_env["delivered"]

    # Reject non-local webhook URL
    bad_hook = await client.post(
        "/api/v1/hooks",
        json={"name": "External", "event_types": ["task.completed"], "target_url": "https://example.com/hook"},
        headers=_auth(),
    )
    assert bad_hook.status_code == 400

    # Register valid localhost hook
    good_hook = await client.post(
        "/api/v1/hooks",
        json={"name": "Local script", "event_types": ["task.completed"], "target_url": "http://127.0.0.1:9999/hook"},
        headers=_auth(),
    )
    assert good_hook.status_code == 201

    # Create task and mark complete -> triggers hook and logs delivery
    t = await client.post("/api/v1/tasks", json={"title": "Send summary"}, headers=_auth())
    tid = t.json()["id"]
    done = await client.patch(
        f"/api/v1/tasks/{tid}",
        json={"expected_version": 1, "status": "done"},
        headers=_auth(),
    )
    assert done.status_code == 200
    assert len(delivered) == 1
    assert delivered[0]["body"]["event_type"] == "task.completed"

    dlvs = await client.get("/api/v1/hooks/deliveries", headers=_auth())
    assert dlvs.status_code == 200 and dlvs.json()[0]["status"] == "delivered"

    # Calendar conflict across IST and UTC
    await client.post(
        "/api/v1/events",
        json={
            "title": "IST Call",
            "start_at": "2026-03-10T15:00:00+05:30",  # 09:30Z
            "end_at": "2026-03-10T16:00:00+05:30",    # 10:30Z
            "timezone": "Asia/Kolkata",
        },
        headers=_auth(),
    )
    await client.post(
        "/api/v1/events",
        json={
            "title": "UTC Sync",
            "start_at": "2026-03-10T10:00:00+00:00",
            "end_at": "2026-03-10T11:00:00+00:00",
            "timezone": "UTC",
        },
        headers=_auth(),
    )
    agenda = await client.get(
        "/api/v1/calendar/agenda",
        params={"start": "2026-03-10T00:00:00Z", "end": "2026-03-11T00:00:00Z"},
        headers=_auth(),
    )
    assert agenda.status_code == 200
    data = agenda.json()
    assert len(data["occurrences"]) == 2
    assert len(data["conflicts"]) == 1
    assert data["conflicts"][0]["overlap_start"] == "2026-03-10T10:00:00+00:00"
    assert data["conflicts"][0]["overlap_end"] == "2026-03-10T10:30:00+00:00"


async def test_files_api_blocks_forbidden_neighbour(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]
    w = await client.put(
        "/api/v1/files/content",
        json={"path": "drafts/beacon.md", "content": "Draft"},
        headers=_auth(),
    )
    assert w.status_code == 200

    blocked = await client.get(
        "/api/v1/files/content",
        params={"path": str(api_env["forbidden_accountant"] / "bank.txt")},
        headers=_auth(),
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "access_denied"


async def test_cors_allows_localhost_and_rejects_external(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]

    # Preflight from local Vite dev server works without Bearer token
    preflight = await client.options(
        "/api/v1/settings",
        headers={
            "Origin": "http://127.0.0.1:5173",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

    # Error response (401) still carries CORS header for local origin
    unauth = await client.get(
        "/api/v1/settings",
        headers={"Origin": "http://localhost:5173"},
    )
    assert unauth.status_code == 401
    assert unauth.headers.get("access-control-allow-origin") == "http://localhost:5173"

    # External origin does NOT receive Access-Control-Allow-Origin
    external = await client.get(
        "/health",
        headers={"Origin": "https://evil.example"},
    )
    assert external.status_code == 200
    assert "access-control-allow-origin" not in external.headers


async def test_settings_profiles_list_and_apply(api_env) -> None:
    client: httpx.AsyncClient = api_env["client"]

    listed = await client.get("/api/v1/settings/profiles", headers=_auth())
    assert listed.status_code == 200
    data = listed.json()
    assert data["active_profile"] == "default"
    ids = [p["id"] for p in data["profiles"]]
    assert "default" in ids and "executive" in ids

    applied = await client.post("/api/v1/settings/profiles/executive/apply", headers=_auth())
    assert applied.status_code == 200
    body = applied.json()
    assert body["active_profile"] == "executive"
    assert body["settings"]["active_profile"] == "executive"
    assert body["settings"]["tone"] == "direct"
    assert body["settings"]["verbosity"] == "brief"

    missing = await client.post("/api/v1/settings/profiles/does_not_exist/apply", headers=_auth())
    assert missing.status_code == 404
