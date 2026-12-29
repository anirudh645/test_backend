"""Reversible per-conversation PII anonymizer keeping consistent placeholders throughout a chat."""

from __future__ import annotations

import re
from typing import Any

# Order matters: match structured multi-token formats before narrower numeric ones.
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    ("CARD", re.compile(r"(?<!\d)(?:\d{4}[\s-]){3}\d{4}(?!\d)")),
    ("AADHAAR", re.compile(r"(?<!\d)\d{4}\s\d{4}\s\d{4}(?!\d)")),
    ("BANK_REF", re.compile(r"\b[A-Z]{3}\d{10,18}\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)0\d{2,4}[\s-]\d{3,4}[\s-]\d{3,4}(?!\d)")),
)


class ReversiblePIIVault:
    """Maps original PII values to stable conversation-scoped placeholders (`<EMAIL_1>`, ...)."""

    def __init__(self) -> None:
        self._conversations: dict[str, dict[str, str]] = {}  # conv_id -> placeholder -> original
        self._reverse: dict[str, dict[str, str]] = {}        # conv_id -> original -> placeholder
        self._counters: dict[str, dict[str, int]] = {}

    def _get_or_create_placeholder(self, conv_id: str, category: str, original: str) -> str:
        rev = self._reverse.setdefault(conv_id, {})
        if original in rev:
            return rev[original]
        counts = self._counters.setdefault(conv_id, {})
        idx = counts.get(category, 0) + 1
        counts[category] = idx
        placeholder = f"<{category}_{idx}>"
        rev[original] = placeholder
        self._conversations.setdefault(conv_id, {})[placeholder] = original
        return placeholder

    def mask(self, text: str, *, conversation_id: str = "default") -> tuple[str, dict[str, str]]:
        """Replace PII with deterministic conversation placeholders and return `(masked, mapping)`."""
        masked = text
        for category, pattern in _PII_PATTERNS:
            def _replace(match: re.Match[str], cat: str = category) -> str:
                return self._get_or_create_placeholder(conversation_id, cat, match.group(0))

            masked = pattern.sub(_replace, masked)
        return masked, dict(self._conversations.get(conversation_id, {}))

    def unmask(self, text: str, *, conversation_id: str = "default") -> str:
        """Restore placeholders back into original local PII values."""
        mapping = self._conversations.get(conversation_id, {})
        restored = text
        for placeholder, original in mapping.items():
            restored = restored.replace(placeholder, original)
        return restored

    def mapping_for(self, conversation_id: str) -> dict[str, str]:
        return dict(self._conversations.get(conversation_id, {}))

    def purge_conversation(self, conversation_id: str) -> None:
        self._conversations.pop(conversation_id, None)
        self._reverse.pop(conversation_id, None)
        self._counters.pop(conversation_id, None)

    def purge_all(self) -> int:
        n = len(self._conversations)
        self._conversations.clear()
        self._reverse.clear()
        self._counters.clear()
        return n
