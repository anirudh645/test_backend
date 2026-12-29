"""Thin adapter connecting M7 LangGraph workflows to M6 KnowledgeService and M5 LLMGateway."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from ..llm.gateway import LLMGateway
from ..rag.knowledge_service import KnowledgeService


class WorkflowRAGClient:
    def __init__(self, knowledge: KnowledgeService, gateway: LLMGateway) -> None:
        self._knowledge = knowledge
        self._gateway = gateway

    async def retrieve_context(
        self,
        query: str,
        *,
        top_k: int = 5,
        allowed_groups: list[str] | None = None,
        max_sensitivity: str | None = None,
    ) -> list[dict[str, Any]]:
        hits = await self._knowledge.hybrid_retrieve(
            query,
            top_k=top_k,
            allowed_groups=allowed_groups,
            max_sensitivity=max_sensitivity,
        )
        return [
            {
                "rel_path": h.rel_path,
                "content": h.content,
                "explanation": h.explanation,
                "group_name": h.group_name,
                "sensitivity": h.sensitivity,
            }
            for h in hits
        ]

    async def generate(
        self, system_prompt: str, user_prompt: str, *, assistant_name: str = "workflow"
    ) -> str:
        resp = await self._gateway.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
            assistant_name=assistant_name,
        )
        return resp.text
