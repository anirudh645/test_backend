"""Local embeddings (sentence-transformers) and ChromaDB vector store wrapper."""

from __future__ import annotations

import hashlib
import math
import os
import re
from pathlib import Path
from typing import Any, Protocol

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class SentenceTransformerEmbedder:
    """Production local-only embedder backed exclusively by `sentence-transformers`."""

    def __init__(
        self,
        model_name: str = "all-MiniLM-L6-v2",
        *,
        local_files_only: bool = True,
    ) -> None:
        self.model_name = model_name
        self.local_files_only = local_files_only
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            if self.local_files_only:
                # Prevent huggingface_hub/transformers from making metadata or update checks online.
                os.environ.setdefault("HF_HUB_OFFLINE", "1")
                os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
                os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise RuntimeError(
                    "sentence-transformers is not installed. Run "
                    "`uv pip install 'sentence-transformers>=3.0'` to enable semantic embeddings."
                ) from exc
            try:
                self._model = SentenceTransformer(
                    self.model_name,
                    local_files_only=self.local_files_only,
                )
            except Exception as exc:
                if self.local_files_only:
                    raise RuntimeError(
                        f"Local embedding model '{self.model_name}' was not found in the offline cache. "
                        "Remote downloads are disabled so no Hugging Face API calls are made."
                    ) from exc
                raise
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vecs = self._load().encode(texts, normalize_embeddings=True)
        return [v.tolist() for v in vecs]

    def embed_query(self, text: str) -> list[float]:
        vec = self._load().encode([text], normalize_embeddings=True)[0]
        return vec.tolist()


class DeterministicHashEmbedder:
    """Offline normalized bag-of-words hashed embedder used in zero-network automated tests."""

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = _WORD_RE.findall(text.lower())
        if not tokens:
            return vec
        for tok in tokens:
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class ChromaVectorStore:
    """Local persistent ChromaDB wrapper enforcing clean document replacement and crash recovery."""

    def __init__(
        self,
        persist_dir: str | Path,
        embedder: EmbeddingProvider,
        *,
        collection_name: str = "knowledge_chunks",
    ) -> None:
        import chromadb

        self.persist_dir = Path(persist_dir).expanduser().resolve()
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.embedder = embedder
        self.collection_name = collection_name
        self._client = chromadb.PersistentClient(path=str(self.persist_dir))
        self._collection = self._client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def upsert_chunks(self, chunks: list[dict[str, Any]]) -> None:
        if not chunks:
            return
        ids = [c["id"] for c in chunks]
        docs = [c["content"] for c in chunks]
        metas = [
            {k: ("" if v is None else str(v)) for k, v in c["metadata"].items()}
            for c in chunks
        ]
        embeddings = self.embedder.embed_documents(docs)
        self._collection.upsert(
            ids=ids,
            documents=docs,
            metadatas=metas,
            embeddings=embeddings,
        )

    def delete_document_chunks(self, document_id: str) -> None:
        self._collection.delete(where={"document_id": document_id})

    def query(
        self,
        query_text: str,
        *,
        top_k: int = 10,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        count = self._collection.count()
        if count == 0:
            return []
        q_emb = self.embedder.embed_query(query_text)
        kwargs: dict[str, Any] = {
            "query_embeddings": [q_emb],
            "n_results": min(top_k, count),
            "include": ["documents", "metadatas", "distances"],
        }
        if where:
            kwargs["where"] = where
        res = self._collection.query(**kwargs)
        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        hits: list[dict[str, Any]] = []
        for cid, doc, meta, dist in zip(ids, docs, metas, dists):
            hits.append(
                {
                    "chunk_id": cid,
                    "content": doc,
                    "metadata": meta or {},
                    "distance": float(dist),
                    "similarity": round(max(0.0, 1.0 - float(dist)), 4),
                }
            )
        return hits

    def count(self) -> int:
        return int(self._collection.count())

    def reset_collection(self) -> None:
        """Drop and recreate the vector collection (used when recovering a corrupted index)."""
        try:
            self._client.delete_collection(self.collection_name)
        except Exception:
            pass
        self._collection = self._client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )
