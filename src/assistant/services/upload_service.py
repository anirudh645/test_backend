"""Resumable chunked file upload service with SHA-256 verification and safety inspection."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

from ..domain import new_id
from ..repositories.jobs_uploads import JobsUploadsRepository
from .file_inspector import ALLOWED_EXTENSIONS, inspect_file
from .progress import ProgressHub


class UploadError(RuntimeError):
    """Raised when an upload offset, checksum, or lifecycle operation is invalid."""


class UploadService:
    """Supports interrupted/resumed uploads verified by file_inspector before acceptance."""

    def __init__(
        self,
        uploads_dir: str | Path,
        repo: JobsUploadsRepository,
        progress: ProgressHub,
    ) -> None:
        self._uploads_dir = Path(uploads_dir).expanduser().resolve()
        self._staging_dir = self._uploads_dir / ".staging"
        self._uploads_dir.mkdir(parents=True, exist_ok=True)
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        self._repo = repo
        self._progress = progress

    def _safe_filename(self, filename: str) -> str:
        # Strip any directory segments to prevent path injection
        clean = Path(filename).name.strip()
        if not clean or clean in {".", ".."}:
            raise UploadError("Invalid upload filename.")
        return clean

    async def start(
        self,
        *,
        filename: str,
        expected_size: int,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        safe_name = self._safe_filename(filename)
        ext = Path(safe_name).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise UploadError(
                f"Unsupported file extension '{ext or '(none)'}'. Upload blocked before transfer."
            )
        if expected_size < 0:
            raise UploadError("expected_size cannot be negative.")
        upload_id = new_id("upl")
        temp_path = self._staging_dir / f"{upload_id}.part"
        temp_path.write_bytes(b"")
        session = await self._repo.create_upload(
            upload_id=upload_id,
            filename=safe_name,
            expected_size=expected_size,
            expected_sha256=expected_sha256.lower() if expected_sha256 else None,
            temp_path=str(temp_path),
        )
        await self._progress.publish(
            channel="upload",
            item_id=upload_id,
            status="uploading",
            progress=0.0,
            message=f"Started upload {safe_name}",
        )
        return session

    async def upload_chunk(
        self, upload_id: str, *, offset: int, data: bytes
    ) -> dict[str, Any]:
        raw = await self._repo.get_upload_raw(upload_id)
        if raw is None:
            raise FileNotFoundError(f"Upload session '{upload_id}' not found.")
        if raw.status != "uploading":
            raise UploadError(f"Upload '{upload_id}' is already {raw.status}.")
        if offset != raw.received_bytes:
            raise UploadError(
                f"Offset mismatch: expected {raw.received_bytes}, got {offset}. "
                "Resume from received_bytes."
            )
        temp_path = Path(raw.temp_path)
        with temp_path.open("ab") as handle:
            handle.write(data)
        new_received = raw.received_bytes + len(data)
        updated = await self._repo.update_upload(upload_id, received_bytes=new_received)
        frac = (new_received / raw.expected_size) if raw.expected_size > 0 else 1.0
        await self._progress.publish(
            channel="upload",
            item_id=upload_id,
            status="uploading",
            progress=min(0.99, frac),
            message=f"Received {new_received}/{raw.expected_size} bytes",
        )
        return updated  # type: ignore[return-value]

    async def complete(self, upload_id: str) -> dict[str, Any]:
        raw = await self._repo.get_upload_raw(upload_id)
        if raw is None:
            raise FileNotFoundError(f"Upload session '{upload_id}' not found.")
        if raw.status != "uploading":
            raise UploadError(f"Upload '{upload_id}' is already {raw.status}.")
        temp_path = Path(raw.temp_path)

        if raw.expected_size != raw.received_bytes:
            raise UploadError(
                f"Incomplete upload: received {raw.received_bytes} of {raw.expected_size} bytes."
            )

        if raw.expected_sha256:
            actual_sha = hashlib.sha256(temp_path.read_bytes()).hexdigest().lower()
            if actual_sha != raw.expected_sha256:
                temp_path.unlink(missing_ok=True)
                rejected = await self._repo.update_upload(
                    upload_id,
                    status="rejected",
                    inspection={"safe": False, "reason": "SHA-256 checksum mismatch."},
                )
                await self._progress.publish(
                    channel="upload", item_id=upload_id, status="rejected", message="Checksum mismatch"
                )
                return rejected  # type: ignore[return-value]

        inspection = inspect_file(temp_path, original_filename=raw.filename)
        if not inspection.safe:
            temp_path.unlink(missing_ok=True)
            rejected = await self._repo.update_upload(
                upload_id,
                status="rejected",
                inspection=inspection.as_dict(),
            )
            await self._progress.publish(
                channel="upload",
                item_id=upload_id,
                status="rejected",
                message=inspection.reason,
            )
            return rejected  # type: ignore[return-value]

        final_path = self._uploads_dir / f"{upload_id}_{raw.filename}"
        shutil.move(str(temp_path), str(final_path))
        completed = await self._repo.update_upload(
            upload_id,
            status="completed",
            final_path=str(final_path),
            inspection=inspection.as_dict(),
        )
        await self._progress.publish(
            channel="upload",
            item_id=upload_id,
            status="completed",
            progress=1.0,
            message=f"Upload verified and saved: {raw.filename}",
        )
        return completed  # type: ignore[return-value]

    async def cancel(self, upload_id: str) -> dict[str, Any]:
        raw = await self._repo.get_upload_raw(upload_id)
        if raw is None:
            raise FileNotFoundError(f"Upload session '{upload_id}' not found.")
        Path(raw.temp_path).unlink(missing_ok=True)
        cancelled = await self._repo.update_upload(upload_id, status="cancelled")
        await self._progress.publish(
            channel="upload", item_id=upload_id, status="cancelled", message="Upload cancelled"
        )
        return cancelled  # type: ignore[return-value]

    async def get(self, upload_id: str) -> dict[str, Any] | None:
        return await self._repo.get_upload(upload_id)
