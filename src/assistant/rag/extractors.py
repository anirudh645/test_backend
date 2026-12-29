"""Multi-format local document text extraction and chunking."""

from __future__ import annotations

import csv
import json
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from ..services.file_inspector import inspect_file


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, _attrs) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip = False
        if tag.lower() in {"p", "br", "div", "li", "h1", "h2", "h3", "tr"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self._parts.append(data.strip() + " ")

    def text(self) -> str:
        return "".join(self._parts).strip()


@dataclass(frozen=True)
class ExtractedDocument:
    status: str  # "ok", "skipped", "failed"
    text: str
    error: str | None = None
    warning: str | None = None


def _extract_docx_text(path: Path) -> str:
    """Extract paragraph text from .docx using stdlib zipfile + XML (no extra dependency)."""
    paragraphs: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    for para in root.findall(".//w:p", ns):
        runs = [t.text for t in para.findall(".//w:t", ns) if t.text]
        if runs:
            paragraphs.append("".join(runs))
    return "\n".join(paragraphs)


def _extract_xlsx_text(path: Path) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sections: list[str] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            rows_text: list[str] = []
            for row in ws.iter_rows(values_only=True):
                if all(cell is None or str(cell).strip() == "" for cell in row):
                    continue  # skip blank rows
                rows_text.append(", ".join("" if c is None else str(c).strip() for c in row))
            if rows_text:
                sections.append(f"Sheet: {name}\n" + "\n".join(rows_text))
    finally:
        wb.close()
    return "\n\n".join(sections)


def _extract_pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = []
    for page in reader.pages:
        txt = page.extract_text() or ""
        if txt.strip():
            pages.append(txt.strip())
    return "\n\n".join(pages)


def _extract_csv_text(path: Path) -> str:
    lines: list[str] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        headers: list[str] = []
        for idx, row in enumerate(reader):
            if not any(cell.strip() for cell in row):
                continue
            if idx == 0:
                headers = [c.strip() for c in row]
                lines.append("Columns: " + ", ".join(headers))
            else:
                if headers:
                    pairs = [f"{headers[i] if i < len(headers) else f'col{i}'}={c.strip()}" for i, c in enumerate(row)]
                    lines.append("; ".join(pairs))
                else:
                    lines.append(", ".join(c.strip() for c in row))
    return "\n".join(lines)


def extract_document(path: str | Path) -> ExtractedDocument:
    """Safely inspect and extract text from supported local document formats."""
    target = Path(path)
    inspection = inspect_file(target)
    if not inspection.safe:
        if inspection.detected_kind in {"empty", "unsupported"}:
            return ExtractedDocument("skipped", "", error=inspection.reason)
        return ExtractedDocument("failed", "", error=inspection.reason)

    ext = target.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp"}:
        return ExtractedDocument(
            "skipped",
            "",
            warning=inspection.warning or "Image file skipped (OCR not enabled).",
        )

    try:
        if ext in {".txt", ".md", ".ics"}:
            return ExtractedDocument("ok", target.read_text(encoding="utf-8"))
        if ext == ".csv":
            return ExtractedDocument("ok", _extract_csv_text(target))
        if ext == ".json":
            parsed = json.loads(target.read_text(encoding="utf-8"))
            return ExtractedDocument("ok", json.dumps(parsed, indent=2, ensure_ascii=False))
        if ext in {".html", ".htm"}:
            parser = _HTMLTextExtractor()
            parser.feed(target.read_text(encoding="utf-8"))
            return ExtractedDocument("ok", parser.text())
        if ext == ".pdf":
            return ExtractedDocument("ok", _extract_pdf_text(target))
        if ext == ".xlsx":
            return ExtractedDocument("ok", _extract_xlsx_text(target))
        if ext == ".docx":
            return ExtractedDocument("ok", _extract_docx_text(target))
        return ExtractedDocument("skipped", "", error=f"No extractor for extension '{ext}'.")
    except Exception as exc:
        return ExtractedDocument("failed", "", error=f"{type(exc).__name__}: {exc}")


def chunk_text(text: str, *, max_chars: int = 800, overlap_chars: int = 120) -> list[str]:
    """Split text into overlapping chunks preferring paragraph boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(length, start + max_chars)
        if end < length:
            split_pos = cleaned.rfind("\n\n", start, end)
            if split_pos == -1 or split_pos <= start + max_chars // 3:
                split_pos = cleaned.rfind("\n", start, end)
            if split_pos == -1 or split_pos <= start + max_chars // 3:
                split_pos = cleaned.rfind(" ", start, end)
            if split_pos > start:
                end = split_pos
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap_chars, start + 1)
    return chunks
