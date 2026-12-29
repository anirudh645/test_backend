"""Sandboxed file service — every operation is confined strictly to WorkspaceSandbox."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..storage import atomic_write_text
from .sandbox import AccessDeniedError, WorkspaceSandbox


@dataclass(frozen=True)
class FileEntry:
    path: str
    name: str
    is_dir: bool
    size_bytes: int
    modified_at: str


class FileService:
    """Safe local file operations handling Unicode, accents, spaces, and long chains."""

    def __init__(self, sandbox: WorkspaceSandbox) -> None:
        self._sandbox = sandbox

    @property
    def sandbox(self) -> WorkspaceSandbox:
        return self._sandbox

    def list_dir(
        self,
        path: str = ".",
        *,
        include_hidden: bool = False,
        recursive: bool = False,
        root_index: int = 0,
    ) -> list[FileEntry]:
        target = self._sandbox.resolve(path, root_index=root_index)
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError("Directory not found inside workspace.")
        iterator = target.rglob("*") if recursive else target.iterdir()
        entries: list[FileEntry] = []
        for item in sorted(iterator, key=lambda p: p.as_posix().lower()):
            # Re-verify each child so a symlink pointing outside cannot sneak into listings
            if not self._sandbox.is_allowed(item):
                continue
            if not include_hidden and item.name.startswith("."):
                continue
            stat = item.stat()
            entries.append(
                FileEntry(
                    path=self._sandbox.relative_display(item),
                    name=item.name,
                    is_dir=item.is_dir(),
                    size_bytes=stat.st_size if item.is_file() else 0,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                )
            )
        return entries

    def read_text(self, path: str, *, encoding: str = "utf-8", root_index: int = 0) -> str:
        target = self._sandbox.resolve(path, root_index=root_index)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("File not found inside workspace.")
        return target.read_text(encoding=encoding)

    def write_text(
        self, path: str, content: str, *, encoding: str = "utf-8", root_index: int = 0
    ) -> FileEntry:
        target = self._sandbox.resolve(path, root_index=root_index)
        atomic_write_text(target, content, encoding=encoding)
        stat = target.stat()
        return FileEntry(
            path=self._sandbox.relative_display(target),
            name=target.name,
            is_dir=False,
            size_bytes=stat.st_size,
            modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        )

    def delete_file(self, path: str, *, root_index: int = 0) -> None:
        target = self._sandbox.resolve(path, root_index=root_index)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("File not found inside workspace.")
        target.unlink()

    def move(self, source: str, destination: str) -> FileEntry:
        src = self._sandbox.resolve(source)
        dst = self._sandbox.resolve(destination)
        if not src.exists():
            raise FileNotFoundError("Source path not found inside workspace.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.replace(dst)
        stat = dst.stat()
        return FileEntry(
            path=self._sandbox.relative_display(dst),
            name=dst.name,
            is_dir=dst.is_dir(),
            size_bytes=stat.st_size if dst.is_file() else 0,
            modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        )

    def ensure_allowed(self, path: str) -> Path:
        if not self._sandbox.is_allowed(path):
            raise AccessDeniedError(path)
        return self._sandbox.resolve(path)
