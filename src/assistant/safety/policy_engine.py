"""Settings-driven policy/rule engine, persistent approval queue, and dry-run preview."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from datetime import timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import ApprovalRequestModel
from ..domain import new_id, utc_now

DEFAULT_RULES: list[dict[str, Any]] = [
    {
        "id": "deny-private-journal",
        "assistant": "accountant",
        "action": "*",
        "resource_pattern": "*journal*",
        "decision": "deny",
        "reason": "Accountant assistant may never access private journal files.",
    },
    {
        "id": "ask-destructive-delete",
        "assistant": "*",
        "action": "delete_*",
        "resource_pattern": "*",
        "decision": "ask",
        "reason": "Destructive deletions require explicit user approval.",
    },
    {
        "id": "ask-external-send",
        "assistant": "*",
        "action": "send_*",
        "resource_pattern": "*",
        "decision": "ask",
        "reason": "External/outbound send actions require explicit user approval.",
    },
    {
        "id": "ask-restricted-read",
        "assistant": "*",
        "action": "read_*",
        "sensitivity": "restricted",
        "resource_pattern": "*",
        "decision": "ask",
        "reason": "Reading restricted material requires explicit approval.",
    },
]


@dataclass(frozen=True)
class PolicyDecision:
    decision: str  # "allow", "ask", "deny"
    rule_id: str
    reason: str
    dry_run_preview: dict[str, Any]


def _iso(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class PolicyEngine:
    """Evaluates JSON-configurable rules BEFORE every assistant action and queues approvals."""

    def __init__(
        self,
        db: Database | async_sessionmaker[AsyncSession],
        *,
        rules: list[dict[str, Any]] | None = None,
        per_assistant_spend_limits: dict[str, float] | None = None,
    ) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db
        self.rules: list[dict[str, Any]] = list(DEFAULT_RULES if rules is None else rules)
        self.per_assistant_spend_limits: dict[str, float] = dict(per_assistant_spend_limits or {})

    def set_rules(self, rules: list[dict[str, Any]]) -> None:
        self.rules = list(rules)

    def list_rules(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rules]

    def evaluate(
        self,
        *,
        assistant_name: str,
        action: str,
        resource: str = "",
        sensitivity: str = "internal",
        estimated_cost_usd: float = 0.0,
        current_spend_usd: float = 0.0,
        payload: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        # 1. Per-assistant spend limit check
        limit = self.per_assistant_spend_limits.get(assistant_name)
        if limit is not None and (current_spend_usd + estimated_cost_usd) > limit:
            return PolicyDecision(
                decision="deny",
                rule_id="spend_limit",
                reason=(
                    f"Assistant '{assistant_name}' would exceed spend limit "
                    f"(${current_spend_usd + estimated_cost_usd:.4f} > ${limit:.4f})."
                ),
                dry_run_preview={"would_execute": False, "action": action, "resource": resource, "blocked_by": "spend_limit"},
            )

        # 2. First-match settings-driven rule evaluation
        for rule in self.rules:
            r_asst = str(rule.get("assistant", "*"))
            r_act = str(rule.get("action", "*"))
            r_res = str(rule.get("resource_pattern", "*"))
            r_sens = rule.get("sensitivity")
            if not fnmatch.fnmatch(assistant_name.lower(), r_asst.lower()):
                continue
            if not fnmatch.fnmatch(action.lower(), r_act.lower()):
                continue
            if not fnmatch.fnmatch(resource.lower(), r_res.lower()):
                continue
            if r_sens and str(r_sens).lower() != sensitivity.lower():
                continue
            decision = str(rule.get("decision", "ask")).lower()
            return PolicyDecision(
                decision=decision,
                rule_id=str(rule.get("id", "custom")),
                reason=str(rule.get("reason", "Matched configured policy rule.")),
                dry_run_preview={
                    "dry_run": True,
                    "would_execute": decision == "allow",
                    "requires_approval": decision == "ask",
                    "assistant": assistant_name,
                    "action": action,
                    "resource": resource,
                    "sensitivity": sensitivity,
                    "payload_preview": payload or {},
                },
            )

        return PolicyDecision(
            decision="allow",
            rule_id="default_allow",
            reason="No restricting rule matched.",
            dry_run_preview={
                "dry_run": True,
                "would_execute": True,
                "requires_approval": False,
                "assistant": assistant_name,
                "action": action,
                "resource": resource,
                "payload_preview": payload or {},
            },
        )

    async def queue_approval(
        self,
        *,
        assistant_name: str,
        action: str,
        resource: str,
        payload: dict[str, Any],
        preview: dict[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        req_id = new_id("apr")
        now = utc_now()
        row = ApprovalRequestModel(
            id=req_id,
            assistant_name=assistant_name,
            action=action,
            resource=resource,
            payload_json=json.dumps(payload, ensure_ascii=False, default=str),
            dry_run_preview_json=json.dumps(preview, ensure_ascii=False, default=str),
            reason=reason,
            status="pending",
            created_at=now,
        )
        async with self._session_factory() as session:
            async with session.begin():
                session.add(row)
        return self._row_to_dict(row)

    async def list_approvals(self, *, status: str | None = "pending") -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(ApprovalRequestModel)
            if status:
                stmt = stmt.where(ApprovalRequestModel.status == status)
            stmt = stmt.order_by(ApprovalRequestModel.created_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_dict(r) for r in rows]

    async def resolve_approval(
        self, approval_id: str, *, approved: bool, resolved_by: str = "user"
    ) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.get(ApprovalRequestModel, approval_id)
                if row is None:
                    return None
                row.status = "approved" if approved else "rejected"
                row.resolved_by = resolved_by
                row.resolved_at = utc_now()
                return self._row_to_dict(row)

    def _row_to_dict(self, r: ApprovalRequestModel) -> dict[str, Any]:
        return {
            "id": r.id,
            "assistant_name": r.assistant_name,
            "action": r.action,
            "resource": r.resource,
            "payload": json.loads(r.payload_json or "{}"),
            "dry_run_preview": json.loads(r.dry_run_preview_json or "{}"),
            "reason": r.reason,
            "status": r.status,
            "resolved_by": r.resolved_by,
            "created_at": _iso(r.created_at),
            "resolved_at": _iso(r.resolved_at),
        }
