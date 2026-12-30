"""Provider factory using the official OpenAI Python SDK (`AsyncOpenAI`) for every LLM call.

Supports any OpenAI-compatible gateway (e.g. Deloitte AICP / Portkey via `PORTKEY_API_KEY` +
`PORTKEY_BASE_URL`, or fallback `ANTHROPIC_API_KEY` + optional `ANTHROPIC_BASE_URL`).

API keys are read solely from Settings (sourced from .env / environment variables) and are
NEVER stored in the database, logged, or returned in any API response.
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from ..config import Settings


class MissingAPIKeyError(RuntimeError):
    """Raised clearly when neither PORTKEY_API_KEY nor ANTHROPIC_API_KEY is configured."""


def resolve_llm_auth_mode(settings: Settings) -> str:
    """Return 'portkey' if PORTKEY_API_KEY is set, 'anthropic' if ANTHROPIC_API_KEY is set, else raise."""
    if settings.portkey_api_key:
        return "portkey"
    if settings.anthropic_api_key:
        return "anthropic"
    raise MissingAPIKeyError(
        "No LLM API key is configured. Set PORTKEY_API_KEY (recommended for AICP/Portkey gateway) "
        "or ANTHROPIC_API_KEY in your .env file and restart."
    )


def _normalize_openai_base_url(raw_url: str) -> str:
    """Normalize a user-provided base URL for `OpenAI(base_url=...)` (ends with `/v1`)."""
    base = raw_url.strip().rstrip("/")
    if base.endswith("/v1/chat/completions"):
        return base[: -len("/chat/completions")]
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")].rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def _to_openai_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            payload.append({"role": "system", "content": str(msg.content)})
        elif isinstance(msg, HumanMessage):
            payload.append({"role": "user", "content": str(msg.content)})
        elif isinstance(msg, ToolMessage):
            payload.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": str(msg.content),
                }
            )
        elif isinstance(msg, AIMessage):
            entry: dict[str, Any] = {"role": "assistant", "content": str(msg.content or "")}
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.get("id") or f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc.get("args") or {}),
                        },
                    }
                    for i, tc in enumerate(msg.tool_calls)
                ]
            payload.append(entry)
        else:
            payload.append({"role": "user", "content": str(getattr(msg, "content", msg))})
    return payload


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_openai_response(data: Any) -> AIMessage:
    """Parse an OpenAI SDK ChatCompletion object (or dict) into a LangChain AIMessage."""
    choices = _get(data, "choices") or []
    message = _get(choices[0], "message") if choices else None
    content = _get(message, "content") or "" if message is not None else ""
    if isinstance(content, list):
        content = "\n".join(
            str(_get(part, "text", "")) if isinstance(part, dict) else str(part)
            for part in content
        ).strip()

    parsed_tool_calls: list[dict[str, Any]] = []
    for tc in (_get(message, "tool_calls") or []) if message is not None else []:
        fn = _get(tc, "function")
        raw_args = _get(fn, "arguments") or "{}" if fn is not None else "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            args = {}
        parsed_tool_calls.append(
            {
                "id": _get(tc, "id") or f"call_{len(parsed_tool_calls)}",
                "name": str(_get(fn, "name", "") if fn is not None else ""),
                "args": args,
            }
        )

    usage = _get(data, "usage")
    in_tok = int(_get(usage, "prompt_tokens") or _get(usage, "input_tokens") or 0) if usage is not None else 0
    out_tok = int(_get(usage, "completion_tokens") or _get(usage, "output_tokens") or 0) if usage is not None else 0
    total_tok = int(_get(usage, "total_tokens") or (in_tok + out_tok)) if usage is not None else in_tok + out_tok
    return AIMessage(
        content=str(content),
        tool_calls=parsed_tool_calls,
        usage_metadata={
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": total_tok,
        },
        response_metadata={
            "model": _get(data, "model"),
            "usage": {"input_tokens": in_tok, "output_tokens": out_tok, "total_tokens": total_tok},
        },
    )


class OpenAISDKChatModel:
    """Thin LangChain-compatible wrapper around `openai.AsyncOpenAI.chat.completions.create`."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str | None = None,
        default_headers: dict[str, str] | None = None,
        temperature: float | None = None,
        timeout: float = 60.0,
        tools: list[dict[str, Any]] | None = None,
        secret_values: tuple[str, ...] = (),
        client: Any = None,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.default_headers = dict(default_headers) if default_headers else {}
        self.temperature = temperature
        self.timeout = timeout
        self._tools = list(tools) if tools else []
        self._secret_values = tuple(s for s in secret_values if s)
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise RuntimeError(
                "The 'openai' package is not installed. Run `pip install openai` inside Server/.venv."
            ) from exc
        kwargs: dict[str, Any] = {
            "api_key": self.api_key,
            "timeout": self.timeout,
            "max_retries": 0,  # Retries and fallbacks are managed explicitly by LLMGateway
        }
        if self.base_url:
            kwargs["base_url"] = self.base_url
        if self.default_headers:
            kwargs["default_headers"] = self.default_headers
        self._client = AsyncOpenAI(**kwargs)
        return self._client

    def bind_tools(self, tools: list[Any]) -> "OpenAISDKChatModel":
        converted = [convert_to_openai_tool(t) for t in tools]
        return OpenAISDKChatModel(
            model=self.model,
            api_key=self.api_key,
            base_url=self.base_url,
            default_headers=self.default_headers,
            temperature=self.temperature,
            timeout=self.timeout,
            tools=converted,
            secret_values=self._secret_values,
            client=self._client,
        )

    def _scrub(self, text: str) -> str:
        out = text
        for sec in self._secret_values:
            out = out.replace(sec, "[REDACTED]")
        return out

    async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": _to_openai_messages(messages),
        }
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        if self._tools:
            kwargs["tools"] = self._tools
        try:
            resp = await client.chat.completions.create(**kwargs)
        except Exception as exc:
            err_text = str(exc).lower()
            # Newer Anthropic/reasoning models reject `temperature` with HTTP 400.
            if "temperature" in kwargs and "temperature" in err_text and (
                "deprecated" in err_text or "not supported" in err_text or "unsupported" in err_text
            ):
                kwargs.pop("temperature", None)
                try:
                    resp = await client.chat.completions.create(**kwargs)
                except Exception as retry_exc:
                    exc = retry_exc
                else:
                    return _parse_openai_response(resp)
            detail = f"{type(exc).__name__}: {exc}"
            body = getattr(exc, "body", None)
            if isinstance(body, dict) and body.get("hook_results"):
                detail += f" | hook_results={json.dumps(body['hook_results'], default=str)}"
            raise RuntimeError(self._scrub(detail)) from None
        return _parse_openai_response(resp)


def build_chat_model(
    settings: Settings,
    *,
    model_id: str,
    temperature: float | None = None,
    timeout: float = 60.0,
) -> OpenAISDKChatModel:
    """Instantiate `OpenAISDKChatModel` using URLs and keys provided in .env."""
    mode = resolve_llm_auth_mode(settings)
    if mode == "portkey":
        if not settings.portkey_base_url:
            raise MissingAPIKeyError(
                "PORTKEY_BASE_URL is not configured. Set PORTKEY_BASE_URL in Server/.env and restart."
            )
        base_url = _normalize_openai_base_url(settings.portkey_base_url)
        pk_key = settings.portkey_api_key.strip()
        pk_virtual = settings.portkey_virtual_key.strip()
        pk_provider = settings.portkey_provider.strip()

        headers: dict[str, str] = {"x-portkey-api-key": pk_key}
        if pk_virtual:
            headers["x-portkey-virtual-key"] = pk_virtual
        if pk_provider:
            headers["x-portkey-provider"] = pk_provider

        return OpenAISDKChatModel(
            model=model_id,
            api_key=pk_key,
            base_url=base_url,
            default_headers=headers,
            temperature=temperature,
            timeout=timeout,
            secret_values=(pk_key, pk_virtual),
        )

    ant_key = settings.anthropic_api_key.strip()
    base_url = _normalize_openai_base_url(settings.anthropic_base_url) if settings.anthropic_base_url else None
    return OpenAISDKChatModel(
        model=model_id,
        api_key=ant_key,
        base_url=base_url,
        temperature=temperature,
        timeout=timeout,
        secret_values=(ant_key,),
    )


def safe_provider_status(settings: Settings) -> dict[str, Any]:
    """Return non-secret diagnostic info about which LLM auth mode is active."""
    if settings.portkey_api_key:
        return {
            "active_mode": "portkey",
            "protocol": "openai_sdk",
            "portkey_base_url": settings.portkey_base_url,
            "portkey_provider": settings.portkey_provider,
            "portkey_virtual_key_configured": bool(settings.portkey_virtual_key),
            "anthropic_base_url": settings.anthropic_base_url,
            "portkey_key_configured": True,
            "anthropic_key_configured": bool(settings.anthropic_api_key),
        }
    if settings.anthropic_api_key:
        return {
            "active_mode": "anthropic",
            "protocol": "openai_sdk",
            "portkey_base_url": settings.portkey_base_url,
            "anthropic_base_url": settings.anthropic_base_url,
            "portkey_key_configured": False,
            "anthropic_key_configured": True,
        }
    return {
        "active_mode": "unconfigured",
        "protocol": "openai_sdk",
        "portkey_base_url": settings.portkey_base_url,
        "anthropic_base_url": settings.anthropic_base_url,
        "portkey_key_configured": False,
        "anthropic_key_configured": False,
    }
