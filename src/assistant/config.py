"""Multi-source settings loader, .env parser, and atomic hot-reload manager.

Precedence order (lowest -> highest):
    1. Built-in defaults
    2. User profile defaults (profile.json / active profile from settings-profiles.json)
    3. Local settings JSON file (<data_dir>/settings.json)
    4. .env file (project root or explicit path)
    5. Process environment variables (ASSISTANT_*, PORTKEY_*, ANTHROPIC_API_KEY)
    6. Explicit per-run overrides (passed to load_settings / CLI flags)

Secrets (api_token, portkey_api_key, anthropic_api_key) are read ONLY from
.env / environment variables, never written to settings.json, and redacted in exports.
"""

from __future__ import annotations

import copy
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .config_validation import (
    ALL_KNOWN_FIELDS,
    HOT_RELOADABLE_FIELDS,
    RESTART_REQUIRED_FIELDS,
    SECRET_FIELDS,
    ConfigError,
    RestartRequiredError,
    validate_setting_field,
    validate_settings_dict,
)
from .storage import DataPaths, atomic_write_json, ensure_data_layout, read_json_file

REDACTED_PLACEHOLDER = "[REDACTED]"
SETTINGS_SCHEMA_VERSION = 1

# Environment variable name -> Settings field name
ENV_TO_FIELD: dict[str, str] = {
    "ASSISTANT_DATA_DIR": "data_dir",
    "ASSISTANT_HOST": "api_host",
    "ASSISTANT_PORT": "api_port",
    "ASSISTANT_API_TOKEN": "api_token",
    "ASSISTANT_WORKSPACE_ROOTS": "workspace_roots",
    "ASSISTANT_LOG_LEVEL": "log_level",
    "ASSISTANT_LOG_FORMAT": "log_format",
    "ASSISTANT_OBSERVABILITY_ENABLED": "observability_enabled",
    "ASSISTANT_OBSERVABILITY_VERBOSE": "observability_verbose",
    "ASSISTANT_RETENTION_DAYS": "retention_days",
    "ASSISTANT_SOFT_DELETE_RETENTION_DAYS": "soft_delete_retention_days",
    "ASSISTANT_RATE_LIMIT_PER_MINUTE": "rate_limit_per_minute",
    "ASSISTANT_MAX_REQUEST_SIZE_BYTES": "max_request_size_bytes",
    "ASSISTANT_TIMEZONE": "timezone",
    "ASSISTANT_LOCALE": "locale",
    "ASSISTANT_CURRENCY": "currency",
    "ASSISTANT_DATE_FORMAT": "date_format",
    "ASSISTANT_TIME_FORMAT": "time_format",
    "ASSISTANT_WEEK_STARTS_ON": "week_starts_on",
    "ASSISTANT_ACTIVE_PROFILE": "active_profile",
    "ASSISTANT_TONE": "tone",
    "ASSISTANT_VERBOSITY": "verbosity",
    "ASSISTANT_FORMALITY": "formality",
    "ASSISTANT_PERSONA": "persona",
    "ASSISTANT_LANGUAGE": "language",
    "ASSISTANT_DEFAULT_MODEL": "default_model",
    "ASSISTANT_FALLBACK_MODELS": "fallback_models",
    "ASSISTANT_LLM_MAX_RETRIES": "llm_max_retries",
    "ASSISTANT_LLM_RETRY_BACKOFF_SECONDS": "llm_retry_backoff_seconds",
    "ASSISTANT_SPEND_ALERT_THRESHOLD_USD": "spend_alert_threshold_usd",
    "PORTKEY_API_KEY": "portkey_api_key",
    "PORTKEY_BASE_URL": "portkey_base_url",
    "PORTKEY_VIRTUAL_KEY": "portkey_virtual_key",
    "PORTKEY_PROVIDER": "portkey_provider",
    "ANTHROPIC_API_KEY": "anthropic_api_key",
    "ANTHROPIC_BASE_URL": "anthropic_base_url",
}


def default_server_root() -> Path:
    """Return the Server/ project root directory."""
    return Path(__file__).resolve().parents[2]


def default_data_dir() -> str:
    return str((default_server_root() / "data").resolve())


@dataclass
class Settings:
    """Resolved, validated runtime configuration for the desktop assistant."""

    # Restart-required settings
    data_dir: str = field(default_factory=default_data_dir)
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    workspace_roots: list[str] = field(default_factory=list)
    portkey_base_url: str = ""
    portkey_provider: str = ""
    anthropic_base_url: str = ""

    # Secrets (env / .env only — never persisted to settings.json)
    api_token: str = ""
    portkey_api_key: str = ""
    portkey_virtual_key: str = ""
    anthropic_api_key: str = ""

    # Hot-reloadable settings
    log_level: str = "INFO"
    log_format: str = "both"
    observability_enabled: bool = True
    observability_verbose: bool = False
    retention_days: int = 90
    soft_delete_retention_days: int = 30
    rate_limit_per_minute: int = 120
    max_request_size_bytes: int = 10 * 1024 * 1024

    timezone: str = "Asia/Kolkata"
    locale: str = "en-IN"
    currency: str = "INR"
    date_format: str = "DD/MM/YYYY"
    time_format: str = "24h"
    week_starts_on: str = "Monday"

    active_profile: str = "default"
    tone: str = "friendly-professional"
    verbosity: str = "concise"
    formality: str = "medium"
    persona: str = "executive-assistant"
    language: str = "en-IN"
    notifications: dict[str, str] = field(
        default_factory=lambda: {"reminders": "all", "digest": "daily"}
    )
    quiet_hours: dict[str, Any] = field(
        default_factory=lambda: {"enabled": False, "start": "22:00", "end": "08:00"}
    )
    working_hours: dict[str, Any] = field(
        default_factory=lambda: {
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
            "start": "10:00",
            "end": "18:00",
        }
    )

    default_model: str = "claude-3-5-sonnet-latest"
    fallback_models: list[str] = field(default_factory=list)
    llm_max_retries: int = 2
    llm_retry_backoff_seconds: float = 1.0
    spend_alert_threshold_usd: float = 5.0

    # Provenance (field -> winning source name) — excluded from persistence
    sources: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def paths(self) -> DataPaths:
        return DataPaths.from_root(self.data_dir)

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a copy of all settings with every secret field redacted."""
        data = asdict(self)
        data.pop("sources", None)
        for secret_field in SECRET_FIELDS:
            if data.get(secret_field):
                data[secret_field] = REDACTED_PLACEHOLDER
            else:
                data[secret_field] = ""
        return data

    def to_persistable_dict(self) -> dict[str, Any]:
        """Return non-secret settings safe to write into `<data_dir>/settings.json`."""
        data = asdict(self)
        data.pop("sources", None)
        for secret_field in SECRET_FIELDS:
            data.pop(secret_field, None)
        return data

    def has_llm_key(self) -> bool:
        """Return True if either Portkey or Anthropic key is configured."""
        return bool(self.portkey_api_key or self.anthropic_api_key)

    def field_metadata(self) -> dict[str, dict[str, Any]]:
        """Describe every setting field's mutability and winning source (for API/UI)."""
        meta: dict[str, dict[str, Any]] = {}
        for name in sorted(ALL_KNOWN_FIELDS):
            meta[name] = {
                "hot_reloadable": name in HOT_RELOADABLE_FIELDS,
                "restart_required": name in RESTART_REQUIRED_FIELDS,
                "secret": name in SECRET_FIELDS,
                "source": self.sources.get(name, "default"),
            }
        return meta


def parse_dotenv_file(path: str | Path) -> dict[str, str]:
    """Parse a simple `.env` file using stdlib only (no external dependency)."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        return {}
    result: dict[str, str] = {}
    for line_no, raw_line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise ConfigError(
                f"Malformed line {line_no} in .env file '{target}': missing '='",
                source=f"dotenv:{target.name}:{line_no}",
            )
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] in {'"', "'"}:
            quote = value[0]
            end_idx = value.find(quote, 1)
            if end_idx != -1:
                value = value[1:end_idx]
            else:
                value = value[1:]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        if key:
            result[key] = value
    return result


def _extract_env_settings(
    env: Mapping[str, str], *, source_label: str
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    for env_key, raw_value in env.items():
        if env_key in ENV_TO_FIELD:
            field_name = ENV_TO_FIELD[env_key]
            # Ignore empty strings for optional non-secret env vars so defaults stay intact.
            if raw_value == "" and field_name not in SECRET_FIELDS:
                continue
            extracted[field_name] = validate_setting_field(
                field_name, raw_value, source=f"{source_label}:{env_key}"
            )
    return extracted


def _extract_profile_defaults(profile_data: Mapping[str, Any] | None) -> dict[str, Any]:
    """Map seed/user `profile.json` fields into flat Settings defaults."""
    if not profile_data:
        return {}
    mapped: dict[str, Any] = {}
    if "timezone" in profile_data:
        mapped["timezone"] = profile_data["timezone"]
    if "language" in profile_data:
        mapped["language"] = profile_data["language"]
        mapped["locale"] = profile_data["language"]
    if "week_starts_on" in profile_data:
        mapped["week_starts_on"] = profile_data["week_starts_on"]
    if "working_hours" in profile_data:
        mapped["working_hours"] = profile_data["working_hours"]
    locale_formats = profile_data.get("locale_formats")
    if isinstance(locale_formats, dict):
        if "date" in locale_formats:
            mapped["date_format"] = locale_formats["date"]
        if "time" in locale_formats:
            mapped["time_format"] = locale_formats["time"]
        if "currency" in locale_formats:
            mapped["currency"] = locale_formats["currency"]
    comm = profile_data.get("communication_style")
    if isinstance(comm, dict):
        for key in ("tone", "verbosity", "formality"):
            if key in comm:
                mapped[key] = comm[key]
    return validate_settings_dict(mapped, source="profile")


def load_settings(
    *,
    profile_defaults: Mapping[str, Any] | None = None,
    settings_file: str | Path | None = None,
    dotenv_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
    ensure_dirs: bool = True,
) -> Settings:
    """Resolve settings from all 6 sources in documented precedence order."""
    base = Settings()
    values: dict[str, Any] = base.to_persistable_dict()
    for secret in SECRET_FIELDS:
        values[secret] = ""
    sources: dict[str, str] = {k: "default" for k in ALL_KNOWN_FIELDS}

    # Source 2: user profile defaults
    if profile_defaults:
        for k, v in _extract_profile_defaults(profile_defaults).items():
            values[k] = v
            sources[k] = "profile"

    # Pre-resolve dotenv & env early so ASSISTANT_DATA_DIR determines which settings.json to read
    active_dotenv = (
        Path(dotenv_path) if dotenv_path is not None else default_server_root() / ".env"
    )
    dotenv_raw = parse_dotenv_file(active_dotenv)
    dotenv_values = _extract_env_settings(dotenv_raw, source_label="dotenv")

    process_env = os.environ if env is None else env
    env_values = _extract_env_settings(process_env, source_label="env")

    validated_overrides: dict[str, Any] = {}
    if overrides:
        validated_overrides = validate_settings_dict(dict(overrides), source="override")

    effective_data_dir = (
        validated_overrides.get("data_dir")
        or env_values.get("data_dir")
        or dotenv_values.get("data_dir")
        or values["data_dir"]
    )
    target_settings_file = (
        Path(settings_file).expanduser().resolve()
        if settings_file is not None
        else DataPaths.from_root(effective_data_dir).settings_file
    )

    # Source 3: local settings.json (reject secrets inside JSON to enforce secret hygiene!)
    file_raw, _schema_ver = read_json_file(
        target_settings_file, default=None, unwrap_envelope=True
    )
    if file_raw is not None:
        if not isinstance(file_raw, dict):
            raise ConfigError(
                f"Settings file '{target_settings_file}' must contain a JSON object",
                source=f"file:{target_settings_file.name}",
            )
        leaked_secrets = sorted(set(file_raw.keys()) & SECRET_FIELDS)
        if leaked_secrets:
            raise ConfigError(
                f"Secrets are not allowed in settings file '{target_settings_file.name}': "
                f"{', '.join(leaked_secrets)}. Move them to .env or environment variables.",
                field=leaked_secrets[0],
                source=f"file:{target_settings_file.name}",
            )
        validated_file = validate_settings_dict(
            file_raw, source=f"file:{target_settings_file.name}"
        )
        for k, v in validated_file.items():
            values[k] = v
            sources[k] = f"file:{target_settings_file.name}"

    # Source 4: .env file
    for k, v in dotenv_values.items():
        values[k] = v
        sources[k] = "dotenv"

    # Source 5: process environment variables
    for k, v in env_values.items():
        values[k] = v
        sources[k] = "env"

    # Source 6: explicit per-run overrides
    for k, v in validated_overrides.items():
        values[k] = v
        sources[k] = "override"

    resolved = Settings(**values, sources=sources)
    if ensure_dirs:
        ensure_data_layout(resolved.data_dir)
    return resolved


SettingsListener = Callable[[Settings, dict[str, tuple[Any, Any]]], None]


class SettingsManager:
    """Thread-safe runtime settings manager with atomic hot-reload, undo, and listeners.

    Designed to be called directly by the M3 FastAPI settings endpoints:
      - GET /api/v1/settings         -> manager.export_safe()
      - PATCH /api/v1/settings       -> manager.update(changes)
      - POST /api/v1/settings/reload -> manager.reload()
      - POST /api/v1/settings/undo   -> manager.undo()
    """

    def __init__(
        self,
        initial: Settings,
        *,
        settings_file: str | Path | None = None,
        dotenv_path: str | Path | None = None,
        profile_defaults: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        max_history: int = 20,
    ) -> None:
        self._lock = threading.RLock()
        self._settings = copy.deepcopy(initial)
        self._settings_file = (
            Path(settings_file).expanduser().resolve()
            if settings_file is not None
            else initial.paths.settings_file
        )
        self._dotenv_path = dotenv_path
        self._profile_defaults = dict(profile_defaults) if profile_defaults else None
        self._env = env
        self._max_history = max_history
        self._history: list[Settings] = []
        self._listeners: list[SettingsListener] = []

    def get(self) -> Settings:
        with self._lock:
            return copy.deepcopy(self._settings)

    def add_listener(self, listener: SettingsListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: SettingsListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def update(
        self,
        changes: Mapping[str, Any],
        *,
        persist: bool = True,
        source: str = "runtime_update",
    ) -> dict[str, tuple[Any, Any]]:
        """Atomically validate and apply hot-reloadable setting changes.

        Returns a dict mapping changed field -> (old_value, new_value).
        If any field is unknown, invalid, secret, or restart-required, NO changes are applied.
        """
        if not changes:
            return {}

        with self._lock:
            # Reject secrets being written through runtime updates
            secret_hits = sorted(set(changes.keys()) & SECRET_FIELDS)
            if secret_hits:
                raise ConfigError(
                    f"Secret field(s) cannot be updated at runtime: {', '.join(secret_hits)}. "
                    "Set them via .env or environment variables.",
                    field=secret_hits[0],
                    source=source,
                )

            # Reject unknown/invalid keys first so typos get clear suggestions
            validated = validate_settings_dict(dict(changes), source=source)

            # Reject restart-required fields
            blocked = sorted(set(validated.keys()) & RESTART_REQUIRED_FIELDS)
            if blocked:
                raise RestartRequiredError(blocked)

            old_snapshot = copy.deepcopy(self._settings)
            new_settings = copy.deepcopy(self._settings)
            diff: dict[str, tuple[Any, Any]] = {}

            for key, new_val in validated.items():
                old_val = getattr(new_settings, key)
                if old_val != new_val:
                    setattr(new_settings, key, new_val)
                    new_settings.sources[key] = source
                    diff[key] = (old_val, new_val)

            if not diff:
                return {}

            if persist:
                atomic_write_json(
                    self._settings_file,
                    new_settings.to_persistable_dict(),
                    schema_version=SETTINGS_SCHEMA_VERSION,
                    wrap_envelope=True,
                )

            self._history.append(old_snapshot)
            if len(self._history) > self._max_history:
                self._history.pop(0)
            self._settings = new_settings
            listeners = list(self._listeners)

        for listener in listeners:
            listener(copy.deepcopy(new_settings), dict(diff))
        return diff

    def undo(self, *, persist: bool = True) -> dict[str, tuple[Any, Any]]:
        """Revert the most recent hot-reload update."""
        with self._lock:
            if not self._history:
                return {}
            previous = self._history.pop()
            current = self._settings
            diff: dict[str, tuple[Any, Any]] = {}
            for key in HOT_RELOADABLE_FIELDS:
                old_val = getattr(current, key)
                new_val = getattr(previous, key)
                if old_val != new_val:
                    diff[key] = (old_val, new_val)
            if persist:
                atomic_write_json(
                    self._settings_file,
                    previous.to_persistable_dict(),
                    schema_version=SETTINGS_SCHEMA_VERSION,
                    wrap_envelope=True,
                )
            self._settings = previous
            listeners = list(self._listeners)

        if diff:
            for listener in listeners:
                listener(copy.deepcopy(previous), dict(diff))
        return diff

    def reload(self) -> dict[str, tuple[Any, Any]]:
        """Reload settings.json from disk and apply hot-reloadable changes live."""
        with self._lock:
            current_data_dir = self._settings.data_dir
            current_data_dir_source = self._settings.sources.get("data_dir", "default")
        # If data_dir was supplied as a startup override, preserve it when reloading
        # so we don't falsely treat the startup override as a restart-required change.
        reload_overrides = (
            {"data_dir": current_data_dir}
            if current_data_dir_source == "override"
            else None
        )
        reloaded = load_settings(
            profile_defaults=self._profile_defaults,
            settings_file=self._settings_file,
            dotenv_path=self._dotenv_path,
            env=self._env,
            overrides=reload_overrides,
            ensure_dirs=False,
        )
        with self._lock:
            restart_changes = [
                key
                for key in RESTART_REQUIRED_FIELDS
                if getattr(reloaded, key) != getattr(self._settings, key)
            ]
            if restart_changes:
                raise RestartRequiredError(restart_changes)

            old_snapshot = copy.deepcopy(self._settings)
            diff: dict[str, tuple[Any, Any]] = {}
            for key in HOT_RELOADABLE_FIELDS:
                old_val = getattr(self._settings, key)
                new_val = getattr(reloaded, key)
                if old_val != new_val:
                    diff[key] = (old_val, new_val)

            if not diff:
                return {}

            self._history.append(old_snapshot)
            if len(self._history) > self._max_history:
                self._history.pop(0)
            self._settings = reloaded
            listeners = list(self._listeners)

        for listener in listeners:
            listener(copy.deepcopy(reloaded), dict(diff))
        return diff

    def export_safe(self) -> dict[str, Any]:
        """Return redacted settings + field metadata (safe for APIs and exports)."""
        with self._lock:
            return {
                "schema_version": SETTINGS_SCHEMA_VERSION,
                "settings": self._settings.to_safe_dict(),
                "metadata": self._settings.field_metadata(),
                "can_undo": bool(self._history),
            }
