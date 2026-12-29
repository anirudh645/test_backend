"""M1 tests for multi-source settings, validation, hot-reload, undo, and secret hygiene."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from assistant.config import (
    REDACTED_PLACEHOLDER,
    SettingsManager,
    load_settings,
    parse_dotenv_file,
)
from assistant.config_validation import ConfigError, RestartRequiredError
from assistant.storage import atomic_write_json


def test_settings_precedence_all_six_sources(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings_file = data_dir / "settings.json"
    dotenv_file = tmp_path / ".env"

    profile = {
        "timezone": "Asia/Kolkata",
        "language": "en-IN",
        "communication_style": {
            "tone": "friendly-professional",
            "verbosity": "detailed",
            "formality": "high",
        },
    }
    atomic_write_json(
        settings_file,
        {
            "tone": "neutral",
            "verbosity": "normal",
            "retention_days": 30,
        },
        wrap_envelope=True,
    )
    dotenv_file.write_text(
        "\n".join(
            [
                "# local dev config",
                f"ASSISTANT_DATA_DIR={data_dir}",
                "ASSISTANT_VERBOSITY=concise",
                "ASSISTANT_RETENTION_DAYS=60",
                "PORTKEY_API_KEY=pk-test-fake-key-123456",
            ]
        ),
        encoding="utf-8",
    )
    env = {
        "ASSISTANT_RETENTION_DAYS": "120",
        "ASSISTANT_LOG_LEVEL": "DEBUG",
    }
    overrides = {
        "log_level": "WARNING",
        "tone": "direct",
    }

    s = load_settings(
        profile_defaults=profile,
        dotenv_path=dotenv_file,
        env=env,
        overrides=overrides,
    )

    assert s.formality == "high"
    assert s.sources["formality"] == "profile"

    assert s.verbosity == "concise"
    assert s.sources["verbosity"] == "dotenv"

    assert s.retention_days == 120
    assert s.sources["retention_days"] == "env"

    assert s.log_level == "WARNING"
    assert s.sources["log_level"] == "override"

    assert s.tone == "direct"
    assert s.sources["tone"] == "override"

    assert s.portkey_api_key == "pk-test-fake-key-123456"
    assert s.has_llm_key() is True
    assert s.to_safe_dict()["portkey_api_key"] == REDACTED_PLACEHOLDER
    assert "portkey_api_key" not in s.to_persistable_dict()


def test_typo_and_invalid_values_raise_clear_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="log_level"):
        load_settings(
            overrides={"data_dir": str(tmp_path / "d"), "log_levl": "INFO"},
        )

    with pytest.raises(ConfigError, match="Unknown IANA timezone"):
        load_settings(
            overrides={"data_dir": str(tmp_path / "d"), "timezone": "Mars/Olympus"},
        )

    with pytest.raises(ConfigError, match="Invalid log_level"):
        load_settings(
            overrides={"data_dir": str(tmp_path / "d"), "log_level": "LOUD"},
        )

    with pytest.raises(ConfigError, match="api_port"):
        load_settings(
            overrides={"data_dir": str(tmp_path / "d"), "api_port": 99999},
        )


def test_secret_inside_settings_json_is_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    atomic_write_json(
        data_dir / "settings.json",
        {"portkey_api_key": "should-never-be-here"},
        wrap_envelope=True,
    )
    with pytest.raises(ConfigError, match="Secrets are not allowed"):
        load_settings(overrides={"data_dir": str(data_dir)}, env={})


def test_dotenv_parser_handles_quotes_comments_and_export(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "",
                "# comment",
                'export ASSISTANT_TIMEZONE="Asia/Kolkata"',
                "ASSISTANT_TONE='friendly' # inline note",
                "PORTKEY_API_KEY=pk-fake-1234",
            ]
        ),
        encoding="utf-8",
    )
    parsed = parse_dotenv_file(env_file)
    assert parsed["ASSISTANT_TIMEZONE"] == "Asia/Kolkata"
    assert parsed["ASSISTANT_TONE"] == "friendly"
    assert parsed["PORTKEY_API_KEY"] == "pk-fake-1234"


def test_hot_reload_update_undo_and_restart_required_enforcement(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    initial = load_settings(overrides={"data_dir": str(data_dir)}, env={})
    manager = SettingsManager(initial, env={})

    events: list[dict[str, tuple]] = []
    manager.add_listener(lambda _s, diff: events.append(diff))

    diff = manager.update(
        {
            "log_level": "DEBUG",
            "tone": "neutral",
            "quiet_hours": {"enabled": True, "start": "21:00", "end": "07:00"},
        }
    )
    assert diff["log_level"] == ("INFO", "DEBUG")
    assert manager.get().tone == "neutral"
    assert manager.get().quiet_hours == {"enabled": True, "start": "21:00", "end": "07:00"}
    assert len(events) == 1

    # Persisted settings.json must NOT contain any secrets
    raw_saved = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    assert raw_saved["schema_version"] == 1
    assert "portkey_api_key" not in raw_saved["data"]
    assert "api_token" not in raw_saved["data"]

    # Restart-required field is rejected without changing anything
    with pytest.raises(RestartRequiredError, match="data_dir"):
        manager.update({"tone": "direct", "data_dir": str(tmp_path / "other")})
    assert manager.get().tone == "neutral"

    # Invalid value in multi-field update is atomic (neither field applied)
    with pytest.raises(ConfigError):
        manager.update({"tone": "warm", "retention_days": -5})
    assert manager.get().tone == "neutral"

    # Secret update via runtime API is forbidden
    with pytest.raises(ConfigError, match="Secret field"):
        manager.update({"portkey_api_key": "sk-bad"})

    # Undo reverts cleanly
    undo_diff = manager.undo()
    assert undo_diff["log_level"] == ("DEBUG", "INFO")
    assert manager.get().tone == "friendly-professional"


def test_reload_from_disk_picks_up_hot_changes_and_blocks_restart_changes(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    initial = load_settings(overrides={"data_dir": str(data_dir)}, env={})
    manager = SettingsManager(initial, env={})

    atomic_write_json(
        data_dir / "settings.json",
        {"log_level": "ERROR", "verbosity": "minimal"},
        wrap_envelope=True,
    )
    diff = manager.reload()
    assert diff["log_level"] == ("INFO", "ERROR")
    assert manager.get().verbosity == "minimal"

    # Changing restart-required field on disk raises RestartRequiredError on live reload
    atomic_write_json(
        data_dir / "settings.json",
        {"api_port": 9123},
        wrap_envelope=True,
    )
    with pytest.raises(RestartRequiredError, match="api_port"):
        manager.reload()
