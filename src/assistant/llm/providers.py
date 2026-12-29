"""Provider factory supporting Portkey via OpenAI-compatible Chat Completions (/v1/chat/completions)
with fallback to native ANTHROPIC_API_KEY (ChatAnthropic).

API keys are read solely from Settings (sourced from .env / environment variables) and are
NEVER stored in the database, logged, or returned in any API response.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any, Callable

from langchain_anthropic import ChatAnthropic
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
        "No LLM API key is configured. Set PORTKEY_API_KEY (recommended for Portkey gateway) "
        "or ANTHROPIC_API_KEY in your .env file and restart."
    )


def _normalize_anthropic_base_url(raw_url: str) -> str:
    """Normalize a user-provided base URL so ChatAnthropic doesn't double `/v1/v1/messages`."""
    base = raw_url.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def _normalize_openai_chat_url(raw_url: str) -> str:
    """Normalize a Portkey / OpenAI-compatible base URL to `/v1/chat/completions`."""
    base = raw_url.strip().rstrip("/")
    if base.endswith("/v1/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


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


def _parse_openai_response(data: dict[str, Any]) -> AIMessage:
    choices = data.get("choices") or []
    message = (choices[0].get("message") if choices else None) or {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in content
        ).strip()

    parsed_tool_calls: list[dict[str, Any]] = []
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            args = {}
        parsed_tool_calls.append(
            {
                "id": tc.get("id") or f"call_{len(parsed_tool_calls)}",
                "name": str(fn.get("name", "")),
                "args": args,
            }
        )

    usage = data.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
    return AIMessage(
        content=str(content),
        tool_calls=parsed_tool_calls,
        usage_metadata={
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": total_tok,
        },
        response_metadata={"model": data.get("model"), "usage": usage},
    )


class OpenAICompatChatModel:
    """Zero-dependency OpenAI-compatible Chat Completions client (stdlib urllib)."""

    def __init__(
        self,
        *,
        model: str,
        endpoint_url: str,
        headers: dict[str, str],
        temperature: float = 0.2,
        timeout: float = 60.0,
        tools: list[dict[str, Any]] | None = None,
        secret_values: tuple[str, ...] = (),
        post_fn: Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]] | None = None,
    ) -> None:
        self.model = model
        self.endpoint_url = endpoint_url
        self.headers = dict(headers)
        self.temperature = temperature
        self.timeout = timeout
        self._tools = list(tools) if tools else []
        self._secret_values = tuple(s for s in secret_values if s)
        self._post_fn = post_fn

    def bind_tools(self, tools: list[Any]) -> "OpenAICompatChatModel":
        converted = [convert_to_openai_tool(t) for t in tools]
        return OpenAICompatChatModel(
            model=self.model,
            endpoint_url=self.endpoint_url,
            headers=self.headers,
            temperature=self.temperature,
            timeout=self.timeout,
            tools=converted,
            secret_values=self._secret_values,
            post_fn=self._post_fn,
        )

    def _scrub(self, text: str) -> str:
        out = text
        for sec in self._secret_values:
            out = out.replace(sec, "[REDACTED]")
        return out

    def _post_sync(self, url: str, body: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if self._post_fn is not None:
            return self._post_fn(url, body, headers, timeout)
        raw_bytes = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=raw_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                self._scrub(f"AuthenticationError" if exc.code == 401 else f"HTTPError")
                + f": Error code: {exc.code} - {self._scrub(detail)}"
            ) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(self._scrub(f"ConnectionError: {exc.reason}")) from None

    async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": _to_openai_messages(messages),
            "temperature": self.temperature,
        }
        if self._tools:
            body["tools"] = self._tools
        req_headers = {"Content-Type": "application/json", **self.headers}
        data = await asyncio.to_thread(
            self._post_sync, self.endpoint_url, body, req_headers, self.timeout
        )
        return _parse_openai_response(data)


def build_chat_model(
    settings: Settings,
    *,
    model_id: str,
    temperature: float = 0.2,
    timeout: float = 60.0,
) -> OpenAICompatChatModel | ChatAnthropic:
    """Instantiate Portkey OpenAI-compatible client (when PORTKEY_API_KEY is set) or direct ChatAnthropic."""
    mode = resolve_llm_auth_mode(settings)
    if mode == "portkey":
        if not settings.portkey_base_url:
            raise MissingAPIKeyError(
                "PORTKEY_BASE_URL is not configured. Set PORTKEY_BASE_URL in Server/.env and restart."
            )
        endpoint_url = _normalize_openai_chat_url(settings.portkey_base_url)
        pk_key = settings.portkey_api_key.strip()
        pk_virtual = settings.portkey_virtual_key.strip()
        pk_provider = settings.portkey_provider.strip()
        ant_key = settings.anthropic_api_key.strip()

        headers: dict[str, str] = {"x-portkey-api-key": pk_key}
        if pk_virtual:
            headers["x-portkey-virtual-key"] = pk_virtual
        if pk_provider:
            headers["x-portkey-provider"] = pk_provider
        if ant_key:
            headers["Authorization"] = f"Bearer {ant_key}"

        return OpenAICompatChatModel(
            model=model_id,
            endpoint_url=endpoint_url,
            headers=headers,
            temperature=temperature,
            timeout=timeout,
            secret_values=(pk_key, pk_virtual, ant_key),
        )
    kwargs: dict[str, Any] = {
        "model": model_id,
        "api_key": settings.anthropic_api_key.strip(),
        "temperature": temperature,
        "timeout": timeout,
        "max_retries": 0,
    }
    if settings.anthropic_base_url:
        kwargs["anthropic_api_url"] = _normalize_anthropic_base_url(settings.anthropic_base_url)
    return ChatAnthropic(**kwargs)


def safe_provider_status(settings: Settings) -> dict[str, Any]:
    """Return non-secret diagnostic info about which LLM auth mode is active."""
    if settings.portkey_api_key:
        return {
            "active_mode": "portkey",
            "protocol": "openai_compat",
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
            "protocol": "anthropic_sdk",
            "portkey_base_url": settings.portkey_base_url,
            "anthropic_base_url": settings.anthropic_base_url,
            "portkey_key_configured": False,
            "anthropic_key_configured": True,
        }
    return {
        "active_mode": "unconfigured",
        "protocol": "none",
        "portkey_base_url": settings.portkey_base_url,
        "anthropic_base_url": settings.anthropic_base_url,
        "portkey_key_configured": False,
        "anthropic_key_configured": False,
    }
