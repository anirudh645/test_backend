"""File safety inspector checking extension allow-list, emptiness, and magic bytes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".csv",
        ".json",
        ".html",
        ".htm",
        ".xml",
        ".ics",
        ".pdf",
        ".docx",
        ".xlsx",
        ".pptx",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".svg",
        ".zip",
    }
)

# Magic signatures
_EXECUTABLE_MAGICS: tuple[bytes, ...] = (
    b"MZ",          # Windows PE/EXE/DLL
    b"\x7fELF",     # Linux ELF
    b"\xfe\xed\xfa", # Mach-O
    b"\xcf\xfa\xed\xfe",
)
_PDF_MAGIC = b"%PDF-"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_ZIP_MAGIC = b"PK\x03\x04"

# Office Open XML formats are ZIP containers under the hood
_ZIP_BACKED_EXTS = frozenset({".docx", ".xlsx", ".pptx", ".zip"})
_TEXT_EXTS = frozenset({".txt", ".md", ".csv", ".json", ".html", ".htm", ".xml", ".ics", ".svg"})


@dataclass(frozen=True)
class InspectionResult:
    safe: bool
    detected_kind: str
    reason: str
    size_bytes: int
    extension: str
    warning: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "safe": self.safe,
            "detected_kind": self.detected_kind,
            "reason": self.reason,
            "size_bytes": self.size_bytes,
            "extension": self.extension,
            "warning": self.warning,
        }


def inspect_file(path: str | Path, *, original_filename: str | None = None) -> InspectionResult:
    """Inspect a file without trusting its extension alone.

    Catches disguised executables, broken/fake PDFs, empty files, and unsupported types
    (matching the edge cases in `documents/misc/`).
    """
    target = Path(path)
    name = original_filename or target.name
    ext = Path(name).suffix.lower()

    if not target.exists() or not target.is_file():
        return InspectionResult(False, "missing", "File does not exist.", 0, ext)

    size = target.stat().st_size
    if size == 0:
        return InspectionResult(False, "empty", "File is empty (0 bytes).", 0, ext)

    if ext not in ALLOWED_EXTENSIONS:
        return InspectionResult(
            False,
            "unsupported",
            f"Unsupported file extension '{ext or '(none)'}'.",
            size,
            ext,
        )

    header = target.read_bytes()[:64]

    # Always reject disguised executables regardless of extension
    for sig in _EXECUTABLE_MAGICS:
        if header.startswith(sig):
            return InspectionResult(
                False,
                "executable",
                "Disguised executable signature detected.",
                size,
                ext,
            )

    if ext == ".pdf":
        if not header.startswith(_PDF_MAGIC):
            return InspectionResult(
                False,
                "corrupt_pdf",
                "Invalid or broken PDF header (missing %PDF- signature).",
                size,
                ext,
            )
        return InspectionResult(True, "pdf", "Valid PDF header.", size, ext)

    if ext == ".png":
        if not header.startswith(_PNG_MAGIC):
            return InspectionResult(
                False,
                "mismatch",
                "File extension is .png but content does not match PNG magic bytes.",
                size,
                ext,
            )
        return InspectionResult(
            True,
            "png",
            "Valid PNG image.",
            size,
            ext,
            warning="Scanned image; OCR is not enabled by default, text indexing may be skipped.",
        )

    if ext in {".jpg", ".jpeg"}:
        if not header.startswith(_JPEG_MAGIC):
            return InspectionResult(
                False,
                "mismatch",
                "File extension is JPEG but content does not match JPEG magic bytes.",
                size,
                ext,
            )
        return InspectionResult(True, "jpeg", "Valid JPEG image.", size, ext)

    if ext in _ZIP_BACKED_EXTS:
        if not header.startswith(_ZIP_MAGIC):
            return InspectionResult(
                False,
                "mismatch",
                f"File extension is '{ext}' but content is not a valid ZIP/Office archive.",
                size,
                ext,
            )
        return InspectionResult(True, "zip_container", "Valid ZIP/Office container.", size, ext)

    if ext in _TEXT_EXTS:
        # Reject files containing NUL bytes masquerading as text
        if b"\x00" in target.read_bytes()[:4096]:
            return InspectionResult(
                False,
                "binary_as_text",
                f"File extension is '{ext}' but content appears to be binary.",
                size,
                ext,
            )
        try:
            target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return InspectionResult(
                False,
                "encoding_error",
                "Text file is not valid UTF-8.",
                size,
                ext,
            )
        return InspectionResult(True, "text", "Valid UTF-8 text file.", size, ext)

    return InspectionResult(True, "unknown_allowed", "Allowed file type.", size, ext)
