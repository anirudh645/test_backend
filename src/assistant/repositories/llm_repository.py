"""SQLite repository for LLM model catalog and gateway usage/cost records."""

from __future__ import annotations

from datetime import timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import LLMModelEntry, LLMUsageLogModel
from ..domain import new_id, utc_now
from ..logging_setup import redact_text


def _iso(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def model_row_to_dict(row: LLMModelEntry) -> dict[str, Any]:
    return {
        "id": row.id,
        "provider": row.provider,
        "display_name": row.display_name,
        "input_price_per_1m": float(row.input_price_per_1m),
        "output_price_per_1m": float(row.output_price_per_1m),
        "capability_tier": int(row.capability_tier),
        "enabled": bool(row.enabled),
        "is_default": bool(row.is_default),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def usage_row_to_dict(row: LLMUsageLogModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "run_id": row.run_id,
        "assistant_name": row.assistant_name,
        "provider": row.provider,
        "model_id": row.model_id,
        "status": row.status,
        "attempt_number": int(row.attempt_number),
        "is_fallback": bool(row.is_fallback),
        "input_text_preview": row.input_text_preview,
        "output_text_preview": row.output_text_preview,
        "input_tokens": int(row.input_tokens),
        "output_tokens": int(row.output_tokens),
        "cost_usd": float(row.cost_usd),
        "latency_ms": float(row.latency_ms),
        "error_message": row.error_message,
        "created_at": _iso(row.created_at),
    }


DEFAULT_SEED_MODELS: tuple[dict[str, Any], ...] = (
    {
        "id": "claude-3-5-haiku-latest",
        "provider": "anthropic",
        "display_name": "Claude 3.5 Haiku (Fast)",
        "input_price_per_1m": 0.80,
        "output_price_per_1m": 4.00,
        "capability_tier": 1,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "claude-3-5-sonnet-latest",
        "provider": "anthropic",
        "display_name": "Claude 3.5 Sonnet (Balanced)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": True,
    },
    {
        "id": "claude-3-opus-latest",
        "provider": "anthropic",
        "display_name": "Claude 3 Opus (Flagship)",
        "input_price_per_1m": 15.00,
        "output_price_per_1m": 75.00,
        "capability_tier": 3,
        "enabled": True,
        "is_default": False,
    },
    # AICP / Portkey OpenAI-compatible Anthropic slugs
    {
        "id": "@anthropic/claude-haiku-5-5",
        "provider": "anthropic",
        "display_name": "Claude Haiku 5.5 (AICP)",
        "input_price_per_1m": 0.80,
        "output_price_per_1m": 4.00,
        "capability_tier": 1,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-sonnet-5",
        "provider": "anthropic",
        "display_name": "Claude Sonnet 5 (AICP)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-sonnet-5-5",
        "provider": "anthropic",
        "display_name": "Claude Sonnet 5.5 (AICP)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-fable-5",
        "provider": "anthropic",
        "display_name": "Claude Fable 5 (AICP)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-fable-5-1",
        "provider": "anthropic",
        "display_name": "Claude Fable 5.1 (AICP)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-fable-5-2",
        "provider": "anthropic",
        "display_name": "Claude Fable 5.2 (AICP)",
        "input_price_per_1m": 3.00,
        "output_price_per_1m": 15.00,
        "capability_tier": 2,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-opus-4-8",
        "provider": "anthropic",
        "display_name": "Claude Opus 4.8 (AICP)",
        "input_price_per_1m": 15.00,
        "output_price_per_1m": 75.00,
        "capability_tier": 3,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-opus-5",
        "provider": "anthropic",
        "display_name": "Claude Opus 5 (AICP)",
        "input_price_per_1m": 15.00,
        "output_price_per_1m": 75.00,
        "capability_tier": 3,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-opus-5-5",
        "provider": "anthropic",
        "display_name": "Claude Opus 5.5 (AICP)",
        "input_price_per_1m": 15.00,
        "output_price_per_1m": 75.00,
        "capability_tier": 3,
        "enabled": True,
        "is_default": False,
    },
    {
        "id": "@anthropic/claude-opus-5-6",
        "provider": "anthropic",
        "display_name": "Claude Opus 5.6 (AICP)",
        "input_price_per_1m": 15.00,
        "output_price_per_1m": 75.00,
        "capability_tier": 3,
        "enabled": True,
        "is_default": False,
    },
)


class LLMRepository:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db

    async def seed_default_models(self) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                for spec in DEFAULT_SEED_MODELS:
                    existing = await session.get(LLMModelEntry, spec["id"])
                    if existing is None:
                        now = utc_now()
                        session.add(
                            LLMModelEntry(
                                **spec,
                                created_at=now,
                                updated_at=now,
                            )
                        )

    async def upsert_model(
        self,
        *,
        model_id: str,
        provider: str = "anthropic",
        display_name: str,
        input_price_per_1m: float = 0.0,
        output_price_per_1m: float = 0.0,
        capability_tier: int = 2,
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(LLMModelEntry, model_id)
                if row is None:
                    row = LLMModelEntry(
                        id=model_id,
                        provider=provider,
                        display_name=display_name,
                        input_price_per_1m=float(input_price_per_1m),
                        output_price_per_1m=float(output_price_per_1m),
                        capability_tier=int(capability_tier),
                        enabled=bool(enabled),
                        is_default=False,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                else:
                    row.provider = provider
                    row.display_name = display_name
                    row.input_price_per_1m = float(input_price_per_1m)
                    row.output_price_per_1m = float(output_price_per_1m)
                    row.capability_tier = int(capability_tier)
                    row.enabled = bool(enabled)
                    row.updated_at = now
                await session.flush()
                return model_row_to_dict(row)

    async def get_model(self, model_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.get(LLMModelEntry, model_id)
            return model_row_to_dict(row) if row else None

    async def list_models(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(LLMModelEntry)
            if enabled_only:
                stmt = stmt.where(LLMModelEntry.enabled.is_(True))
            stmt = stmt.order_by(LLMModelEntry.provider.asc(), LLMModelEntry.capability_tier.asc())
            rows = (await session.execute(stmt)).scalars().all()
            return [model_row_to_dict(r) for r in rows]

    async def get_default_model(self) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            stmt = select(LLMModelEntry).where(LLMModelEntry.is_default.is_(True))
            row = (await session.execute(stmt)).scalar_one_or_none()
            return model_row_to_dict(row) if row else None

    async def set_default_model(self, model_id: str) -> dict[str, Any]:
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(update(LLMModelEntry).values(is_default=False))
                row = await session.get(LLMModelEntry, model_id)
                if row is None:
                    raise LookupError(f"Model '{model_id}' not found.")
                row.is_default = True
                row.updated_at = utc_now()
                await session.flush()
                return model_row_to_dict(row)

    async def record_usage(
        self,
        *,
        run_id: str | None,
        assistant_name: str,
        provider: str,
        model_id: str,
        status: str,
        attempt_number: int,
        is_fallback: bool,
        input_text: str,
        output_text: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        latency_ms: float,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        row = LLMUsageLogModel(
            id=new_id("use"),
            run_id=run_id,
            assistant_name=assistant_name,
            provider=provider,
            model_id=model_id,
            status=status,
            attempt_number=int(attempt_number),
            is_fallback=bool(is_fallback),
            input_text_preview=redact_text(input_text, max_length=1500),
            output_text_preview=redact_text(output_text, max_length=1500),
            input_tokens=int(input_tokens),
            output_tokens=int(output_tokens),
            cost_usd=round(float(cost_usd), 8),
            latency_ms=round(float(latency_ms), 3),
            error_message=redact_text(error_message) if error_message else None,
            created_at=utc_now(),
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return usage_row_to_dict(row)

    async def list_usage(self, *, limit: int = 100) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(LLMUsageLogModel).order_by(LLMUsageLogModel.created_at.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [usage_row_to_dict(r) for r in rows]

    async def usage_summary(self) -> dict[str, Any]:
        async with self._session_factory() as session:
            totals_row = (
                await session.execute(
                    select(
                        func.count(LLMUsageLogModel.id),
                        func.coalesce(func.sum(LLMUsageLogModel.input_tokens), 0),
                        func.coalesce(func.sum(LLMUsageLogModel.output_tokens), 0),
                        func.coalesce(func.sum(LLMUsageLogModel.cost_usd), 0.0),
                    )
                )
            ).one()
            by_model_rows = (
                await session.execute(
                    select(
                        LLMUsageLogModel.provider,
                        LLMUsageLogModel.model_id,
                        func.count(LLMUsageLogModel.id),
                        func.coalesce(func.sum(LLMUsageLogModel.cost_usd), 0.0),
                        func.coalesce(func.sum(LLMUsageLogModel.input_tokens), 0),
                        func.coalesce(func.sum(LLMUsageLogModel.output_tokens), 0),
                    ).group_by(LLMUsageLogModel.provider, LLMUsageLogModel.model_id)
                )
            ).all()
            return {
                "total_calls": int(totals_row[0]),
                "total_input_tokens": int(totals_row[1]),
                "total_output_tokens": int(totals_row[2]),
                "total_cost_usd": round(float(totals_row[3]), 8),
                "by_model": [
                    {
                        "provider": r[0],
                        "model_id": r[1],
                        "calls": int(r[2]),
                        "cost_usd": round(float(r[3]), 8),
                        "input_tokens": int(r[4]),
                        "output_tokens": int(r[5]),
                    }
                    for r in by_model_rows
                ],
            }
