"""Single LLM Gateway handling retries, ordered fallbacks, cost tracking, and model-switch checks."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from langchain_core.messages import BaseMessage

from ..config import Settings, SettingsManager
from ..observability import current_run_id, get_observer
from ..repositories.llm_repository import LLMRepository
from .providers import build_chat_model


class ModelUnavailableError(ValueError):
    """Raised when selecting or calling a missing or disabled model."""


class AllFallbacksExhaustedError(RuntimeError):
    """Distinct error listing every model/provider attempt when all retries and fallbacks fail."""

    def __init__(self, attempts: list[dict[str, Any]]) -> None:
        self.attempts = attempts
        summary = "; ".join(
            f"{a['provider']}/{a['model_id']} (attempt {a['attempt']}): {a['error']}"
            for a in attempts
        )
        super().__init__(
            f"All LLM retries and fallbacks exhausted after {len(attempts)} attempt(s). Tried: {summary}"
        )


@dataclass(frozen=True)
class ModelSwitchWarning:
    code: str
    message: str


@dataclass(frozen=True)
class GatewayResponse:
    text: str
    model_id: str
    provider: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    is_fallback: bool
    attempts: int
    latency_ms: float
    raw_message: Any = None
    reason: str = "primary"
    warnings: list[str] = field(default_factory=list)


def calculate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    input_price_per_1m: float,
    output_price_per_1m: float,
) -> float:
    """Compute USD cost from token counts and per-1M-token pricing."""
    cost = (input_tokens / 1_000_000.0) * input_price_per_1m + (
        output_tokens / 1_000_000.0
    ) * output_price_per_1m
    return round(cost, 8)


def _extract_text(content: Any) -> str:
    """Extract visible text from string or Anthropic/reasoning block-list content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(p for p in parts if p).strip()
    return str(content)


def _extract_tokens(response: Any, prompt_text: str, output_text: str) -> tuple[int, int]:
    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, dict):
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        if in_tok or out_tok:
            return in_tok, out_tok
    meta = getattr(response, "response_metadata", None) or {}
    if isinstance(meta, dict):
        tok_usage = meta.get("usage") or {}
        if isinstance(tok_usage, dict):
            in_tok = int(tok_usage.get("input_tokens") or 0)
            out_tok = int(tok_usage.get("output_tokens") or 0)
            if in_tok or out_tok:
                return in_tok, out_tok
    # Deterministic rough fallback when provider omits usage metadata
    return max(1, len(prompt_text) // 4), max(1, len(output_text) // 4)


def _is_retryable_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    markers = ("timeout", "ratelimit", "rate_limit", "429", "503", "502", "500", "overloaded", "connection")
    return any(m in name or m in msg for m in markers)


ModelFactory = Callable[[Settings, str], Any]


class LLMGateway:
    """Every LLM invocation across the entire assistant MUST flow through this class."""

    def __init__(
        self,
        settings_manager: SettingsManager,
        llm_repo: LLMRepository,
        *,
        model_factory: ModelFactory | None = None,
    ) -> None:
        self._settings_manager = settings_manager
        self._repo = llm_repo
        self._model_factory = model_factory or (
            lambda s, mid: build_chat_model(s, model_id=mid)
        )

    async def set_default_model(self, model_id: str) -> dict[str, Any]:
        """Validate target model availability and warn if notably stronger or more expensive."""
        target = await self._repo.get_model(model_id)
        if target is None:
            raise ModelUnavailableError(f"Model '{model_id}' is not registered in the model catalog.")
        if not target["enabled"]:
            raise ModelUnavailableError(
                f"Model '{model_id}' is currently disabled and cannot be set as default."
            )

        current = await self._repo.get_default_model()
        warnings: list[str] = []
        if current is not None and current["id"] != target["id"]:
            curr_price = current["input_price_per_1m"] + current["output_price_per_1m"]
            next_price = target["input_price_per_1m"] + target["output_price_per_1m"]
            if curr_price > 0 and next_price > curr_price * 1.5:
                warnings.append(
                    f"'{target['id']}' is notably more expensive than '{current['id']}' "
                    f"(combined ${next_price:.2f} vs ${curr_price:.2f} per 1M tokens)."
                )
            if target["capability_tier"] > current["capability_tier"]:
                warnings.append(
                    f"'{target['id']}' is a higher capability tier "
                    f"({target['capability_tier']} vs {current['capability_tier']}) than '{current['id']}'."
                )

        updated = await self._repo.set_default_model(model_id)
        self._settings_manager.update({"default_model": model_id}, source="gateway_default_switch")
        return {"model": updated, "warnings": warnings}

    async def _resolve_chain(self, requested_model: str | None) -> list[dict[str, Any]]:
        settings = self._settings_manager.get()
        primary_id = requested_model
        if not primary_id:
            default_row = await self._repo.get_default_model()
            primary_id = default_row["id"] if default_row else settings.default_model

        candidate_ids: list[str] = [primary_id]
        for fb in settings.fallback_models:
            if fb not in candidate_ids:
                candidate_ids.append(fb)

        chain: list[dict[str, Any]] = []
        for mid in candidate_ids:
            row = await self._repo.get_model(mid)
            if row is not None and row["enabled"]:
                chain.append(row)
        if not chain:
            raise ModelUnavailableError(
                f"No enabled model available in chain starting with '{primary_id}'."
            )
        return chain

    async def invoke(
        self,
        messages: list[BaseMessage],
        *,
        assistant_name: str = "general",
        model_id: str | None = None,
        tools: list[Any] | None = None,
    ) -> GatewayResponse:
        """Execute a LangChain message invocation with retries, fallback chain, usage & cost logging."""
        settings = self._settings_manager.get()
        chain = await self._resolve_chain(model_id)
        max_retries = settings.llm_max_retries
        backoff = settings.llm_retry_backoff_seconds
        prompt_text = "\n".join(str(getattr(m, "content", m)) for m in messages)
        observer = get_observer()
        attempts_log: list[dict[str, Any]] = []
        global_attempt = 0

        for idx, model_spec in enumerate(chain):
            is_fallback = idx > 0
            mid = model_spec["id"]
            provider = model_spec["provider"]
            tries_for_model = 1 + max_retries

            for try_idx in range(tries_for_model):
                global_attempt += 1
                t0 = time.perf_counter()
                with observer.span(
                    "llm_gateway",
                    f"invoke:{mid}",
                    metadata={
                        "assistant": assistant_name,
                        "provider": provider,
                        "attempt": global_attempt,
                        "is_fallback": is_fallback,
                    },
                ) as span:
                    try:
                        client = self._model_factory(settings, mid)
                        if tools and hasattr(client, "bind_tools"):
                            client = client.bind_tools(tools)
                        resp = await client.ainvoke(messages)
                        latency_ms = (time.perf_counter() - t0) * 1000.0
                        out_text = _extract_text(getattr(resp, "content", resp))
                        in_tok, out_tok = _extract_tokens(resp, prompt_text, out_text)
                        cost = calculate_cost_usd(
                            in_tok,
                            out_tok,
                            model_spec["input_price_per_1m"],
                            model_spec["output_price_per_1m"],
                        )
                        span.set_cost(cost, input_tokens=in_tok, output_tokens=out_tok)

                        await self._repo.record_usage(
                            run_id=current_run_id(),
                            assistant_name=assistant_name,
                            provider=provider,
                            model_id=mid,
                            status="ok",
                            attempt_number=global_attempt,
                            is_fallback=is_fallback,
                            input_text=prompt_text,
                            output_text=out_text,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cost_usd=cost,
                            latency_ms=latency_ms,
                        )
                        return GatewayResponse(
                            text=out_text,
                            model_id=mid,
                            provider=provider,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cost_usd=cost,
                            is_fallback=is_fallback,
                            attempts=global_attempt,
                            latency_ms=round(latency_ms, 3),
                            raw_message=resp,
                            reason="fallback" if is_fallback else "primary",
                        )
                    except Exception as exc:
                        latency_ms = (time.perf_counter() - t0) * 1000.0
                        span.status = "error"
                        err_summary = f"{type(exc).__name__}: {exc}"
                        attempts_log.append(
                            {
                                "provider": provider,
                                "model_id": mid,
                                "attempt": global_attempt,
                                "is_fallback": is_fallback,
                                "error": err_summary,
                            }
                        )
                        await self._repo.record_usage(
                            run_id=current_run_id(),
                            assistant_name=assistant_name,
                            provider=provider,
                            model_id=mid,
                            status="fallback" if is_fallback else "error",
                            attempt_number=global_attempt,
                            is_fallback=is_fallback,
                            input_text=prompt_text,
                            output_text="",
                            input_tokens=0,
                            output_tokens=0,
                            cost_usd=0.0,
                            latency_ms=latency_ms,
                            error_message=err_summary,
                        )
                        retryable = _is_retryable_error(exc)
                        if retryable and try_idx < tries_for_model - 1:
                            if backoff > 0:
                                await asyncio.sleep(backoff * (2**try_idx))
                            continue
                        # Move on to next fallback model in chain
                        break

        raise AllFallbacksExhaustedError(attempts_log)

    async def total_cost_summary(self) -> dict[str, Any]:
        return await self._repo.usage_summary()
