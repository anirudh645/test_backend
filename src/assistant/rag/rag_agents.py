"""Document QA, multi-document research, and deterministic tabular assistants."""

from __future__ import annotations

import csv
from dataclasses import asdict
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from ..llm.gateway import LLMGateway
from ..services.sandbox import WorkspaceSandbox
from .knowledge_service import KnowledgeService, detect_contradictions


class DocumentQAAssistant:
    """Answers questions over indexed documents with citations, contradictions, and honest 'not found'."""

    def __init__(self, knowledge: KnowledgeService, gateway: LLMGateway) -> None:
        self._knowledge = knowledge
        self._gateway = gateway

    async def answer(
        self,
        question: str,
        *,
        top_k: int = 5,
        allowed_groups: list[str] | None = None,
        max_sensitivity: str | None = None,
    ) -> dict[str, Any]:
        chunks = await self._knowledge.hybrid_retrieve(
            question,
            top_k=top_k,
            allowed_groups=allowed_groups,
            max_sensitivity=max_sensitivity,
        )
        if not chunks:
            return {
                "answer": "I could not find relevant information for that question in the permitted documents.",
                "grounded": False,
                "sources": [],
                "contradictions": [],
            }

        contradictions = detect_contradictions(chunks)
        context_block = "\n\n".join(
            f"[Source: {c.rel_path} | {c.explanation}]\n{c.content}" for c in chunks
        )
        contra_note = ""
        if contradictions:
            contra_note = "\n\nNote these contradictions explicitly in your answer:\n" + "\n".join(
                f"- {f.source_a} vs {f.source_b}: {f.reason}" for f in contradictions
            )

        messages = [
            SystemMessage(
                content=(
                    "Answer strictly from the provided local document sources. "
                    "Cite sources as [Source: path]. If the sources do not contain the answer, say so explicitly."
                )
            ),
            HumanMessage(content=f"Question: {question}\n\n{context_block}{contra_note}"),
        ]
        resp = await self._gateway.invoke(messages, assistant_name="document_qa")
        return {
            "answer": resp.text,
            "grounded": True,
            "model_id": resp.model_id,
            "cost_usd": resp.cost_usd,
            "sources": [asdict(c) for c in chunks],
            "contradictions": [asdict(f) for f in contradictions],
        }


class ResearchAssistant:
    """Synthesizes evidence across multiple local documents with explicit source coverage."""

    def __init__(self, knowledge: KnowledgeService, gateway: LLMGateway) -> None:
        self._knowledge = knowledge
        self._gateway = gateway

    async def synthesize(
        self,
        topic: str,
        *,
        top_k: int = 8,
        allowed_groups: list[str] | None = None,
        max_sensitivity: str | None = None,
    ) -> dict[str, Any]:
        chunks = await self._knowledge.hybrid_retrieve(
            topic,
            top_k=top_k,
            allowed_groups=allowed_groups,
            max_sensitivity=max_sensitivity,
        )
        if not chunks:
            return {
                "summary": "No permitted documents matched this research topic.",
                "unique_sources": [],
                "contradictions": [],
                "sources": [],
            }
        contradictions = detect_contradictions(chunks)
        unique_sources = sorted({c.rel_path for c in chunks})
        context = "\n\n".join(f"[{c.rel_path}]\n{c.content}" for c in chunks)
        resp = await self._gateway.invoke(
            [
                SystemMessage(
                    content=(
                        "Synthesise findings across the supplied documents. Group by theme, "
                        "cite every claim with its filename, and flag any disagreements."
                    )
                ),
                HumanMessage(content=f"Topic: {topic}\n\n{context}"),
            ],
            assistant_name="research",
        )
        return {
            "summary": resp.text,
            "unique_sources": unique_sources,
            "model_id": resp.model_id,
            "cost_usd": resp.cost_usd,
            "contradictions": [asdict(f) for f in contradictions],
            "sources": [asdict(c) for c in chunks],
        }


class TabularAssistant:
    """Deterministic Python aggregation helper for CSV/XLSX files strictly inside WorkspaceSandbox."""

    def __init__(self, sandbox: WorkspaceSandbox) -> None:
        self._sandbox = sandbox

    def _load_rows(self, rel_path: str) -> list[dict[str, str]]:
        target = self._sandbox.resolve(rel_path)
        ext = target.suffix.lower()
        if ext == ".csv":
            with target.open("r", encoding="utf-8", newline="") as handle:
                return [
                    {k.strip(): (v or "").strip() for k, v in row.items() if k is not None}
                    for row in csv.DictReader(handle)
                    if any((v or "").strip() for v in row.values())
                ]
        if ext == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
            try:
                ws = wb.active
                rows_iter = ws.iter_rows(values_only=True)
                headers = [str(c).strip() if c is not None else "" for c in next(rows_iter)]
                out: list[dict[str, str]] = []
                for row in rows_iter:
                    if all(c is None or str(c).strip() == "" for c in row):
                        continue
                    out.append(
                        {headers[i]: ("" if c is None else str(c).strip()) for i, c in enumerate(row) if i < len(headers) and headers[i]}
                    )
                return out
            finally:
                wb.close()
        raise ValueError(f"Unsupported tabular file type: '{ext}'")

    def summarize(
        self,
        rel_path: str,
        *,
        value_column: str,
        group_by: str | None = None,
    ) -> dict[str, Any]:
        """Compute exact count, sum, avg, min, max (optionally grouped by a column)."""
        rows = self._load_rows(rel_path)
        if not rows:
            return {"path": rel_path, "row_count": 0, "groups": {}}

        if group_by is None:
            nums = self._parse_numbers(rows, value_column)
            return {
                "path": rel_path,
                "row_count": len(rows),
                "value_column": value_column,
                "stats": self._stats(nums),
            }

        buckets: dict[str, list[float]] = {}
        for row in rows:
            key = row.get(group_by, "") or "(blank)"
            raw = row.get(value_column, "").replace(",", "")
            if raw == "":
                continue
            try:
                buckets.setdefault(key, []).append(float(raw))
            except ValueError:
                continue
        return {
            "path": rel_path,
            "row_count": len(rows),
            "group_by": group_by,
            "value_column": value_column,
            "groups": {k: self._stats(v) for k, v in sorted(buckets.items())},
        }

    def _parse_numbers(self, rows: list[dict[str, str]], col: str) -> list[float]:
        vals: list[float] = []
        for row in rows:
            raw = row.get(col, "").replace(",", "")
            if raw == "":
                continue
            try:
                vals.append(float(raw))
            except ValueError:
                continue
        return vals

    def _stats(self, vals: list[float]) -> dict[str, float | int]:
        if not vals:
            return {"count": 0, "sum": 0.0, "avg": 0.0, "min": 0.0, "max": 0.0}
        return {
            "count": len(vals),
            "sum": round(sum(vals), 4),
            "avg": round(sum(vals) / len(vals), 4),
            "min": round(min(vals), 4),
            "max": round(max(vals), 4),
        }
