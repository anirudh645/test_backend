"""M6 offline tests: incremental indexing, sandbox isolation, duplicate/misc handling, hybrid RRF retrieval, sensitivity filtering, contradiction detection, crash recovery, retrieval eval tracking, Document QA & Tabular assistants."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from langchain_core.messages import AIMessage

from assistant.api import AppContainer, create_app
from assistant.config import SettingsManager, load_settings
from assistant.db import Database
from assistant.db.migrate import upgrade_db
from assistant.observability import configure_observer, reset_observer
from assistant.rag import DeterministicHashEmbedder

TEST_TOKEN = "m6-test-token-001"


class _FakeModel:
    def bind_tools(self, _tools):
        return self

    async def ainvoke(self, messages):
        return AIMessage(
            content="Based on the sources provided, both policy figures are noted explicitly.",
            usage_metadata={"input_tokens": 120, "output_tokens": 20, "total_tokens": 140},
        )


@pytest.fixture
async def m6_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    workspace = tmp_path / "docs"
    forbidden = tmp_path / "accountant"
    workspace.mkdir(parents=True)
    forbidden.mkdir(parents=True)
    (forbidden / "tax-summary.txt").write_text("SECRET TAX 9999999", encoding="utf-8")

    # Realistic seed-like docs
    (workspace / "leave-policy-2025.txt").write_text(
        "Lumora leave policy: annual leave carryover limit is 10 days.", encoding="utf-8"
    )
    (workspace / "leave-policy-2026.txt").write_text(
        "Lumora leave policy: annual leave carryover limit is 15 days.", encoding="utf-8"
    )
    (workspace / "alpha-status.md").write_text(
        "Project Alpha warehouse Orion is 62% complete with 14 of 23 sources migrated.",
        encoding="utf-8",
    )
    # Exact duplicate copy
    (workspace / "alpha-status-copy.md").write_text(
        "Project Alpha warehouse Orion is 62% complete with 14 of 23 sources migrated.",
        encoding="utf-8",
    )
    # Misc awkward files
    (workspace / "empty.txt").write_bytes(b"")
    (workspace / "broken-report.pdf").write_bytes(b"CORRUPT")
    (workspace / "unsupported-data.xyz").write_text("mystery", encoding="utf-8")
    # Tabular Beacon sample matching screenshot schema
    (workspace / "beacon-sales-data-sample.csv").write_text(
        "\n".join(
            [
                "week_start,sku,units,revenue_inr",
                "2026-01-05,HF-RICE-5KG,518,217560",
                "2026-01-12,HF-RICE-5KG,523,219660",
                "2026-01-05,HF-OIL-1L,745,137825",
            ]
        ),
        encoding="utf-8",
    )

    settings = load_settings(
        overrides={"data_dir": str(data_dir), "workspace_roots": [str(workspace)]},
        env={"ASSISTANT_API_TOKEN": TEST_TOKEN, "ANTHROPIC_API_KEY": "sk-ant-fake"},
    )
    configure_observer(settings)
    db_path = settings.paths.db_dir / "assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    manager = SettingsManager(settings, env={"ASSISTANT_API_TOKEN": TEST_TOKEN, "ANTHROPIC_API_KEY": "sk-ant-fake"})
    container = AppContainer.build(
        manager,
        db,
        model_factory=lambda _s, _m: _FakeModel(),
        embedder=DeterministicHashEmbedder(dim=64),
    )
    await container.llm_repo.seed_default_models()
    app = create_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield {
            "client": client,
            "container": container,
            "workspace": workspace,
            "forbidden": forbidden,
        }
    await db.dispose()
    reset_observer()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


async def test_incremental_indexing_sandbox_and_duplicates(m6_env) -> None:
    client: httpx.AsyncClient = m6_env["client"]
    ws: Path = m6_env["workspace"]
    forbidden: Path = m6_env["forbidden"]

    # Forbidden folder is rejected cleanly by sandbox
    bad = await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": str(forbidden)},
        headers=_auth(),
    )
    assert bad.status_code == 403

    # Non-existent folder inside sandbox fails loudly instead of returning 200 with 0 indexed
    missing = await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": "does-not-exist"},
        headers=_auth(),
    )
    assert missing.status_code == 404

    # Single file path fails loudly instead of silently indexing 0 files
    single_file = await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": "empty.txt"},
        headers=_auth(),
    )
    assert single_file.status_code == 400

    # Background mode returns 202 immediately and completes in a worker job with progress
    bg = await client.post(
        "/api/v1/knowledge/index?background=true",
        json={"folder_path": ".", "group_name": "Work", "project_name": "Alpha"},
        headers=_auth(),
    )
    assert bg.status_code == 202
    job_id = bg.json()["id"]
    assert bg.json()["job_type"] == "knowledge_index"
    # API stays responsive while background job executes
    health = await client.get("/health")
    assert health.status_code == 200
    import asyncio
    final_job = None
    for _ in range(50):
        poll = await client.get(f"/api/v1/jobs/{job_id}", headers=_auth())
        assert poll.status_code == 200
        final_job = poll.json()
        if final_job["status"] in {"completed", "dead_letter", "cancelled"}:
            break
        await asyncio.sleep(0.05)
    assert final_job is not None
    assert final_job["status"] == "completed"
    assert final_job["progress"] == 1.0
    assert final_job["result"]["indexed"] == 5

    # Background recover also returns 202 and completes
    bg_rec = await client.post("/api/v1/knowledge/recover?background=true", headers=_auth())
    assert bg_rec.status_code == 202
    rec_job_id = bg_rec.json()["id"]
    rec_final = None
    for _ in range(50):
        poll = await client.get(f"/api/v1/jobs/{rec_job_id}", headers=_auth())
        rec_final = poll.json()
        if rec_final["status"] in {"completed", "dead_letter", "cancelled"}:
            break
        await asyncio.sleep(0.05)
    assert rec_final is not None
    assert rec_final["status"] == "completed"
    assert rec_final["result"]["vector_chunks"] == rec_final["result"]["fts_chunks"] > 0

    # Sync second run skips all unchanged files
    r2 = await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": ".", "group_name": "Work"},
        headers=_auth(),
    )
    assert r2.json()["indexed"] == 0
    assert r2.json()["unchanged"] == 5

    # Deleting a file removes it from index
    (ws / "alpha-status-copy.md").unlink()
    r3 = await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": ".", "group_name": "Work"},
        headers=_auth(),
    )
    assert r3.json()["deleted"] == 1


async def test_hybrid_rrf_contradictions_recovery_eval_and_agents(m6_env) -> None:
    client: httpx.AsyncClient = m6_env["client"]
    c: AppContainer = m6_env["container"]

    await client.post(
        "/api/v1/knowledge/index",
        json={"folder_path": ".", "group_name": "Work", "sensitivity": "internal"},
        headers=_auth(),
    )

    # Hybrid retrieve returns rank explanation & detects contradiction between 2025 (10 days) and 2026 (15 days)
    qa = await client.post(
        "/api/v1/knowledge/ask",
        json={"question": "What is the annual leave carryover limit?"},
        headers=_auth(),
    )
    assert qa.status_code == 200
    qa_data = qa.json()
    assert qa_data["grounded"] is True
    assert "RRF" in qa_data["sources"][0]["explanation"]
    assert len(qa_data["contradictions"]) >= 1

    # Access boundary filter: asking with max_sensitivity='public' returns no internal docs!
    blocked_qa = await client.post(
        "/api/v1/knowledge/ask",
        json={"question": "leave carryover limit", "max_sensitivity": "public"},
        headers=_auth(),
    )
    assert blocked_qa.json()["grounded"] is False
    assert blocked_qa.json()["sources"] == []

    # Crash recovery: wipe Chroma vector store, verify recover rebuilds both FTS5 and vectors
    c.vector_store.reset_collection()
    assert c.vector_store.count() == 0
    rec = await client.post("/api/v1/knowledge/recover", headers=_auth())
    assert rec.status_code == 200
    assert rec.json()["vector_chunks"] == rec.json()["fts_chunks"] > 0

    # Retrieval evaluation tracking
    ev = await client.post(
        "/api/v1/knowledge/eval",
        json={
            "label": "baseline_v1",
            "questions": [
                {"question": "Orion sources migrated", "expected_sources": ["alpha-status.md"]},
                {"question": "leave carryover limit", "expected_sources": ["leave-policy-2026.txt"]},
            ],
        },
        headers=_auth(),
    )
    assert ev.status_code == 200
    assert ev.json()["hit_rate"] == 1.0
    assert ev.json()["mrr"] >= 0.5  # Ties with exact copy / 2025 policy version put expected doc at rank 1 or 2

    # Deterministic tabular assistant on Beacon sales sample
    tab = await client.post(
        "/api/v1/knowledge/tabular",
        json={
            "path": "beacon-sales-data-sample.csv",
            "value_column": "units",
            "group_by": "sku",
        },
        headers=_auth(),
    )
    assert tab.status_code == 200
    groups = tab.json()["groups"]
    assert groups["HF-RICE-5KG"]["sum"] == 1041.0
    assert groups["HF-OIL-1L"]["count"] == 1
