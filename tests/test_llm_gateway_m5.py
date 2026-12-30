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
    empty_env_file = tmp_path / "no.env"
    both = load_settings(
        overrides={"data_dir": str(tmp_path / "d1")},
        dotenv_path=empty_env_file,
        env={"PORTKEY_API_KEY": FAKE_PORTKEY, "ANTHROPIC_API_KEY": FAKE_ANTHROPIC},
    )
    assert resolve_llm_auth_mode(both) == "portkey"

    only_ant = load_settings(
        overrides={"data_dir": str(tmp_path / "d2")},
        dotenv_path=empty_env_file,
        env={"ANTHROPIC_API_KEY": FAKE_ANTHROPIC},
    )
    assert resolve_llm_auth_mode(only_ant) == "anthropic"

    neither = load_settings(
        overrides={"data_dir": str(tmp_path / "d3")},
        dotenv_path=empty_env_file,
        env={},
    )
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


async def test_openai_sdk_provider_url_headers_and_tool_parsing(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from langchain_core.messages import HumanMessage
    from assistant.llm.providers import (
        OpenAISDKChatModel,
        _normalize_openai_base_url,
        build_chat_model,
        safe_provider_status,
    )

    assert _normalize_openai_base_url("https://api.portkey.ai") == "https://api.portkey.ai/v1"
    assert _normalize_openai_base_url("https://api.portkey.ai/v1/") == "https://api.portkey.ai/v1"
    assert (
        _normalize_openai_base_url("https://aicp.us.deloitte.com/v1")
        == "https://aicp.us.deloitte.com/v1"
    )
    assert (
        _normalize_openai_base_url("https://gw.example/v1/chat/completions")
        == "https://gw.example/v1"
    )

    s = load_settings(
        overrides={"data_dir": str(tmp_path / "pk")},
        dotenv_path=tmp_path / "no.env",
        env={
            "PORTKEY_API_KEY": f"  {FAKE_PORTKEY}  ",
            "PORTKEY_BASE_URL": "https://aicp.us.deloitte.com/v1",
            "PORTKEY_VIRTUAL_KEY": "vk-test-123",
            "PORTKEY_PROVIDER": "anthropic",
        },
    )
    client = build_chat_model(s, model_id="@anthropic/claude-sonnet-5")
    assert isinstance(client, OpenAISDKChatModel)
    assert client.api_key == FAKE_PORTKEY
    assert client.base_url == "https://aicp.us.deloitte.com/v1"
    assert client.default_headers["x-portkey-api-key"] == FAKE_PORTKEY
    assert client.default_headers["x-portkey-virtual-key"] == "vk-test-123"
    assert client.default_headers["x-portkey-provider"] == "anthropic"

    # Fallback mode (only ANTHROPIC_API_KEY) also uses OpenAISDKChatModel
    s_alt = load_settings(
        overrides={"data_dir": str(tmp_path / "alt")},
        dotenv_path=tmp_path / "no.env",
        env={
            "ANTHROPIC_API_KEY": FAKE_ANTHROPIC,
            "ANTHROPIC_BASE_URL": "https://aicp.us.deloitte.com/v1",
        },
    )
    alt_client = build_chat_model(s_alt, model_id="@anthropic/claude-sonnet-5")
    assert isinstance(alt_client, OpenAISDKChatModel)
    assert alt_client.api_key == FAKE_ANTHROPIC
    assert alt_client.base_url == "https://aicp.us.deloitte.com/v1"

    status = safe_provider_status(s)
    assert status["protocol"] == "openai_sdk"
    assert status["portkey_virtual_key_configured"] is True
    assert "vk-test-123" not in json.dumps(status)

    captured: dict[str, Any] = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                model="@anthropic/claude-sonnet-5",
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            tool_calls=[
                                SimpleNamespace(
                                    id="tc_1",
                                    function=SimpleNamespace(
                                        name="get_tasks",
                                        arguments='{"status": "open"}',
                                    ),
                                )
                            ],
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150),
            )

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    msg = await client.ainvoke([HumanMessage(content="List open tasks")])
    assert captured["model"] == "@anthropic/claude-sonnet-5"
    assert captured["messages"] == [{"role": "user", "content": "List open tasks"}]
    assert "temperature" not in captured
    assert msg.tool_calls == [
        {"id": "tc_1", "name": "get_tasks", "args": {"status": "open"}, "type": "tool_call"}
    ]
    assert msg.usage_metadata == {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}

    # If a caller explicitly passes temperature and the model rejects it as deprecated, retry without it
    attempts: list[dict[str, Any]] = []

    class _RejectTempCompletions:
        async def create(self, **kwargs):
            attempts.append(dict(kwargs))
            if "temperature" in kwargs:
                raise ValueError("Error code: 400 - `temperature` is deprecated for this model.")
            return SimpleNamespace(
                model="@anthropic/claude-haiku-5-5",
                choices=[SimpleNamespace(message=SimpleNamespace(content="Hello!", tool_calls=[]))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    temp_client = OpenAISDKChatModel(
        model="@anthropic/claude-haiku-5-5",
        api_key=FAKE_PORTKEY,
        temperature=0.2,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_RejectTempCompletions())),
    )
    reply = await temp_client.ainvoke([HumanMessage(content="Hi")])
    assert reply.content == "Hello!"
    assert "temperature" in attempts[0] and "temperature" not in attempts[1]
