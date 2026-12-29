"""Local data directory layout, atomic file persistence, and migration helpers."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_SUBDIRS: tuple[str, ...] = (
    "db",
    "logs",
    "observability",
    "observability/runs",
    "vector_store",
    "uploads",
    "exports",
    "backups",
    "cache",
)

ENVELOPE_SCHEMA_VERSION = 1


class StorageError(RuntimeError):
    """Raised when local storage initialization, read/write, or migration fails."""


@dataclass(frozen=True)
class DataPaths:
    """Resolved paths inside the user-selected local data directory."""

    root: Path
    settings_file: Path
    db_dir: Path
    logs_dir: Path
    observability_dir: Path
    observability_runs_dir: Path
    observability_index_file: Path
    vector_store_dir: Path
    uploads_dir: Path
    exports_dir: Path
    backups_dir: Path
    cache_dir: Path

    @classmethod
    def from_root(cls, root: str | Path) -> "DataPaths":
        resolved = Path(root).expanduser().resolve()
        obs_dir = resolved / "observability"
        return cls(
            root=resolved,
            settings_file=resolved / "settings.json",
            db_dir=resolved / "db",
            logs_dir=resolved / "logs",
            observability_dir=obs_dir,
            observability_runs_dir=obs_dir / "runs",
            observability_index_file=obs_dir / "index.jsonl",
            vector_store_dir=resolved / "vector_store",
            uploads_dir=resolved / "uploads",
            exports_dir=resolved / "exports",
            backups_dir=resolved / "backups",
            cache_dir=resolved / "cache",
        )

    def as_dict(self) -> dict[str, str]:
        return {
            "data_dir": str(self.root),
            "settings_file": str(self.settings_file),
            "db_dir": str(self.db_dir),
            "logs_dir": str(self.logs_dir),
            "observability_dir": str(self.observability_dir),
            "observability_runs_dir": str(self.observability_runs_dir),
            "observability_index_file": str(self.observability_index_file),
            "vector_store_dir": str(self.vector_store_dir),
            "uploads_dir": str(self.uploads_dir),
            "exports_dir": str(self.exports_dir),
            "backups_dir": str(self.backups_dir),
            "cache_dir": str(self.cache_dir),
        }


def ensure_data_layout(root: str | Path) -> DataPaths:
    """Create the local data directory layout and verify it is writable."""
    paths = DataPaths.from_root(root)
    try:
        paths.root.mkdir(parents=True, exist_ok=True)
        for rel in DATA_SUBDIRS:
            (paths.root / rel).mkdir(parents=True, exist_ok=True)
        _verify_writable(paths.root)
    except OSError as exc:
        raise StorageError(
            f"Local data directory '{paths.root}' is not writable: {exc}"
        ) from exc
    return paths


def _verify_writable(directory: Path) -> None:
    fd, tmp_path = tempfile.mkstemp(prefix=".write_check_", dir=directory)
    try:
        os.close(fd)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def atomic_write_text(path: str | Path, content: str, encoding: str = "utf-8") -> Path:
    """Write text atomically using a temporary file in the same directory + os.replace."""
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
        )
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise StorageError(f"Failed to write '{target}': {exc}") from exc
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    schema_version: int = ENVELOPE_SCHEMA_VERSION,
    wrap_envelope: bool = False,
) -> Path:
    """Atomically write JSON data with optional versioned envelope for evolution."""
    data = payload
    if wrap_envelope:
        data = {
            "schema_version": schema_version,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "data": payload,
        }
    serialized = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    return atomic_write_text(path, serialized, encoding="utf-8")


def read_json_file(
    path: str | Path,
    *,
    default: Any = None,
    unwrap_envelope: bool = False,
) -> Any:
    """Read UTF-8 JSON file, returning `default` if absent.

    If `unwrap_envelope` is True and the file contains a versioned envelope
    (`{"schema_version": ..., "data": ...}`), returns `(data, schema_version)`.
    """
    target = Path(path).expanduser().resolve()
    if not target.exists():
        return (default, ENVELOPE_SCHEMA_VERSION) if unwrap_envelope else default
    try:
        raw = target.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise StorageError(f"Failed to read valid JSON from '{target}': {exc}") from exc

    if unwrap_envelope:
        if isinstance(parsed, dict) and "schema_version" in parsed and "data" in parsed:
            return parsed["data"], int(parsed["schema_version"])
        return parsed, 1
    return parsed


def migrate_data_dir(
    source_dir: str | Path,
    target_dir: str | Path,
    *,
    overwrite: bool = False,
) -> DataPaths:
    """Copy all local assistant data safely to a new location (e.g. an external drive).

    Preserves directory structure and file timestamps, verifies target writability,
    and leaves `source_dir` intact so the user can confirm before deleting the old copy.
    """
    src = Path(source_dir).expanduser().resolve()
    dst = Path(target_dir).expanduser().resolve()

    if not src.exists():
        raise StorageError(f"Source data directory does not exist: '{src}'")
    if src == dst:
        return ensure_data_layout(dst)
    try:
        dst.relative_to(src)
        raise StorageError(
            f"Target data directory '{dst}' cannot be inside source directory '{src}'."
        )
    except ValueError:
        pass

    if dst.exists() and any(dst.iterdir()) and not overwrite:
        raise StorageError(
            f"Target data directory '{dst}' is not empty. Pass overwrite=True to merge."
        )

    dst_paths = ensure_data_layout(dst)
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True, copy_function=shutil.copy2)
    except OSError as exc:
        raise StorageError(
            f"Failed to copy local data from '{src}' to '{dst}': {exc}"
        ) from exc
    return dst_paths
