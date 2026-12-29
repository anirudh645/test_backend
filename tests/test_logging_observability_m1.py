"""M1 tests for secret/PII redaction, structured logging, per-run observability, and CLI bootstrap."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from assistant.config import SettingsManager, load_settings
from assistant.logging_setup import (
    ROOT_LOGGER_NAME,
    apply_logging_settings,
    configure_logging,
    redact_data,
    redact_text,
)
from assistant.observability import (
    ObservabilityRecorder,
    reset_observer,
)
from main import main as cli_main


def test_redact_text_matches_mixed_seed_patterns_without_breaking_benign_text() -> None:
    sample = "\n".join(
        [
            "Hi, it's Ravi from the courier. Call me back on 98450 22334 or +91 98450 22334.",
            "Please invoice accounts@vendor-nine.example, cc billing.team@vendor-nine.example.",
            "Card on file: 4111 1111 1111 1111, exp 09/27, cvv 123.",
            "Aadhaar (sample): 1234 5678 9012. PAN: ABCDE1234F. Passport: Z1234567.",
            "Use this for the sandbox only: sk-FAKE-9f8e7d6c5b4a39281716. Do not reuse.",
            "AKIAFAKEFAKEFAKE1234 is the dummy access key id in the training slides.",
            "The build is 3.12.4567.8901 as of Tuesday.",
            "Reach Meera at meera.iyer@lumora.example or on 080 5550 0100.",
            "IBAN GB82 WEST 1234 5698 7654 32",
            "Meeting at 10:30 on 26/03.",
            "x-portkey-api-key: pk-secret-header-value",
        ]
    )
    redacted = redact_text(sample)

    for leaked in (
        "98450 22334",
        "accounts@vendor-nine.example",
        "billing.team@vendor-nine.example",
        "4111 1111 1111 1111",
        "cvv 123",
        "1234 5678 9012",
        "ABCDE1234F",
        "Z1234567",
        "sk-FAKE-9f8e7d6c5b4a39281716",
        "AKIAFAKEFAKEFAKE1234",
        "meera.iyer@lumora.example",
        "080 5550 0100",
        "GB82 WEST 1234 5698 7654 32",
        "pk-secret-header-value",
    ):
        assert leaked not in redacted, f"Expected '{leaked}' to be redacted"

    # Benign operational values remain readable for debugging
    assert "3.12.4567.8901" in redacted
    assert "10:30 on 26/03" in redacted


def test_redact_data_masks_sensitive_keys_and_truncates_long_text() -> None:
    payload = {
        "api_key": "super-secret-value",
        "headers": {"x-portkey-api-key": "portkey-secret"},
        "note": "केरल " * 800,
    }
    cleaned = redact_data(payload, max_length=100)
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["headers"]["x-portkey-api-key"] == "[REDACTED]"
    assert "truncated" in cleaned["note"]


def test_logging_outputs_human_and_jsonl_redacted_and_hot_reloads(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = load_settings(
        overrides={"data_dir": str(data_dir), "log_level": "INFO"},
        env={"PORTKEY_API_KEY": "my-real-looking-portkey-key-999"},
    )
    manager = SettingsManager(settings)
    manager.add_listener(apply_logging_settings)
    logger = configure_logging(settings, enable_console=False)

    logger.debug("hidden debug message")
    logger.info("Using key my-real-looking-portkey-key-999 for meera.iyer@lumora.example")

    manager.update({"log_level": "DEBUG"})
    logger.debug("visible debug message after hot reload")

    human_log = (data_dir / "logs" / "assistant.log").read_text(encoding="utf-8")
    assert "my-real-looking-portkey-key-999" not in human_log
    assert "meera.iyer@lumora.example" not in human_log
    assert "hidden debug message" not in human_log
    assert "visible debug message after hot reload" in human_log

    json_lines = (data_dir / "logs" / "assistant.jsonl").read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in json_lines]
    assert all("my-real-looking-portkey-key-999" not in json.dumps(item) for item in parsed)
    assert any(item["level"] == "DEBUG" for item in parsed)

    # Clean up handlers so tmp_path deletes cleanly on Windows
    for handler in list(logging.getLogger(ROOT_LOGGER_NAME).handlers):
        logging.getLogger(ROOT_LOGGER_NAME).removeHandler(handler)
        handler.close()


def test_observability_groups_entries_by_run_and_redacts_metadata(tmp_path: Path) -> None:
    obs_dir = tmp_path / "observability"
    recorder = ObservabilityRecorder(obs_dir)

    with recorder.run_context(run_id="run_test_001", label="unit_test") as rid:
        assert rid == "run_test_001"
        with recorder.span("config", "load", metadata={"api_key": "secret123"}) as s:
            s.set_cost(0.00125, input_tokens=100, output_tokens=50)

        with pytest.raises(RuntimeError, match="boom"):
            with recorder.span("llm", "call", metadata={"prompt": "email me@example.com"}):
                raise RuntimeError("boom sk-FAKE-1234567890abcdef")

    entries = recorder.read_run("run_test_001")
    assert len(entries) == 2
    assert entries[0]["component"] == "config"
    assert entries[0]["cost_usd"] == 0.00125
    assert entries[0]["input_tokens"] == 100
    assert entries[0]["output_tokens"] == 50
    assert entries[0]["metadata"]["api_key"] == "[REDACTED]"

    assert entries[1]["status"] == "error"
    assert entries[1]["error_type"] == "RuntimeError"
    assert "sk-FAKE-1234567890abcdef" not in entries[1]["error_message"]
    assert "me@example.com" not in entries[1]["metadata"]["prompt"]

    runs = recorder.list_runs()
    assert len(runs) == 1
    assert runs[0]["run_id"] == "run_test_001"
    assert runs[0]["status"] == "ok"


def test_cli_main_show_paths_and_per_run_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reset_observer()
    data_dir = tmp_path / "cli_data"
    code = cli_main(
        [
            "--set",
            f"data_dir={data_dir}",
            "--set",
            "log_level=DEBUG",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["settings"]["log_level"] == "DEBUG"
    assert payload["paths"]["observability_dir"].endswith("observability")
    assert payload["run_id"].startswith("run_")

    # Verify CLI wrote its startup run record
    obs_files = list((data_dir / "observability" / "runs").rglob(f"{payload['run_id']}.jsonl"))
    assert len(obs_files) == 1

    # Invalid override exits non-zero with clear message
    bad_code = cli_main(["--set", f"data_dir={data_dir}", "--set", "log_level=NOPE"])
    assert bad_code == 2
    err = capsys.readouterr().err
    assert "log_level" in err

    for handler in list(logging.getLogger(ROOT_LOGGER_NAME).handlers):
        logging.getLogger(ROOT_LOGGER_NAME).removeHandler(handler)
        handler.close()
    reset_observer()
