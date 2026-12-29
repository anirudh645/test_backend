"""User-defined filesystem access boundary (core security invariant for M3, M6, M8, M9).

Every file read, write, list, search, or move must pass through `WorkspaceSandbox`.
Canonical resolution prevents `..` traversal, symlink escapes, and prefix collisions
(e.g. `files/workspace-old/` is NEVER allowed when only `files/workspace/` is permitted).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable


class AccessDeniedError(PermissionError):
    """Raised uniformly when a path falls outside the user's allowed workspace roots.

    Intentionally avoids disclosing whether the target file exists.
    """

    def __init__(self, requested: str = "") -> None:
        self.requested = requested
        super().__init__(
            "Access denied: the requested path is outside the allowed workspace boundaries."
        )


class WorkspaceSandbox:
    """Enforces canonical containment inside user-configured root folders."""

    def __init__(self, allowed_roots: Iterable[str | Path]) -> None:
        resolved_roots: list[Path] = []
        for root in allowed_roots:
            if not str(root).strip():
                continue
            p = Path(root).expanduser().resolve()
            if p not in resolved_roots:
                resolved_roots.append(p)
        self._roots: tuple[Path, ...] = tuple(resolved_roots)

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        return self._roots

    def is_configured(self) -> bool:
        return bool(self._roots)

    def _is_within_any_root(self, candidate: Path) -> bool:
        for root in self._roots:
            try:
                candidate.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def resolve(self, path: str | Path, *, root_index: int = 0) -> Path:
        """Resolve `path` strictly within allowed roots, or raise AccessDeniedError.

        Relative paths resolve against `allowed_roots[root_index]`.
        Absolute paths are accepted only if their resolved target (following symlinks)
        lies strictly inside one of `allowed_roots`.
        """
        if not self._roots:
            raise AccessDeniedError(str(path))
        if root_index < 0 or root_index >= len(self._roots):
            raise AccessDeniedError(str(path))

        raw_str = str(path)
        if "\x00" in raw_str:
            raise AccessDeniedError(raw_str)

        p = Path(raw_str).expanduser()
        candidate = p if p.is_absolute() else (self._roots[root_index] / p)
        try:
            # Resolve symlinks AND .. segments canonically before checking containment
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise AccessDeniedError(raw_str) from exc

        # On Windows, normalize case before containment checks
        if os.name == "nt":
            resolved_norm = Path(os.path.normcase(str(resolved)))
            roots_norm = [Path(os.path.normcase(str(r))) for r in self._roots]
            for root_n in roots_norm:
                try:
                    resolved_norm.relative_to(root_n)
                    return resolved
                except ValueError:
                    continue
            raise AccessDeniedError(raw_str)

        if not self._is_within_any_root(resolved):
            raise AccessDeniedError(raw_str)
        return resolved

    def is_allowed(self, path: str | Path, *, root_index: int = 0) -> bool:
        try:
            self.resolve(path, root_index=root_index)
            return True
        except AccessDeniedError:
            return False

    def relative_display(self, path: Path) -> str:
        """Return a safe workspace-relative display path (never exposing unrelated host paths)."""
        resolved = path.resolve(strict=False)
        for root in self._roots:
            try:
                return resolved.relative_to(root).as_posix()
            except ValueError:
                continue
        raise AccessDeniedError(str(path))
