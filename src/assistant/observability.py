"""Global per-run observability recorder (local JSONL, zero external services).

Layout inside `<data_dir>/observability/`:
    index.jsonl                         # One summary line per run
    runs/<YYYY-MM-DD>/<run_id>.jsonl    # Every recorded event/span belonging to that run
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .config import Settings
from .logging_setup import redact_data, redact_text, register_secret_literals

_CURRENT_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "assistant_current_run_id", default=None
)
_CURRENT_RUN_DATE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "assistant_current_run_date", default=None
)


def current_run_id() -> str | None:
    return _CURRENT_RUN_ID.get()


def _new_run_id() -> str:
    return f"run_{uuid4().hex[:16]}"


@dataclass
class ObservationEntry:
    """Single structured observability record."""

    run_id: str
    entry_id: str
    timestamp: str
    component: str
    operation: str
    status: str  # "ok", "error", "skipped", "cancelled"
    duration_ms: float = 0.0
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error_type: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_json_line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


class _SpanHandle:
    """Mutable handle yielded by `observer.span(...)` so callers can attach cost/tokens/metadata."""

    def __init__(self) -> None:
        self.status: str = "ok"
        self.cost_usd: float | None = None
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.metadata: dict[str, Any] = {}

    def set_cost(
        self,
        cost_usd: float,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        self.cost_usd = float(cost_usd)
        if input_tokens is not None:
            self.input_tokens = int(input_tokens)
        if output_tokens is not None:
            self.output_tokens = int(output_tokens)

    def annotate(self, **kwargs: Any) -> None:
        self.metadata.update(kwargs)


class ObservabilityRecorder:
    """Thread-safe local JSONL observability recorder grouped by run_id."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        enabled: bool = True,
        verbose: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.runs_dir = self.base_dir / "runs"
        self.index_file = self.base_dir / "index.jsonl"
        self.enabled = enabled
        self.verbose = verbose
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._run_files: dict[str, Path] = {}

    def update_flags(self, *, enabled: bool | None = None, verbose: bool | None = None) -> None:
        with self._lock:
            if enabled is not None:
                self.enabled = enabled
            if verbose is not None:
                self.verbose = verbose

    def _resolve_run_file(self, run_id: str, date_str: str | None = None) -> Path:
        if run_id in self._run_files:
            return self._run_files[run_id]
        day = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        day_dir = self.runs_dir / day
        day_dir.mkdir(parents=True, exist_ok=True)
        path = day_dir / f"{run_id}.jsonl"
        self._run_files[run_id] = path
        return path

    def record(
        self,
        component: str,
        operation: str,
        *,
        status: str = "ok",
        duration_ms: float = 0.0,
        cost_usd: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> ObservationEntry | None:
        """Write one redacted observation entry into the active run's JSONL file."""
        if not self.enabled:
            return None

        now = datetime.now(timezone.utc)
        active_run = run_id or _CURRENT_RUN_ID.get() or _new_run_id()
        day = _CURRENT_RUN_DATE.get() if active_run == _CURRENT_RUN_ID.get() else None
        day = day or now.strftime("%Y-%m-%d")

        safe_meta = redact_data(metadata) if metadata else {}
        safe_err = redact_text(error_message) if error_message else None

        entry = ObservationEntry(
            run_id=active_run,
            entry_id=f"obs_{uuid4().hex[:12]}",
            timestamp=now.isoformat(),
            component=component,
            operation=operation,
            status=status,
            duration_ms=round(float(duration_ms), 3),
            cost_usd=round(float(cost_usd), 8) if cost_usd is not None else None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            error_type=error_type,
            error_message=safe_err,
            metadata=safe_meta if isinstance(safe_meta, dict) else {"value": safe_meta},
        )

        with self._lock:
            run_file = self._resolve_run_file(active_run, date_str=day)
            with run_file.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(entry.to_json_line() + "\n")
        return entry

    def _append_index(self, summary: dict[str, Any]) -> None:
        with self._lock:
            self.index_file.parent.mkdir(parents=True, exist_ok=True)
            with self.index_file.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(redact_data(summary), ensure_ascii=False) + "\n")

    @contextmanager
    def run_context(
        self,
        *,
        run_id: str | None = None,
        label: str = "run",
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[str]:
        """Bind a unique run_id for the block and append a summary record to index.jsonl."""
        rid = run_id or _new_run_id()
        started_at = datetime.now(timezone.utc)
        day = started_at.strftime("%Y-%m-%d")
        t0 = time.perf_counter()

        tok_id = _CURRENT_RUN_ID.set(rid)
        tok_date = _CURRENT_RUN_DATE.set(day)
        status = "ok"
        err_type: str | None = None
        err_msg: str | None = None
        try:
            yield rid
        except BaseException as exc:
            status = "error"
            err_type = type(exc).__name__
            err_msg = redact_text(str(exc))
            raise
        finally:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            if self.enabled:
                run_file = self._resolve_run_file(rid, date_str=day)
                self._append_index(
                    {
                        "run_id": rid,
                        "label": label,
                        "started_at": started_at.isoformat(),
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "status": status,
                        "duration_ms": duration_ms,
                        "run_file": str(run_file),
                        "error_type": err_type,
                        "error_message": err_msg,
                        "metadata": redact_data(metadata) if metadata else {},
                    }
                )
            _CURRENT_RUN_ID.reset(tok_id)
            _CURRENT_RUN_DATE.reset(tok_date)

    @contextmanager
    def span(
        self,
        component: str,
        operation: str,
        *,
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> Iterator[_SpanHandle]:
        """Time and record an operation, capturing errors automatically without swallowing them."""
        handle = _SpanHandle()
        if metadata:
            handle.metadata.update(metadata)
        t0 = time.perf_counter()
        err_type: str | None = None
        err_msg: str | None = None
        try:
            yield handle
        except BaseException as exc:
            handle.status = "error"
            err_type = type(exc).__name__
            err_msg = str(exc)
            raise
        finally:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            self.record(
                component=component,
                operation=operation,
                status=handle.status,
                duration_ms=duration_ms,
                cost_usd=handle.cost_usd,
                input_tokens=handle.input_tokens,
                output_tokens=handle.output_tokens,
                error_type=err_type,
                error_message=err_msg,
                metadata=handle.metadata,
                run_id=run_id,
            )

    def read_run(self, run_id: str) -> list[dict[str, Any]]:
        """Locate and return every observation entry belonging to `run_id`."""
        matches = list(self.runs_dir.rglob(f"{run_id}.jsonl"))
        if not matches:
            return []
        entries: list[dict[str, Any]] = []
        for path in matches:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entries.append(json.loads(line))
        return entries

    def list_runs(self) -> list[dict[str, Any]]:
        """Return all summarized runs from index.jsonl."""
        if not self.index_file.exists():
            return []
        items: list[dict[str, Any]] = []
        for line in self.index_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                items.append(json.loads(line))
        return items


_GLOBAL_OBSERVER: ObservabilityRecorder | None = None
_GLOBAL_LOCK = threading.Lock()


def configure_observer(settings: Settings) -> ObservabilityRecorder:
    """Initialize or reconfigure the single global observability recorder."""
    global _GLOBAL_OBSERVER
    register_secret_literals(settings)
    with _GLOBAL_LOCK:
        _GLOBAL_OBSERVER = ObservabilityRecorder(
            settings.paths.observability_dir,
            enabled=settings.observability_enabled,
            verbose=settings.observability_verbose,
        )
        return _GLOBAL_OBSERVER


def get_observer() -> ObservabilityRecorder:
    """Return the global observability recorder (must be configured or defaults to ./data)."""
    global _GLOBAL_OBSERVER
    with _GLOBAL_LOCK:
        if _GLOBAL_OBSERVER is None:
            from .config import default_data_dir

            _GLOBAL_OBSERVER = ObservabilityRecorder(
                Path(default_data_dir()) / "observability"
            )
        return _GLOBAL_OBSERVER


def reset_observer() -> None:
    """Reset the global recorder (primarily for isolated tests)."""
    global _GLOBAL_OBSERVER
    with _GLOBAL_LOCK:
        _GLOBAL_OBSERVER = None


def apply_observability_settings(
    settings: Settings, changed: dict[str, tuple[Any, Any]]
) -> None:
    """SettingsManager listener that updates observability flags live."""
    if "observability_enabled" in changed or "observability_verbose" in changed:
        observer = get_observer()
        observer.update_flags(
            enabled=settings.observability_enabled,
            verbose=settings.observability_verbose,
        )
