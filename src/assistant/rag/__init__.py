"""Knowledge base, hybrid RAG (FTS5 + ChromaDB/sentence-transformers), and document/tabular assistants."""

from .embeddings_and_chroma import (
    ChromaVectorStore,
    DeterministicHashEmbedder,
    EmbeddingProvider,
    SentenceTransformerEmbedder,
)
from .extractors import ExtractedDocument, chunk_text, extract_document
from .knowledge_service import (
    ContradictionFinding,
    KnowledgeService,
    RetrievedChunk,
    detect_contradictions,
)
from .rag_agents import (
    DocumentQAAssistant,
    ResearchAssistant,
    TabularAssistant,
)

__all__ = [
    "ChromaVectorStore",
    "ContradictionFinding",
    "DeterministicHashEmbedder",
    "DocumentQAAssistant",
    "EmbeddingProvider",
    "ExtractedDocument",
    "KnowledgeService",
    "ResearchAssistant",
    "RetrievedChunk",
    "SentenceTransformerEmbedder",
    "TabularAssistant",
    "chunk_text",
    "detect_contradictions",
    "extract_document",
]
