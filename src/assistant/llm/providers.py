"""Provider factory supporting Portkey (x-portkey-api-key) with fallback to native ANTHROPIC_API_KEY.

API keys are read solely from Settings (sourced from .env / environment variables) and are
NEVER stored in the database, logged, or returned in any API response.
"""

from __future__ import annotations

from typing import Any

from langchain_anthropic import ChatAnthropic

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


def build_chat_model(
    settings: Settings,
    *,
    model_id: str,
    temperature: float = 0.2,
    timeout: float = 60.0,
) -> ChatAnthropic:
    """Instantiate a LangChain ChatAnthropic model using URLs and keys provided in .env."""
    mode = resolve_llm_auth_mode(settings)
    if mode == "portkey":
        if not settings.portkey_base_url:
            raise MissingAPIKeyError(
                "PORTKEY_BASE_URL is not configured. Set PORTKEY_BASE_URL in Server/.env and restart."
            )
        base_url = _normalize_anthropic_base_url(settings.portkey_base_url)
        return ChatAnthropic(
            model=model_id,
            # Pass placeholder so ChatAnthropic doesn't complain when authenticating via Portkey header
            api_key=settings.anthropic_api_key or "portkey-managed",
            anthropic_api_url=base_url,
            default_headers={"x-portkey-api-key": settings.portkey_api_key},
            temperature=temperature,
            timeout=timeout,
            max_retries=0,  # Retries and fallbacks are managed explicitly by LLMGateway
        )
    kwargs: dict[str, Any] = {
        "model": model_id,
        "api_key": settings.anthropic_api_key,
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
            "portkey_base_url": settings.portkey_base_url,
            "anthropic_base_url": settings.anthropic_base_url,
            "portkey_key_configured": True,
            "anthropic_key_configured": bool(settings.anthropic_api_key),
        }
    if settings.anthropic_api_key:
        return {
            "active_mode": "anthropic",
            "portkey_base_url": settings.portkey_base_url,
            "anthropic_base_url": settings.anthropic_base_url,
            "portkey_key_configured": False,
            "anthropic_key_configured": True,
        }
    return {
        "active_mode": "unconfigured",
        "portkey_base_url": settings.portkey_base_url,
        "anthropic_base_url": settings.anthropic_base_url,
        "portkey_key_configured": False,
        "anthropic_key_configured": False,
    }
