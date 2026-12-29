"""M5 offline tests: Portkey/Anthropic auth selection, gateway retry & fallback, exhausted error, model switch checks/warnings, cost totals, key secrecy, and first assistants."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage

from assistant.api import AppContainer, create_app
from assistant.config import SettingsManager, load_settings
from assistant.db import Database
from assistant.db.migrate import upgrade_db
from assistant.llm import (
    AllFallbacksExhaustedError,
    MissingAPIKeyError,
    ModelUnavailableError,
    calculate_cost_usd,
    resolve_llm_auth_mode,
)
from assistant.observability import configure_observer, reset_observer

TEST_TOKEN = "m5-test-token-001"
FAKE_PORTKEY = "pk-SUPER-SECRET-VALUE-99999"
FAKE_ANTHROPIC = "sk-ant-SUPER-SECRET-88888"


class _FakeModel:
    """Offline fake LangChain chat model returning scripted responses or errors."""

    def __init__(self, handler) -> None:
        self._handler = handler

    def bind_tools(self, _tools):
        return self

    async def ainvoke(self, messages):
        return await self._handler(messages)


@pytest.fixture
async def m5_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    settings = load_settings(
        overrides={
            "data_dir": str(data_dir),
            "workspace_roots": [str(workspace)],
            "fallback_models": ["claude-3-5-haiku-latest"],
            "llm_max_retries": 1,
            "llm_retry_backoff_seconds": 0.0,
        },
        env={
            "ASSISTANT_API_TOKEN": TEST_TOKEN,
            "PORTKEY_API_KEY": FAKE_PORTKEY,
            "ANTHROPIC_API_KEY": FAKE_ANTHROPIC,
        },
    )
    observer = configure_observer(settings)
    db_path = settings.paths.db_dir / "assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    manager = SettingsManager(
        settings,
        env={
            "ASSISTANT_API_TOKEN": TEST_TOKEN,
            "PORTKEY_API_KEY": FAKE_PORTKEY,
            "ANTHROPIC_API_KEY": FAKE_ANTHROPIC,
        },
    )

    behavior: dict[str, Any] = {}

    def factory(_s, model_id: str):
        async def _call(messages):
            fn = behavior.get(model_id)
            if fn is None:
                return AIMessage(
                    content=f"reply from {model_id}",
                    usage_metadata={"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500},
                )
            return await fn(messages)

        return _FakeModel(_call)

    vocab = [{"term": "Orion", "meaning": "new cloud data warehouse for Project Alpha"}]
    container = AppContainer.build(manager, db, model_factory=factory, vocabulary=vocab)
    await container.llm_repo.seed_default_models()
    app = create_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield {
            "client": client,
            "container": container,
            "behavior": behavior,
            "observer": observer,
        }
    await db.dispose()
    reset_observer()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


def test_portkey_preferred_over_anthropic_and_missing_key_raises(tmp_path: Path) -> None:
    both = load_settings(
        overrides={"data_dir": str(tmp_path / "d1")},
        env={"PORTKEY_API_KEY": FAKE_PORTKEY, "ANTHROPIC_API_KEY": FAKE_ANTHROPIC},
    )
    assert resolve_llm_auth_mode(both) == "portkey"

    only_ant = load_settings(
        overrides={"data_dir": str(tmp_path / "d2")},
        env={"ANTHROPIC_API_KEY": FAKE_ANTHROPIC},
    )
    assert resolve_llm_auth_mode(only_ant) == "anthropic"

    neither = load_settings(overrides={"data_dir": str(tmp_path / "d3")}, env={})
    with pytest.raises(MissingAPIKeyError, match="PORTKEY_API_KEY"):
        resolve_llm_auth_mode(neither)


async def test_retry_fallback_cost_calculation_and_secret_hygiene(m5_env) -> None:
    client: httpx.AsyncClient = m5_env["client"]
    behavior = m5_env["behavior"]
    obs = m5_env["observer"]

    # Primary fails twice with retryable 429; fallback Haiku succeeds
    primary_calls = 0

    async def fail_primary(_msgs):
        nonlocal primary_calls
        primary_calls += 1
        raise RuntimeError(f"429 rate limit exceeded (key={FAKE_PORTKEY})")

    behavior["claude-3-5-sonnet-latest"] = fail_primary

    with obs.run_context(run_id="run_m5_fb", label="fallback_test"):
        r = await client.post(
            "/api/v1/assistants/general/chat",
            json={"message": "Summarise Alpha status in 3 bullets."},
            headers=_auth(),
        )
    assert r.status_code == 200
    data = r.json()
    assert primary_calls == 2  # 1 initial + 1 retry
    assert data["is_fallback"] is True
    assert data["model_id"] == "claude-3-5-haiku-latest"
    # Haiku pricing: 1000 in @ $0.80/1M + 500 out @ $4.00/1M = $0.0008 + $0.002 = $0.0028
    assert data["cost_usd"] == calculate_cost_usd(1000, 500, 0.80, 4.00) == 0.0028

    # Usage log records failed attempts + successful fallback, with secret scrubbed!
    usage = (await client.get("/api/v1/llm/usage", headers=_auth())).json()
    assert len(usage) == 3
    assert FAKE_PORTKEY not in json.dumps(usage)
    assert FAKE_ANTHROPIC not in json.dumps(usage)

    summary = (await client.get("/api/v1/llm/usage/summary", headers=_auth())).json()
    assert summary["total_calls"] == 3
    assert summary["total_cost_usd"] == pytest.approx(0.0028)

    # Provider status & settings responses never leak keys
    status = (await client.get("/api/v1/llm/status", headers=_auth())).json()
    assert status["active_mode"] == "portkey"
    assert FAKE_PORTKEY not in json.dumps(status)
    assert FAKE_PORTKEY not in json.dumps(obs.read_run("run_m5_fb"))


async def test_all_fallbacks_exhausted_error_lists_attempts(m5_env) -> None:
    client: httpx.AsyncClient = m5_env["client"]
    behavior = m5_env["behavior"]

    async def always_timeout(_msgs):
        raise TimeoutError("upstream timeout")

    behavior["claude-3-5-sonnet-latest"] = always_timeout
    behavior["claude-3-5-haiku-latest"] = always_timeout

    r = await client.post(
        "/api/v1/assistants/general/chat",
        json={"message": "hello"},
        headers=_auth(),
    )
    assert r.status_code == 502
    err = r.json()["error"]
    assert err["code"] == "all_fallbacks_exhausted"
    tried = [a["model_id"] for a in err["details"]["attempts"]]
    assert "claude-3-5-sonnet-latest" in tried
    assert "claude-3-5-haiku-latest" in tried


async def test_default_model_switch_blocks_disabled_and_warns_expensive(m5_env) -> None:
    client: httpx.AsyncClient = m5_env["client"]

    # Register disabled model
    await client.post(
        "/api/v1/llm/models",
        json={"id": "disabled-model", "display_name": "Disabled", "enabled": False},
        headers=_auth(),
    )
    bad = await client.post(
        "/api/v1/llm/default-model",
        json={"model_id": "disabled-model"},
        headers=_auth(),
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "model_unavailable"

    # Switching from Sonnet (tier 2) to Opus (tier 3, 5x cost) succeeds WITH warnings
    ok = await client.post(
        "/api/v1/llm/default-model",
        json={"model_id": "claude-3-opus-latest"},
        headers=_auth(),
    )
    assert ok.status_code == 200
    warnings = ok.json()["warnings"]
    assert len(warnings) == 2
    assert any("more expensive" in w for w in warnings)
    assert any("capability tier" in w for w in warnings)


async def test_task_assistant_acts_through_task_service_tool(m5_env) -> None:
    client: httpx.AsyncClient = m5_env["client"]
    behavior = m5_env["behavior"]
    calls = 0

    async def tool_script(_msgs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_task_tool",
                        "args": {"title": "Email Anita Beacon summary", "priority": "high"},
                        "id": "call_1",
                    }
                ],
                usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
            )
        return AIMessage(
            content="Done — I added that high-priority task for you.",
            usage_metadata={"input_tokens": 60, "output_tokens": 15, "total_tokens": 75},
        )

    behavior["claude-3-5-sonnet-latest"] = tool_script
    r = await client.post(
        "/api/v1/assistants/task/chat",
        json={"message": "Add a high priority task to email Anita Beacon summary"},
        headers=_auth(),
    )
    assert r.status_code == 200
    assert len(r.json()["tool_calls_executed"]) == 1

    tasks = (await client.get("/api/v1/tasks", headers=_auth())).json()
    assert len(tasks) == 1
    assert tasks[0]["title"] == "Email Anita Beacon summary"
    assert tasks[0]["priority"] == "high"
