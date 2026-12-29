"""Structured, secret- and PII-safe logging with human-readable and JSONL outputs."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings

MAX_LOG_FIELD_LENGTH = 2000

SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "anthropic_api_key",
        "portkey_api_key",
        "x-portkey-api-key",
        "x_portkey_api_key",
        "api_token",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "cvv",
        "card_number",
        "aadhaar",
        "pan",
        "passport",
        "iban",
        "private_key",
    }
)

# Order matters: match specific structured formats (keys, IBAN, cards, Aadhaar) before broader patterns.
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer / auth headers
    (
        re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
        r"\1[REDACTED_TOKEN]",
    ),
    (
        re.compile(
            r"(?i)\b(x-portkey-api-key|anthropic-api-key|api[_-]?key|api[_-]?token|password|secret)\s*([:=])\s*['\"]?([^\s,'\";}]+)['\"]?"
        ),
        r"\1\2[REDACTED]",
    ),
    # API keys (sk-..., AKIA..., pk-...)
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[A-Z0-9]{12,}\b"), "[REDACTED_KEY]"),
    # Email addresses
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # IBAN (e.g. GB82 WEST 1234 5698 7654 32)
    (
        re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b"),
        "[REDACTED_IBAN]",
    ),
    # 16-digit payment card numbers (grouped or contiguous)
    (
        re.compile(r"(?<!\d)(?:\d{4}[\s-]){3}\d{4}(?!\d)"),
        "[REDACTED_CARD]",
    ),
    (
        re.compile(r"(?i)\b(cvv|cvc)\s*[:=]?\s*\d{3,4}\b"),
        r"\1 [REDACTED]",
    ),
    # Aadhaar-like 12-digit grouped number (4-4-4)
    (
        re.compile(r"(?<!\d)\d{4}\s\d{4}\s\d{4}(?!\d)"),
        "[REDACTED_AADHAAR]",
    ),
    # Indian PAN (e.g. ABCDE1234F)
    (
        re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"),
        "[REDACTED_PAN]",
    ),
    # Passport-like (label-aware so ordinary codes are less likely to false-positive)
    (
        re.compile(r"(?i)\b(passport\s*[:#]?\s*)[A-Z]\d{7}\b"),
        r"\1[REDACTED_PASSPORT]",
    ),
    # Phone numbers (+91 ..., Indian 10-digit mobile grouped/ungrouped, STD landline)
    (
        re.compile(r"(?<!\d)\+91[\s-]?\d{5}[\s-]?\d{5}(?!\d)"),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(r"(?<!\d)[6-9]\d{4}[\s-]\d{5}(?!\d)"),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)"),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(r"(?<!\d)0\d{2,4}[\s-]\d{3,4}[\s-]\d{3,4}(?!\d)"),
        "[REDACTED_PHONE]",
    ),
)

_ACTIVE_SECRET_LITERALS: set[str] = set()


def register_secret_literals(settings: Settings) -> None:
    """Register exact secret values from settings so they are always scrubbed if echoed."""
    _ACTIVE_SECRET_LITERALS.clear()
    for val in (
        settings.api_token,
        settings.portkey_api_key,
        settings.anthropic_api_key,
    ):
        if val and len(val) >= 4:
            _ACTIVE_SECRET_LITERALS.add(val)


def redact_text(text: str, *, max_length: int = MAX_LOG_FIELD_LENGTH) -> str:
    """Scrub secrets and PII-like patterns from text and safely bound length."""
    cleaned = text
    for literal in _ACTIVE_SECRET_LITERALS:
        if literal in cleaned:
            cleaned = cleaned.replace(literal, "[REDACTED_SECRET]")
    for pattern, replacement in _REDACTION_RULES:
        cleaned = pattern.sub(replacement, cleaned)
    if max_length > 0 and len(cleaned) > max_length:
        omitted = len(cleaned) - max_length
        cleaned = f"{cleaned[:max_length]}...[truncated {omitted} chars]"
    return cleaned


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower().replace(" ", "_")
    if lowered in SENSITIVE_KEY_NAMES:
        return True
    return any(
        marker in lowered
        for marker in ("api_key", "secret", "password", "passwd", "auth_token", "portkey_key")
    )


def redact_data(value: Any, *, max_length: int = MAX_LOG_FIELD_LENGTH) -> Any:
    """Recursively redact secrets/PII from mappings, sequences, and strings."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_data(v, max_length=max_length)
        return sanitized
    if isinstance(value, (list, tuple, set)):
        return [redact_data(item, max_length=max_length) for item in value]
    if isinstance(value, str):
        return redact_text(value, max_length=max_length)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value), max_length=max_length)


class RedactingFilter(logging.Filter):
    """Logging filter that redacts message text and args before any formatter runs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered)
        record.args = ()
        if hasattr(record, "extra_data") and record.extra_data is not None:
            record.extra_data = redact_data(record.extra_data)
        return True


class HumanFormatter(logging.Formatter):
    """Compact human-readable formatter."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
        run_id = getattr(record, "run_id", None)
        run_part = f" [run={run_id}]" if run_id else ""
        base = f"{ts} {record.levelname:<8} {record.name}{run_part}: {record.getMessage()}"
        if record.exc_info:
            base = f"{base}\n{redact_text(self.formatException(record.exc_info))}"
        return base


class JsonLineFormatter(logging.Formatter):
    """Tool-friendly structured JSONL formatter."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        run_id = getattr(record, "run_id", None)
        if run_id:
            payload["run_id"] = run_id
        extra_data = getattr(record, "extra_data", None)
        if extra_data is not None:
            payload["data"] = redact_data(extra_data)
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


ROOT_LOGGER_NAME = "assistant"


def configure_logging(
    settings: Settings, *, enable_console: bool = True
) -> logging.Logger:
    """Configure the assistant logger with redacted human and/or JSONL outputs."""
    register_secret_literals(settings)
    logs_dir = Path(settings.paths.logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(getattr(logging, settings.log_level, logging.INFO))
    logger.propagate = False

    # Close & clear existing handlers cleanly so hot-reload doesn't duplicate entries
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    redactor = RedactingFilter()
    fmt = settings.log_format.lower()

    if enable_console:
        console = logging.StreamHandler()
        console.addFilter(redactor)
        console.setFormatter(JsonLineFormatter() if fmt == "json" else HumanFormatter())
        logger.addHandler(console)

    if fmt in {"human", "both"}:
        human_file = logging.FileHandler(logs_dir / "assistant.log", encoding="utf-8")
        human_file.addFilter(redactor)
        human_file.setFormatter(HumanFormatter())
        logger.addHandler(human_file)

    if fmt in {"json", "both"}:
        json_file = logging.FileHandler(logs_dir / "assistant.jsonl", encoding="utf-8")
        json_file.addFilter(redactor)
        json_file.setFormatter(JsonLineFormatter())
        logger.addHandler(json_file)

    return logger


def apply_logging_settings(
    settings: Settings, changed: dict[str, tuple[Any, Any]]
) -> None:
    """SettingsManager listener that updates logging live when log settings change."""
    if "log_level" in changed or "log_format" in changed:
        configure_logging(settings)
