"""Validation rules and hot-reload classification for assistant settings."""

from __future__ import annotations

import difflib
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Fields that may be updated safely while the application is running (no restart).
HOT_RELOADABLE_FIELDS: frozenset[str] = frozenset(
    {
        "log_level",
        "log_format",
        "observability_enabled",
        "observability_verbose",
        "retention_days",
        "soft_delete_retention_days",
        "rate_limit_per_minute",
        "max_request_size_bytes",
        "timezone",
        "locale",
        "currency",
        "date_format",
        "time_format",
        "week_starts_on",
        "active_profile",
        "tone",
        "verbosity",
        "formality",
        "persona",
        "language",
        "notifications",
        "quiet_hours",
        "working_hours",
        "default_model",
        "fallback_models",
        "llm_max_retries",
        "llm_retry_backoff_seconds",
        "spend_alert_threshold_usd",
    }
)

# Fields that require a full restart so storage handles, sockets, tokens, or sandboxes stay consistent.
RESTART_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {
        "data_dir",
        "api_host",
        "api_port",
        "api_token",
        "workspace_roots",
        "portkey_base_url",
        "portkey_provider",
        "anthropic_base_url",
    }
)

# Fields that are read ONLY from environment variables / .env and never persisted or exposed.
SECRET_FIELDS: frozenset[str] = frozenset(
    {
        "api_token",
        "portkey_api_key",
        "portkey_virtual_key",
        "anthropic_api_key",
    }
)

ALL_KNOWN_FIELDS: frozenset[str] = (
    HOT_RELOADABLE_FIELDS | RESTART_REQUIRED_FIELDS | SECRET_FIELDS
)

VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
VALID_LOG_FORMATS = frozenset({"human", "json", "both"})
VALID_TONES = frozenset(
    {"neutral", "friendly", "friendly-professional", "warm", "direct", "concise"}
)
VALID_VERBOSITIES = frozenset({"minimal", "brief", "concise", "normal", "detailed"})
VALID_FORMALITIES = frozenset({"low", "medium", "high"})
VALID_TIME_FORMATS = frozenset({"12h", "24h"})
VALID_WEEK_DAYS = frozenset({"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"})
VALID_WEEK_START_DAYS = frozenset(
    {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"}
)

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_URL_RE = re.compile(r"^https?://[^\s/]+(?:/[^\s]*)?$")


class ConfigError(ValueError):
    """Raised when a setting is unknown, mistyped, or fails validation."""

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        value: Any = None,
        source: str | None = None,
        expected: str | None = None,
    ) -> None:
        self.field = field
        self.value = value
        self.source = source
        self.expected = expected
        details = []
        if field:
            details.append(f"field='{field}'")
        if source:
            details.append(f"source='{source}'")
        if expected:
            details.append(f"expected={expected}")
        suffix = f" ({', '.join(details)})" if details else ""
        super().__init__(f"{message}{suffix}")


class RestartRequiredError(ConfigError):
    """Raised when a caller attempts to hot-reload a restart-required setting."""

    def __init__(self, fields: list[str]) -> None:
        self.fields = sorted(fields)
        joined = ", ".join(self.fields)
        super().__init__(
            f"Cannot hot-reload restart-required setting(s): {joined}. "
            "Update your .env or settings file and restart the service to apply.",
            field=self.fields[0] if self.fields else None,
        )


def parse_bool(value: Any, *, field: str, source: str | None = None) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(
        f"Invalid boolean value {value!r}",
        field=field,
        value=value,
        source=source,
        expected="true/false, yes/no, 1/0, or on/off",
    )


def parse_int(
    value: Any,
    *,
    field: str,
    minimum: int | None = None,
    maximum: int | None = None,
    source: str | None = None,
) -> int:
    if isinstance(value, bool):
        raise ConfigError(
            f"Invalid integer value {value!r}",
            field=field,
            value=value,
            source=source,
            expected="integer",
        )
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"Invalid integer value {value!r}",
            field=field,
            value=value,
            source=source,
            expected="integer",
        ) from exc
    if minimum is not None and num < minimum:
        raise ConfigError(
            f"Value {num} is below minimum {minimum}",
            field=field,
            value=num,
            source=source,
            expected=f">= {minimum}",
        )
    if maximum is not None and num > maximum:
        raise ConfigError(
            f"Value {num} exceeds maximum {maximum}",
            field=field,
            value=num,
            source=source,
            expected=f"<= {maximum}",
        )
    return num


def parse_float(
    value: Any,
    *,
    field: str,
    minimum: float | None = None,
    source: str | None = None,
) -> float:
    if isinstance(value, bool):
        raise ConfigError(
            f"Invalid number value {value!r}",
            field=field,
            value=value,
            source=source,
            expected="number",
        )
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"Invalid number value {value!r}",
            field=field,
            value=value,
            source=source,
            expected="number",
        ) from exc
    if minimum is not None and num < minimum:
        raise ConfigError(
            f"Value {num} is below minimum {minimum}",
            field=field,
            value=num,
            source=source,
            expected=f">= {minimum}",
        )
    return num


def validate_timezone(value: Any, *, field: str = "timezone", source: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"Invalid timezone {value!r}",
            field=field,
            value=value,
            source=source,
            expected="valid IANA timezone name (e.g. 'Asia/Kolkata', 'UTC')",
        )
    tz_name = value.strip()
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ConfigError(
            f"Unknown IANA timezone '{tz_name}'",
            field=field,
            value=tz_name,
            source=source,
            expected="valid IANA timezone name (e.g. 'Asia/Kolkata', 'UTC')",
        ) from exc
    return tz_name


def _validate_hhmm(value: Any, *, field: str, source: str | None = None) -> str:
    if not isinstance(value, str) or not _HHMM_RE.match(value.strip()):
        raise ConfigError(
            f"Invalid time '{value}'",
            field=field,
            value=value,
            source=source,
            expected="24-hour HH:MM format (e.g. '09:00', '22:30')",
        )
    return value.strip()


def validate_quiet_hours(value: Any, *, source: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(
            "quiet_hours must be an object with enabled, start, end",
            field="quiet_hours",
            value=value,
            source=source,
            expected='{"enabled": bool, "start": "HH:MM", "end": "HH:MM"}',
        )
    enabled = parse_bool(value.get("enabled", False), field="quiet_hours.enabled", source=source)
    start = _validate_hhmm(value.get("start", "22:00"), field="quiet_hours.start", source=source)
    end = _validate_hhmm(value.get("end", "08:00"), field="quiet_hours.end", source=source)
    return {"enabled": enabled, "start": start, "end": end}


def validate_working_hours(value: Any, *, source: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(
            "working_hours must be an object with days, start, end",
            field="working_hours",
            value=value,
            source=source,
            expected='{"days": ["Mon", ...], "start": "HH:MM", "end": "HH:MM"}',
        )
    days = value.get("days", ["Mon", "Tue", "Wed", "Thu", "Fri"])
    if not isinstance(days, list) or not days:
        raise ConfigError(
            "working_hours.days must be a non-empty list of weekday abbreviations",
            field="working_hours.days",
            value=days,
            source=source,
            expected=f"subset of {sorted(VALID_WEEK_DAYS)}",
        )
    normalized_days: list[str] = []
    for day in days:
        d = str(day).strip()
        if d not in VALID_WEEK_DAYS:
            raise ConfigError(
                f"Invalid weekday '{d}' in working_hours.days",
                field="working_hours.days",
                value=day,
                source=source,
                expected=f"one of {sorted(VALID_WEEK_DAYS)}",
            )
        if d not in normalized_days:
            normalized_days.append(d)
    start = _validate_hhmm(value.get("start", "10:00"), field="working_hours.start", source=source)
    end = _validate_hhmm(value.get("end", "18:00"), field="working_hours.end", source=source)
    return {"days": normalized_days, "start": start, "end": end}


def validate_notifications(value: Any, *, source: str | None = None) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(
            "notifications must be an object",
            field="notifications",
            value=value,
            source=source,
            expected='{"reminders": "...", "digest": "..."}',
        )
    valid_reminders = {"all", "urgent_only", "personal_only", "off"}
    valid_digests = {"daily", "weekly", "off"}
    reminders = str(value.get("reminders", "all")).strip().lower()
    digest = str(value.get("digest", "daily")).strip().lower()
    if reminders not in valid_reminders:
        raise ConfigError(
            f"Invalid notifications.reminders value '{reminders}'",
            field="notifications.reminders",
            value=reminders,
            source=source,
            expected=f"one of {sorted(valid_reminders)}",
        )
    if digest not in valid_digests:
        raise ConfigError(
            f"Invalid notifications.digest value '{digest}'",
            field="notifications.digest",
            value=digest,
            source=source,
            expected=f"one of {sorted(valid_digests)}",
        )
    return {"reminders": reminders, "digest": digest}


def validate_string_list(
    value: Any, *, field: str, source: str | None = None
) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ConfigError(
        f"Invalid list value for {field}",
        field=field,
        value=value,
        source=source,
        expected="list of strings or comma-separated string",
    )


def validate_setting_field(
    field: str, value: Any, *, source: str | None = None
) -> Any:
    """Validate and coerce a single setting field. Raises ConfigError with helpful suggestions."""
    if field not in ALL_KNOWN_FIELDS:
        suggestion = difflib.get_close_matches(field, sorted(ALL_KNOWN_FIELDS), n=2, cutoff=0.5)
        hint = f" Did you mean: {', '.join(suggestion)}?" if suggestion else ""
        raise ConfigError(
            f"Unknown setting '{field}'.{hint}",
            field=field,
            value=value,
            source=source,
            expected=f"one of {sorted(ALL_KNOWN_FIELDS)}",
        )

    if field == "data_dir":
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("data_dir must be a non-empty path string", field=field, value=value, source=source)
        return value.strip()

    if field == "api_host":
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("api_host must be a non-empty string", field=field, value=value, source=source)
        return value.strip()

    if field == "api_port":
        return parse_int(value, field=field, minimum=1, maximum=65535, source=source)

    if field in SECRET_FIELDS:
        if value is None:
            return ""
        return str(value).strip()

    if field in {"portkey_base_url", "anthropic_base_url"}:
        if value is None or str(value).strip() == "":
            return ""
        if not isinstance(value, str) or not _URL_RE.match(value.strip()):
            raise ConfigError(
                f"Invalid URL '{value}'",
                field=field,
                value=value,
                source=source,
                expected="http(s)://... URL",
            )
        return value.strip().rstrip("/")

    if field == "workspace_roots":
        return validate_string_list(value, field=field, source=source)

    if field == "log_level":
        lvl = str(value).strip().upper()
        if lvl not in VALID_LOG_LEVELS:
            raise ConfigError(
                f"Invalid log_level '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_LOG_LEVELS)}",
            )
        return lvl

    if field == "log_format":
        fmt = str(value).strip().lower()
        if fmt not in VALID_LOG_FORMATS:
            raise ConfigError(
                f"Invalid log_format '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_LOG_FORMATS)}",
            )
        return fmt

    if field in {"observability_enabled", "observability_verbose"}:
        return parse_bool(value, field=field, source=source)

    if field in {"retention_days", "soft_delete_retention_days"}:
        return parse_int(value, field=field, minimum=1, maximum=3650, source=source)

    if field == "rate_limit_per_minute":
        return parse_int(value, field=field, minimum=1, maximum=100_000, source=source)

    if field == "max_request_size_bytes":
        return parse_int(value, field=field, minimum=1024, maximum=500 * 1024 * 1024, source=source)

    if field == "timezone":
        return validate_timezone(value, field=field, source=source)

    if field == "currency":
        cur = str(value).strip().upper()
        if not _CURRENCY_RE.match(cur):
            raise ConfigError(
                f"Invalid currency code '{value}'",
                field=field,
                value=value,
                source=source,
                expected="3-letter ISO-4217 code (e.g. 'INR', 'USD')",
            )
        return cur

    if field == "time_format":
        tf = str(value).strip().lower()
        if tf not in VALID_TIME_FORMATS:
            raise ConfigError(
                f"Invalid time_format '{value}'",
                field=field,
                value=value,
                source=source,
                expected="12h or 24h",
            )
        return tf

    if field == "week_starts_on":
        day = str(value).strip().capitalize()
        if day not in VALID_WEEK_START_DAYS:
            raise ConfigError(
                f"Invalid week_starts_on '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_WEEK_START_DAYS)}",
            )
        return day

    if field == "tone":
        tone = str(value).strip().lower()
        if tone not in VALID_TONES:
            raise ConfigError(
                f"Invalid tone '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_TONES)}",
            )
        return tone

    if field == "verbosity":
        verb = str(value).strip().lower()
        if verb not in VALID_VERBOSITIES:
            raise ConfigError(
                f"Invalid verbosity '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_VERBOSITIES)}",
            )
        return verb

    if field == "formality":
        form = str(value).strip().lower()
        if form not in VALID_FORMALITIES:
            raise ConfigError(
                f"Invalid formality '{value}'",
                field=field,
                value=value,
                source=source,
                expected=f"one of {sorted(VALID_FORMALITIES)}",
            )
        return form

    if field == "notifications":
        return validate_notifications(value, source=source)

    if field == "quiet_hours":
        return validate_quiet_hours(value, source=source)

    if field == "working_hours":
        return validate_working_hours(value, source=source)

    if field == "fallback_models":
        return validate_string_list(value, field=field, source=source)

    if field == "llm_max_retries":
        return parse_int(value, field=field, minimum=0, maximum=10, source=source)

    if field == "llm_retry_backoff_seconds":
        return parse_float(value, field=field, minimum=0.0, source=source)

    if field == "spend_alert_threshold_usd":
        return parse_float(value, field=field, minimum=0.0, source=source)

    if field == "portkey_provider":
        if not isinstance(value, str):
            raise ConfigError(
                "Setting 'portkey_provider' must be a string",
                field=field,
                value=value,
                source=source,
                expected="string (may be empty)",
            )
        return value.strip()

    # Remaining string fields: locale, date_format, active_profile, persona, language, default_model
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"Setting '{field}' must be a non-empty string",
            field=field,
            value=value,
            source=source,
            expected="non-empty string",
        )
    return value.strip()


def validate_settings_dict(
    raw: dict[str, Any], *, source: str | None = None
) -> dict[str, Any]:
    """Validate every key/value pair in a dict, returning coerced values."""
    if not isinstance(raw, dict):
        raise ConfigError(
            "Settings payload must be a JSON object/mapping",
            value=raw,
            source=source,
        )
    return {
        key: validate_setting_field(key, val, source=source)
        for key, val in raw.items()
    }
