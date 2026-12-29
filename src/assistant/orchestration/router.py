"""Single-entry-point multi-agent router that learns from user corrections and admits when none fits."""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import CustomAssistantModel, RoutingCorrectionModel
from ..domain import new_id, utc_now

_DEFAULT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "calendar": ("week", "schedule", "meeting", "calendar", "event", "reschedule", "yoga", "slot", "clash"),
    "task": ("task", "todo", "remind", "reminder", "deadline", "follow up", "follow-up", "complete", "week"),
    "knowledge": ("document", "pdf", "policy", "report", "budget", "say about", "charter", "wiki", "sales", "file"),
    "email": ("email", "mail", "reply", "draft", "inbox", "message", "vikram", "karan", "anita"),
    "meeting_analyzer": ("transcript", "meeting notes", "commitment", "speaker", "steerco"),
    "presentation": ("slides", "deck", "presentation", "chart", "talk"),
}


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


class MultiAgentRouter:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    async def register_custom_assistant(
        self,
        *,
        name: str,
        description: str = "",
        system_prompt: str,
        keywords: list[str] | None = None,
        allowed_groups: list[str] | None = None,
    ) -> dict[str, Any]:
        clean = name.strip().lower()
        row = CustomAssistantModel(
            id=new_id("cas"),
            name=clean,
            description=description,
            system_prompt=system_prompt,
            keywords_json=json.dumps([k.lower() for k in (keywords or [])]),
            allowed_groups_json=json.dumps(allowed_groups or []),
            enabled=True,
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return {
            "id": row.id,
            "name": row.name,
            "description": row.description,
            "keywords": keywords or [],
            "allowed_groups": allowed_groups or [],
            "enabled": True,
        }

    async def list_custom_assistants(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(CustomAssistantModel)
            if not include_disabled:
                stmt = stmt.where(CustomAssistantModel.enabled.is_(True))
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "name": r.name,
                    "description": r.description,
                    "system_prompt": r.system_prompt,
                    "keywords": json.loads(r.keywords_json or "[]"),
                    "allowed_groups": json.loads(r.allowed_groups_json or "[]"),
                    "enabled": bool(r.enabled),
                }
                for r in rows
            ]

    async def set_custom_assistant_enabled(
        self, assistant_id: str, enabled: bool
    ) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(CustomAssistantModel, assistant_id)
                if row is None:
                    return None
                row.enabled = bool(enabled)
            return {
                "id": row.id,
                "name": row.name,
                "description": row.description,
                "system_prompt": row.system_prompt,
                "keywords": json.loads(row.keywords_json or "[]"),
                "allowed_groups": json.loads(row.allowed_groups_json or "[]"),
                "enabled": bool(row.enabled),
            }

    async def delete_custom_assistant(self, assistant_id: str) -> bool:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(CustomAssistantModel, assistant_id)
                if row is None:
                    return False
                await session.delete(row)
                return True

    async def record_correction(
        self,
        *,
        utterance: str,
        corrected_assistants: list[str],
        original_assistants: list[str] | None = None,
    ) -> dict[str, Any]:
        norm = _normalize(utterance)
        row = RoutingCorrectionModel(
            id=new_id("rc"),
            utterance_norm=norm,
            corrected_assistants_json=json.dumps(corrected_assistants),
            original_assistants_json=json.dumps(original_assistants or []),
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return {
            "id": row.id,
            "utterance": norm,
            "corrected_assistants": corrected_assistants,
        }

    async def route(self, utterance: str) -> dict[str, Any]:
        """Select one or more assistants, apply learned corrections, or honestly admit none fits."""
        norm = _normalize(utterance)

        # 1. Learned user correction always wins
        async with self._session_factory() as session:
            corr = (
                await session.execute(
                    select(RoutingCorrectionModel)
                    .where(RoutingCorrectionModel.utterance_norm == norm)
                    .order_by(RoutingCorrectionModel.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if corr is not None:
            chosen = json.loads(corr.corrected_assistants_json)
            return {
                "matched": bool(chosen),
                "assistants": chosen,
                "reason": "Matched learned user routing correction.",
                "source": "correction",
            }

        # 2. Match built-in + custom user-defined assistants
        scores: dict[str, int] = {}
        for name, kws in _DEFAULT_KEYWORDS.items():
            hits = sum(1 for kw in kws if kw in norm)
            if hits:
                scores[name] = hits

        for custom in await self.list_custom_assistants():
            hits = sum(1 for kw in custom["keywords"] if kw in norm)
            if hits:
                scores[custom["name"]] = hits

        if not scores:
            return {
                "matched": False,
                "assistants": [],
                "reason": "No configured assistant fits this request. Try rephrasing or register a custom assistant.",
                "source": "none",
            }

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        top_score = ranked[0][1]
        # Allow multi-agent routing when multiple assistants match strongly
        selected = [name for name, sc in ranked if sc >= max(1, top_score - 0)][:3]
        return {
            "matched": True,
            "assistants": selected,
            "reason": f"Matched keyword intent across {', '.join(selected)}.",
            "source": "keywords",
        }
