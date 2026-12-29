"""Long-term memory manager with provenance, deduplication, conflict detection, cleanup, and 'why do you believe this?'."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..domain import utc_now
from ..repositories.workflow_memory_repository import WorkflowMemoryRepository


class LongTermMemoryManager:
    def __init__(self, repo: WorkflowMemoryRepository) -> None:
        self._repo = repo

    async def remember(
        self,
        *,
        fact_key: str,
        value: str,
        source_type: str,
        source_id: str = "",
        source_excerpt: str = "",
        category: str = "preference",
        confidence: float = 0.8,
        expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Store a fact, merging exact duplicates and flagging conflicting values cleanly."""
        norm_key = fact_key.strip().lower()
        norm_val = value.strip()
        existing = await self._repo.list_facts(fact_key=norm_key, status="active")

        for old in existing:
            if old["value"].strip().lower() == norm_val.lower():
                # Merge duplicate: boost confidence slightly and keep freshest source
                boosted = min(1.0, max(float(old["confidence"]), float(confidence)) + 0.05)
                merged = await self._repo.update_fact(
                    old["id"],
                    confidence=round(boosted, 3),
                    source_type=source_type,
                    source_id=source_id,
                    source_excerpt=source_excerpt[:500] or old["source_excerpt"],
                )
                return {"fact": merged, "action": "merged_duplicate", "conflict": None}

        fact = await self._repo.create_fact(
            fact_key=norm_key,
            value=norm_val,
            category=category,
            source_type=source_type,
            source_id=source_id,
            source_excerpt=source_excerpt,
            confidence=confidence,
            expires_at=expires_at,
        )

        conflict = None
        if existing:
            prior = existing[0]
            conflict = await self._repo.create_conflict(
                fact_key=norm_key,
                fact_a_id=prior["id"],
                fact_b_id=fact["id"],
                reason=(
                    f"Existing fact '{prior['value']}' (source: {prior['source_type']}/{prior['source_id']}) "
                    f"conflicts with '{norm_val}' (source: {source_type}/{source_id})."
                ),
            )
            await self._repo.update_fact(fact["id"], status="conflicted")
            fact["status"] = "conflicted"

        return {
            "fact": fact,
            "action": "conflict_flagged" if conflict else "created",
            "conflict": conflict,
        }

    async def why_do_you_believe(self, fact_id: str) -> dict[str, Any]:
        """Answer 'why do you believe this?' with full recorded provenance & confidence."""
        fact = await self._repo.get_fact(fact_id)
        if fact is None:
            raise FileNotFoundError(f"Memory fact '{fact_id}' not found.")
        return {
            "fact_id": fact["id"],
            "fact_key": fact["fact_key"],
            "value": fact["value"],
            "confidence": fact["confidence"],
            "source_type": fact["source_type"],
            "source_id": fact["source_id"],
            "source_excerpt": fact["source_excerpt"],
            "status": fact["status"],
            "explanation": (
                f"I recorded '{fact['fact_key']} = {fact['value']}' with confidence "
                f"{fact['confidence']:.2f} from {fact['source_type']} "
                f"('{fact['source_id'] or 'unspecified'}')."
            ),
        }

    async def forget(self, fact_id: str) -> dict[str, Any] | None:
        return await self._repo.update_fact(fact_id, status="deleted")

    async def cleanup_expired(self, *, now: datetime | None = None) -> int:
        ref = now or utc_now()
        facts = await self._repo.list_facts(status="active")
        expired = 0
        for f in facts:
            if f["expires_at"]:
                exp = datetime.fromisoformat(f["expires_at"])
                if exp <= ref:
                    await self._repo.update_fact(f["id"], status="superseded")
                    expired += 1
        return expired

    async def list_active(self, *, fact_key: str | None = None) -> list[dict[str, Any]]:
        return await self._repo.list_facts(fact_key=fact_key, status="active")

    async def list_conflicts(self) -> list[dict[str, Any]]:
        return await self._repo.list_conflicts(unresolved_only=True)
