"""LLM gateway, Portkey/Anthropic provider builder, and first M5 assistants."""

from .agents import AssistantRegistry, build_default_assistants
from .gateway import (
    AllFallbacksExhaustedError,
    GatewayResponse,
    LLMGateway,
    ModelSwitchWarning,
    ModelUnavailableError,
    calculate_cost_usd,
)
from .providers import MissingAPIKeyError, build_chat_model, resolve_llm_auth_mode

__all__ = [
    "AllFallbacksExhaustedError",
    "AssistantRegistry",
    "GatewayResponse",
    "LLMGateway",
    "MissingAPIKeyError",
    "ModelSwitchWarning",
    "ModelUnavailableError",
    "build_chat_model",
    "build_default_assistants",
    "calculate_cost_usd",
    "resolve_llm_auth_mode",
]
