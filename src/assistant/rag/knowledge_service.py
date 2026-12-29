"""Knowledge indexing, incremental sync, recovery, hybrid RRF retrieval, contradiction detection, and eval tracking."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..domain import new_id
from ..observability import get_observer
from ..repositories.knowledge import KnowledgeRepository
from ..services.sandbox import WorkspaceSandbox
from .embeddings_and_chroma import ChromaVectorStore
from .extractors import chunk_text, extract_document

SENSITIVITY_ORDER = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "restricted": 3,
}

_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?%?\b")
_WORD_RE = re.compile(r"[a-z]{4,}")
_STOPWORDS = frozenset(
    {"this", "that", "with", "from", "have", "were", "will", "into", "your", "their", "about", "days", "must", "used"}
)


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: str
    document_id: str
    rel_path: str
    group_name: str
    project_name: str | None
    sensitivity: str
    content: str
    rrf_score: float
    keyword_rank: int | None
    vector_rank: int | None
    explanation: str


@dataclass(frozen=True)
class ContradictionFinding:
    topic_terms: list[str]
    source_a: str
    claim_a: str
    source_b: str
    claim_b: str
    reason: str


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _load_catalog_labels(root: Path) -> dict[str, dict[str, Any]]:
    """Read optional `documents-catalog.json` if present next to or inside root."""
    for candidate in (root / "documents-catalog.json", root.parent / "documents-catalog.json"):
        if candidate.exists():
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                files = raw.get("files") or raw.get("documents") or []
                if isinstance(files, list):
                    return {
                        str(item["path"]).replace("\\", "/"): item
                        for item in files
                        if isinstance(item, dict) and "path" in item
                    }
            except Exception:
                return {}
    return {}


def detect_contradictions(chunks: list[RetrievedChunk]) -> list[ContradictionFinding]:
    """Detect numeric/value disagreements across distinct documents sharing significant topic terms."""
    findings: list[ContradictionFinding] = []
    seen_pairs: set[tuple[str, str]] = set()
    for i in range(len(chunks)):
        a = chunks[i]
        a_nums = set(_NUMBER_RE.findall(a.content))
        if not a_nums:
            continue
        a_terms = set(_WORD_RE.findall(a.content.lower())) - _STOPWORDS
        for j in range(i + 1, len(chunks)):
            b = chunks[j]
            if a.rel_path == b.rel_path:
                continue
            pair = tuple(sorted((a.rel_path, b.rel_path)))
            if pair in seen_pairs:
                continue
            b_nums = set(_NUMBER_RE.findall(b.content))
            if not b_nums or a_nums == b_nums:
                continue
            b_terms = set(_WORD_RE.findall(b.content.lower())) - _STOPWORDS
            shared = sorted(a_terms & b_terms)
            if len(shared) >= 2:
                seen_pairs.add(pair)
                findings.append(
                    ContradictionFinding(
                        topic_terms=shared[:5],
                        source_a=a.rel_path,
                        claim_a=a.content[:240],
                        source_b=b.rel_path,
                        claim_b=b.content[:240],
                        reason=(
                            f"Different numeric values ({sorted(a_nums - b_nums)[:3]} vs "
                            f"{sorted(b_nums - a_nums)[:3]}) appear on overlapping terms: "
                            f"{', '.join(shared[:4])}."
                        ),
                    )
                )
    return findings


class KnowledgeService:
    """Orchestrates sandbox-enforced indexing, crash recovery, hybrid RRF search, and evals."""

    def __init__(
        self,
        repo: KnowledgeRepository,
        vector_store: ChromaVectorStore,
        sandbox: WorkspaceSandbox,
        *,
        rrf_k: int = 60,
    ) -> None:
        self._repo = repo
        self._vectors = vector_store
        self._sandbox = sandbox
        self._rrf_k = rrf_k

    def validate_folder(self, folder_path: str | Path) -> Path:
        """Resolve and validate that `folder_path` is an existing directory inside the sandbox."""
        target_root = self._sandbox.resolve(folder_path)
        if not target_root.exists():
            raise FileNotFoundError(f"Folder not found: {folder_path}")
        if not target_root.is_dir():
            raise ValueError(f"Path is not a directory: {folder_path}")
        return target_root

    async def index_folder(
        self,
        folder_path: str | Path,
        *,
        group_name: str = "Work",
        project_name: str | None = None,
        sensitivity: str = "internal",
        progress_cb: Callable[[float, str], Awaitable[None]] | None = None,
        cancel_check: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Incrementally index all files inside `folder_path` (strictly sandboxed!)."""
        target_root = self.validate_folder(folder_path)
        root_str = str(target_root)
        labels = _load_catalog_labels(target_root)
        stats = {
            "indexed": 0,
            "unchanged": 0,
            "skipped": 0,
            "failed": 0,
            "deleted": 0,
            "duplicates": 0,
        }
        seen_rel_paths: set[str] = set()

        def _collect_files() -> list[Path]:
            return [
                item
                for item in sorted(target_root.rglob("*"))
                if item.is_file() and not item.name.startswith(".") and self._sandbox.is_allowed(item)
            ]

        candidates = await asyncio.to_thread(_collect_files)
        total_files = len(candidates)

        if progress_cb is not None:
            await progress_cb(
                0.05 if total_files else 1.0,
                f"Found {total_files} file(s) in {folder_path}",
            )

        with get_observer().span("rag", "index_folder", metadata={"group": group_name}):
            for idx_file, item in enumerate(candidates, start=1):
                if cancel_check is not None:
                    await cancel_check()

                rel_path = item.relative_to(target_root).as_posix()
                seen_rel_paths.add(rel_path)

                if progress_cb is not None:
                    frac = 0.05 + 0.85 * ((idx_file - 1) / max(1, total_files))
                    await progress_cb(frac, f"Indexing {rel_path} ({idx_file}/{total_files})")

                content_hash = await asyncio.to_thread(_sha256_file, item)

                existing = await self._repo.get_by_path(root_str, rel_path)
                if existing and existing["content_hash"] == content_hash and existing["status"] == "indexed":
                    stats["unchanged"] += 1
                    continue

                label = labels.get(rel_path, {})
                eff_group = str(label.get("group") or group_name)
                eff_project = label.get("project") or project_name
                eff_category = label.get("category")
                eff_sens = str(label.get("sensitivity") or sensitivity).lower()

                dup = await self._repo.find_by_hash(
                    content_hash, exclude_id=existing["id"] if existing else None
                )
                dup_id = dup["id"] if dup else None
                if dup_id:
                    stats["duplicates"] += 1

                extracted = await asyncio.to_thread(extract_document, item)
                if extracted.status != "ok":
                    doc_id = existing["id"] if existing else new_id("doc")
                    await self._repo.upsert_document_with_chunks(
                        doc_id=doc_id,
                        root_path=root_str,
                        rel_path=rel_path,
                        content_hash=content_hash,
                        file_size=item.stat().st_size,
                        extension=item.suffix.lower(),
                        group_name=eff_group,
                        project_name=eff_project,
                        category=eff_category,
                        sensitivity=eff_sens,
                        status=extracted.status,
                        chunks=[],
                        duplicate_of_id=dup_id,
                        error_message=extracted.error or extracted.warning,
                    )
                    stats[extracted.status] += 1
                    continue

                doc_id = existing["id"] if existing else new_id("doc")
                pieces = chunk_text(extracted.text)
                chunks_payload = [
                    {
                        "id": f"{doc_id}_c{idx}",
                        "chunk_index": idx,
                        "content": piece,
                        "metadata": {
                            "document_id": doc_id,
                            "rel_path": rel_path,
                            "root_path": root_str,
                            "group_name": eff_group,
                            "project_name": eff_project or "",
                            "sensitivity": eff_sens,
                            "chunk_index": idx,
                        },
                    }
                    for idx, piece in enumerate(pieces)
                ]

                # Offload blocking embedding & ChromaDB calls so the API stays responsive
                await asyncio.to_thread(self._vectors.delete_document_chunks, doc_id)
                await self._repo.upsert_document_with_chunks(
                    doc_id=doc_id,
                    root_path=root_str,
                    rel_path=rel_path,
                    content_hash=content_hash,
                    file_size=item.stat().st_size,
                    extension=item.suffix.lower(),
                    group_name=eff_group,
                    project_name=eff_project,
                    category=eff_category,
                    sensitivity=eff_sens,
                    status="indexed",
                    chunks=chunks_payload,
                    duplicate_of_id=dup_id,
                )
                await asyncio.to_thread(self._vectors.upsert_chunks, chunks_payload)
                stats["indexed"] += 1

            # Mark files deleted on disk as deleted and purge from FTS + Chroma
            for doc in await self._repo.list_documents(root_path=root_str, status="indexed"):
                if doc["rel_path"] not in seen_rel_paths:
                    await asyncio.to_thread(self._vectors.delete_document_chunks, doc["id"])
                    await self._repo.mark_deleted(doc["id"])
                    stats["deleted"] += 1

        if progress_cb is not None:
            await progress_cb(
                1.0,
                (
                    f"Indexed {stats['indexed']}, unchanged {stats['unchanged']}, "
                    f"skipped {stats['skipped']}, failed {stats['failed']}"
                ),
            )
        return stats

    async def recover_index(
        self,
        *,
        progress_cb: Callable[[float, str], Awaitable[None]] | None = None,
        cancel_check: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, int]:
        """Rebuild both SQLite FTS5 and ChromaDB vector store from durable knowledge_chunks."""
        with get_observer().span("rag", "recover_index"):
            if progress_cb is not None:
                await progress_cb(0.1, "Rebuilding SQLite FTS5 index...")
            fts_count = await self._repo.rebuild_fts_from_chunks()
            if cancel_check is not None:
                await cancel_check()
            if progress_cb is not None:
                await progress_cb(0.25, "Resetting vector collection...")
            await asyncio.to_thread(self._vectors.reset_collection)
            chunks = await self._repo.all_chunks()
            total = len(chunks)
            batch_size = 32
            for start in range(0, total, batch_size):
                if cancel_check is not None:
                    await cancel_check()
                batch = chunks[start : start + batch_size]
                if progress_cb is not None:
                    frac = 0.25 + 0.7 * (start / max(1, total))
                    await progress_cb(
                        frac,
                        f"Re-embedding chunks ({min(start + len(batch), total)}/{total})...",
                    )
                await asyncio.to_thread(self._vectors.upsert_chunks, batch)
            vec_count = await asyncio.to_thread(self._vectors.count)
            if progress_cb is not None:
                await progress_cb(1.0, f"Repaired {fts_count} keyword and {vec_count} vector chunks.")
            return {"fts_chunks": fts_count, "vector_chunks": vec_count}

    async def index_status(self) -> dict[str, Any]:
        docs = await self._repo.list_documents()
        by_status: dict[str, int] = {}
        issues: list[dict[str, Any]] = []
        for d in docs:
            by_status[d["status"]] = by_status.get(d["status"], 0) + 1
            if d["status"] in {"failed", "skipped"}:
                issues.append(
                    {
                        "rel_path": d["rel_path"],
                        "status": d["status"],
                        "error_message": d.get("error_message"),
                    }
                )
        sql_chunks = len(await self._repo.all_chunks())
        vector_chunks = await asyncio.to_thread(self._vectors.count)
        return {
            "total_documents": len(docs),
            "by_status": by_status,
            "sql_chunks": sql_chunks,
            "vector_chunks": vector_chunks,
            "needs_repair": sql_chunks != vector_chunks,
            "issues": issues,
        }

    def _allowed_chunk(
        self,
        *,
        group_name: str,
        sensitivity: str,
        allowed_groups: set[str] | None,
        max_sensitivity: str | None,
    ) -> bool:
        if allowed_groups is not None and group_name not in allowed_groups:
            return False
        if max_sensitivity is not None:
            limit = SENSITIVITY_ORDER.get(max_sensitivity.lower(), 1)
            actual = SENSITIVITY_ORDER.get(sensitivity.lower(), 3)
            if actual > limit:
                return False
        return True

    async def hybrid_retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        allowed_groups: list[str] | None = None,
        max_sensitivity: str | None = None,
    ) -> list[RetrievedChunk]:
        """Combine FTS5 BM25 keyword search + ChromaDB semantic search via Reciprocal Rank Fusion."""
        group_filter = set(allowed_groups) if allowed_groups is not None else None
        fetch_k = max(top_k * 3, 15)

        kw_hits = await self._repo.keyword_search(query, limit=fetch_k)
        vec_hits = self._vectors.query(query, top_k=fetch_k)

        kw_rank: dict[str, int] = {}
        vec_rank: dict[str, int] = {}
        payloads: dict[str, dict[str, Any]] = {}

        rank_counter = 0
        for h in kw_hits:
            if not self._allowed_chunk(
                group_name=h["group_name"],
                sensitivity=h["sensitivity"],
                allowed_groups=group_filter,
                max_sensitivity=max_sensitivity,
            ):
                continue
            rank_counter += 1
            cid = h["chunk_id"]
            kw_rank[cid] = rank_counter
            payloads[cid] = h

        v_counter = 0
        for h in vec_hits:
            meta = h["metadata"]
            gn = meta.get("group_name", "General")
            sens = meta.get("sensitivity", "internal")
            if not self._allowed_chunk(
                group_name=gn,
                sensitivity=sens,
                allowed_groups=group_filter,
                max_sensitivity=max_sensitivity,
            ):
                continue
            v_counter += 1
            cid = h["chunk_id"]
            vec_rank[cid] = v_counter
            payloads.setdefault(
                cid,
                {
                    "chunk_id": cid,
                    "document_id": meta.get("document_id", ""),
                    "rel_path": meta.get("rel_path", ""),
                    "group_name": gn,
                    "project_name": meta.get("project_name") or None,
                    "sensitivity": sens,
                    "content": h["content"],
                },
            )

        scored: list[RetrievedChunk] = []
        for cid, p in payloads.items():
            kr = kw_rank.get(cid)
            vr = vec_rank.get(cid)
            rrf = (1.0 / (self._rrf_k + kr) if kr else 0.0) + (
                1.0 / (self._rrf_k + vr) if vr else 0.0
            )
            why_parts = []
            if kr:
                why_parts.append(f"keyword rank #{kr}")
            if vr:
                why_parts.append(f"vector rank #{vr}")
            why = " + ".join(why_parts) + f" => RRF {rrf:.5f}"
            scored.append(
                RetrievedChunk(
                    chunk_id=cid,
                    document_id=p["document_id"],
                    rel_path=p["rel_path"],
                    group_name=p["group_name"],
                    project_name=p.get("project_name"),
                    sensitivity=p["sensitivity"],
                    content=p["content"],
                    rrf_score=round(rrf, 6),
                    keyword_rank=kr,
                    vector_rank=vr,
                    explanation=why,
                )
            )

        scored.sort(key=lambda c: c.rrf_score, reverse=True)
        return scored[:top_k]

    async def evaluate_retrieval(
        self,
        question_set: list[dict[str, Any]],
        *,
        label: str = "eval",
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Score retrieval quality (Hit Rate, Recall@K, MRR) and persist run for trend tracking."""
        hits = 0
        recalls: list[float] = []
        rrs: list[float] = []
        details: list[dict[str, Any]] = []

        for item in question_set:
            q = str(item["question"])
            expected = set(item.get("expected_sources") or [])
            results = await self.hybrid_retrieve(q, top_k=top_k)
            got_paths = [r.rel_path for r in results]
            if not expected:
                continue
            matched = expected & set(got_paths)
            hit = 1 if matched else 0
            hits += hit
            recall = len(matched) / len(expected)
            recalls.append(recall)
            rr = 0.0
            for idx, p in enumerate(got_paths, start=1):
                if p in expected:
                    rr = 1.0 / idx
                    break
            rrs.append(rr)
            details.append(
                {
                    "question": q,
                    "expected": sorted(expected),
                    "retrieved": got_paths,
                    "hit": bool(hit),
                    "recall": round(recall, 4),
                    "rr": round(rr, 4),
                }
            )

        total = len(recalls)
        return await self._repo.save_eval_run(
            label=label,
            total_questions=total,
            hit_rate=(hits / total) if total else 0.0,
            recall_at_k=(sum(recalls) / total) if total else 0.0,
            mrr=(sum(rrs) / total) if total else 0.0,
            details=details,
        )
