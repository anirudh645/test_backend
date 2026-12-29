"""Service-layer facade re-exporting KnowledgeService for layout consistency."""

from ..rag.knowledge_service import KnowledgeService, RetrievedChunk, detect_contradictions

__all__ = ["KnowledgeService", "RetrievedChunk", "detect_contradictions"]
