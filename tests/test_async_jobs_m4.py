"""M4 tests: job queue, concurrency, retries/dead-letter, missed-job policies, file inspector, resumable uploads, cache, SSE streaming, and ProgressHub."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from assistant.api import AppContainer, create_app
from assistant.config import SettingsManager, load_settings
from assistant.db import Database
from assistant.db.migrate import upgrade_db
from assistant.observability import configure_observer, reset_observer
from assistant.services import (
    JobContext,
    TTLCache,
    inspect_file,
)

TEST_TOKEN = "m4-test-token-xyz"


@pytest.fixture
async def m4_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    settings = load_settings(
        overrides={"data_dir": str(data_dir), "workspace_roots": [str(workspace)]},
        env={"ASSISTANT_API_TOKEN": TEST_TOKEN},
    )
    observer = configure_observer(settings)
    db_path = settings.paths.db_dir / "assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    manager = SettingsManager(settings, env={"ASSISTANT_API_TOKEN": TEST_TOKEN})
    container = AppContainer.build(manager, db, max_job_concurrency=2)
    app = create_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield {
            "client": client,
            "container": container,
            "observer": observer,
            "tmp": tmp_path,
        }
    await db.dispose()
    reset_observer()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


def test_file_inspector_catches_misc_seed_traps(tmp_path: Path) -> None:
    # 1. Empty text file
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert inspect_file(empty).detected_kind == "empty"
    assert inspect_file(empty).safe is False

    # 2. Unsupported extension (.xyz)
    unsupported = tmp_path / "unsupported-data.xyz"
    unsupported.write_text("some data", encoding="utf-8")
    assert inspect_file(unsupported).detected_kind == "unsupported"

    # 3. Broken PDF missing %PDF- header
    broken_pdf = tmp_path / "broken-report.pdf"
    broken_pdf.write_bytes(b"NOT A REAL PDF FILE")
    assert inspect_file(broken_pdf).detected_kind == "corrupt_pdf"

    # 4. Disguised Windows executable named report.pdf
    disguised = tmp_path / "report.pdf"
    disguised.write_bytes(b"MZ\x90\x00\x03\x00fake-exe")
    res = inspect_file(disguised)
    assert res.safe is False and res.detected_kind == "executable"

    # 5. Valid PNG returns safe with OCR warning
    png = tmp_path / "scanned-receipt.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    png_res = inspect_file(png)
    assert png_res.safe is True and png_res.warning is not None

    # 6. Valid UTF-8 markdown note (like quick-note-from-priya.md)
    md = tmp_path / "quick-note-from-priya.md"
    md.write_text("Meera - quick one.\nPaper-scan estimate: 6-8 weeks.", encoding="utf-8")
    assert inspect_file(md).safe is True


async def test_job_priority_concurrency_limit_and_observability(m4_env) -> None:
    c: AppContainer = m4_env["container"]
    obs = m4_env["observer"]
    active = 0
    peak = 0
    order: list[str] = []

    async def worker(payload: dict, ctx: JobContext):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append(payload["name"])
        await ctx.report_progress(0.5, f"halfway {payload['name']}")
        await asyncio.sleep(0.03)
        active -= 1
        return {"ok": payload["name"]}

    c.jobs.register_handler("demo", worker)
    with obs.run_context(run_id="run_m4_jobs", label="job_batch"):
        await c.jobs.enqueue("demo", {"name": "low"}, priority=10)
        await c.jobs.enqueue("demo", {"name": "high"}, priority=1)
        await c.jobs.enqueue("demo", {"name": "mid"}, priority=5)
        done = await c.jobs.run_due_once(limit=10)

    assert len(done) == 3
    assert all(j["status"] == "completed" for j in done)
    assert peak <= 2  # Semaphore enforced
    assert set(order[:2]) == {"high", "mid"}  # Higher priorities ran before low
    assert order[2] == "low"
    entries = obs.read_run("run_m4_jobs")
    assert len(entries) == 3


async def test_job_retries_dead_letter_manual_retry_and_pause(m4_env) -> None:
    c: AppContainer = m4_env["container"]
    attempts_seen = 0

    async def flaky(payload: dict, _ctx: JobContext):
        nonlocal attempts_seen
        attempts_seen += 1
        if payload.get("always_fail"):
            raise ValueError("persistent boom")
        return {"fixed": True}

    c.jobs.register_handler("flaky", flaky)
    job = await c.jobs.enqueue(
        "flaky", {"always_fail": True}, max_attempts=2, backoff_seconds=0.0
    )

    # Pause only flaky -> run_due_once skips it
    c.jobs.pause_queue("flaky")
    assert await c.jobs.run_due_once() == []
    c.jobs.resume_queue("flaky")

    r1 = await c.jobs.run_due_once()
    assert r1[0]["status"] == "retrying" and r1[0]["attempts"] == 1

    # Second attempt exceeds max_attempts -> dead_letter
    r2 = await c.jobs.run_due_once(now=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert r2[0]["status"] == "dead_letter"
    assert "ValueError: persistent boom" in r2[0]["last_error"]

    # Manual retry resets back to queued
    requeued = await c.jobs.retry_dead_letter(job["id"])
    assert requeued is not None and requeued["status"] == "queued" and requeued["attempts"] == 0


async def test_missed_job_policies_run_late_merge_drop(m4_env) -> None:
    c: AppContainer = m4_env["container"]
    start = datetime(2026, 3, 6, 8, 0, tzinfo=timezone.utc)
    now = datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc)  # Laptop woke up Monday

    await c.jobs_repo.create_schedule(
        name="Missed reminder",
        job_type="reminder",
        next_run_at=start,
        timezone="Asia/Kolkata",
        recurrence_rule="FREQ=DAILY",
        missed_policy="run_late",
    )
    await c.jobs_repo.create_schedule(
        name="Daily briefing",
        job_type="daily_briefing",
        next_run_at=start,
        timezone="Asia/Kolkata",
        recurrence_rule="FREQ=DAILY",
        missed_policy="merge",
    )
    await c.jobs_repo.create_schedule(
        name="Cache warm",
        job_type="cache_warm",
        next_run_at=start,
        timezone="Asia/Kolkata",
        recurrence_rule="FREQ=DAILY",
        missed_policy="drop",
    )

    outcomes = await c.jobs.reconcile_schedules(now=now)
    enqueued_types = [j["job_type"] for j in outcomes["enqueued"]]
    # Reminder (run_late) emits all 4 missed days; briefing (merge) emits 1; cache_warm drops all 4
    assert enqueued_types.count("reminder") == 4
    assert enqueued_types.count("daily_briefing") == 1
    assert all(j["missed"] is True for j in outcomes["enqueued"])
    assert len(outcomes["dropped"]) == 4
    assert "policy=drop" in outcomes["dropped"][0]["status_reason"]


async def test_resumable_upload_and_safety_rejection_over_api(m4_env) -> None:
    client: httpx.AsyncClient = m4_env["client"]
    content = b"Meera - quick one.\nPaper-scan estimate: 6-8 weeks.\n"
    sha = hashlib.sha256(content).hexdigest()
    mid = len(content) // 2

    # 1. Start upload, send first chunk, test wrong offset fails, resume second chunk, complete
    init = await client.post(
        "/api/v1/uploads",
        json={"filename": "quick-note-from-priya.md", "expected_size": len(content), "expected_sha256": sha},
        headers=_auth(),
    )
    assert init.status_code == 201
    uid = init.json()["id"]

    c1 = await client.put(
        f"/api/v1/uploads/{uid}/chunk",
        params={"offset": 0},
        content=content[:mid],
        headers={**_auth(), "Content-Type": "application/octet-stream"},
    )
    assert c1.status_code == 200 and c1.json()["received_bytes"] == mid

    bad_off = await client.put(
        f"/api/v1/uploads/{uid}/chunk",
        params={"offset": 0},
        content=b"bad",
        headers={**_auth(), "Content-Type": "application/octet-stream"},
    )
    assert bad_off.status_code == 400

    c2 = await client.put(
        f"/api/v1/uploads/{uid}/chunk",
        params={"offset": mid},
        content=content[mid:],
        headers={**_auth(), "Content-Type": "application/octet-stream"},
    )
    assert c2.status_code == 200

    done = await client.post(f"/api/v1/uploads/{uid}/complete", headers=_auth())
    assert done.status_code == 200 and done.json()["status"] == "completed"
    assert done.json()["inspection"]["safe"] is True

    # 2. Disguised executable upload is rejected during completion
    evil = b"MZ\x90\x00fake-binary-content"
    init2 = await client.post(
        "/api/v1/uploads",
        json={"filename": "innocent.pdf", "expected_size": len(evil)},
        headers=_auth(),
    )
    uid2 = init2.json()["id"]
    await client.put(
        f"/api/v1/uploads/{uid2}/chunk",
        params={"offset": 0},
        content=evil,
        headers={**_auth(), "Content-Type": "application/octet-stream"},
    )
    rej = await client.post(f"/api/v1/uploads/{uid2}/complete", headers=_auth())
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"
    assert rej.json()["inspection"]["detected_kind"] == "executable"

    # 3. Unsupported extension (.exe) is rejected immediately at start()
    blocked_ext = await client.post(
        "/api/v1/uploads",
        json={"filename": "setup.exe", "expected_size": 100},
        headers=_auth(),
    )
    assert blocked_ext.status_code == 400
    assert ".exe" in blocked_ext.json()["error"]["message"]


async def test_sse_streaming_and_progress_hub_and_cache(m4_env) -> None:
    client: httpx.AsyncClient = m4_env["client"]
    c: AppContainer = m4_env["container"]

    # SSE stream delivers tokens bit by bit
    resp = await client.get(
        "/api/v1/stream/text",
        params={"text": "one two three", "delay_ms": 0},
        headers=_auth(),
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert '"token": "one"' in resp.text
    assert '"token": " three"' in resp.text
    assert "[DONE]" in resp.text

    # Multiplexed ProgressHub subscriber receives events across channels
    q = c.progress.subscribe()
    await c.progress.publish(channel="job", item_id="j1", status="running", progress=0.4)
    await c.progress.publish(channel="upload", item_id="u1", status="completed", progress=1.0)
    ev1 = q.get_nowait()
    ev2 = q.get_nowait()
    c.progress.unsubscribe(q)
    assert (ev1["channel"], ev2["channel"]) == ("job", "upload")

    # TTL cache with tag invalidation never returns stale data
    cache = TTLCache(default_ttl_seconds=60.0)
    cache.set("agenda:today", ["meeting1"], tags=["calendar"])
    assert cache.get("agenda:today") == ["meeting1"]
    assert cache.invalidate_tag("calendar") == 1
    assert cache.get("agenda:today") is None
