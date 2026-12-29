"""Bootstrap entry point for the Local Desktop Assistant backend."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

# Ensure `src/` is importable when executed directly as `python src/main.py`.
_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from assistant.config import SettingsManager, load_settings  # noqa: E402
from assistant.config_validation import ConfigError  # noqa: E402
from assistant.logging_setup import apply_logging_settings, configure_logging  # noqa: E402
from assistant.observability import (  # noqa: E402
    ObservabilityRecorder,
    apply_observability_settings,
    configure_observer,
)


def bootstrap(
    *,
    overrides: Mapping[str, Any] | None = None,
    dotenv_path: str | Path | None = None,
    settings_file: str | Path | None = None,
    profile_defaults: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    enable_console_logging: bool = True,
) -> tuple[SettingsManager, ObservabilityRecorder]:
    """Load settings, initialize data folders, logging, and global observability."""
    settings = load_settings(
        profile_defaults=profile_defaults,
        settings_file=settings_file,
        dotenv_path=dotenv_path,
        env=env,
        overrides=overrides,
        ensure_dirs=True,
    )
    manager = SettingsManager(
        settings,
        settings_file=settings_file,
        dotenv_path=dotenv_path,
        profile_defaults=profile_defaults,
        env=env,
    )
    logger = configure_logging(settings, enable_console=enable_console_logging)
    observer = configure_observer(settings)
    manager.add_listener(apply_logging_settings)
    manager.add_listener(apply_observability_settings)

    paths = settings.paths
    logger.info(
        "Assistant foundation initialized | data_dir=%s | logs=%s | observability=%s",
        paths.root,
        paths.logs_dir,
        paths.observability_dir,
    )
    return manager, observer


def _parse_overrides(pairs: Sequence[str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ConfigError(
                f"Invalid --set argument '{pair}': expected key=value",
                source="cli",
            )
        key, raw_value = pair.split("=", 1)
        overrides[key.strip()] = raw_value.strip()
    return overrides


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="desktop-assistant",
        description="Local-first desktop assistant backend (M1 Foundation CLI).",
    )
    parser.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Override a setting for this run only (without editing any file).",
    )
    parser.add_argument(
        "--dotenv",
        dest="dotenv_path",
        default=None,
        help="Path to an alternate .env file.",
    )
    parser.add_argument(
        "--show-paths",
        action="store_true",
        help="Print data, logs, and observability folder locations and exit.",
    )
    args = parser.parse_args(argv)

    try:
        overrides = _parse_overrides(args.overrides)
        manager, observer = bootstrap(
            overrides=overrides,
            dotenv_path=args.dotenv_path,
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    settings = manager.get()
    with observer.run_context(label="cli_startup") as run_id:
        with observer.span("bootstrap", "inspect_runtime") as span:
            span.annotate(
                timezone=settings.timezone,
                log_level=settings.log_level,
                llm_key_configured=settings.has_llm_key(),
            )
        payload: dict[str, Any] = {
            "run_id": run_id,
            "paths": settings.paths.as_dict(),
        }
        if not args.show_paths:
            payload["settings"] = settings.to_safe_dict()
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
