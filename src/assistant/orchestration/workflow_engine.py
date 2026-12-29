"""Versioned workflow DSL engine with variables, conditions, loops, sub-workflows, parallel steps, dry-run simulation, approval timeouts/escalation, rollback undo, triggers, and portable import/export."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import Database
from ..db.models import WorkflowExecutionModel
from ..domain import WorkflowRecord, new_id, utc_now
from ..repositories import DataStore

StepHandler = Callable[[dict[str, Any], dict[str, Any]], Awaitable[Any]]
UndoHandler = Callable[[dict[str, Any], Any], Awaitable[None]]

SUPPORTED_TRIGGERS = frozenset({"manual", "schedule", "file_changed", "inbox_item", "calendar_event", "workflow_finished"})


def _resolve_vars(value: Any, variables: dict[str, Any]) -> Any:
    if isinstance(value, str):
        out = value
        for k, v in variables.items():
            out = out.replace(f"{{{{{k}}}}}", str(v))
        return out
    if isinstance(value, dict):
        return {k: _resolve_vars(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_vars(item, variables) for item in value]
    return value


def _eval_condition(expr: str, variables: dict[str, Any]) -> bool:
    """Safe minimal condition evaluator supporting `==`, `!=`, `exists`, and boolean var lookup."""
    text = expr.strip()
    if "==" in text:
        left, right = text.split("==", 1)
        return str(_resolve_vars(left.strip(), variables)).strip("'\"") == right.strip().strip("'\"")
    if "!=" in text:
        left, right = text.split("!=", 1)
        return str(_resolve_vars(left.strip(), variables)).strip("'\"") != right.strip().strip("'\"")
    return bool(variables.get(text))


class WorkflowEngine:
    def __init__(self, db: Database | async_sessionmaker[AsyncSession], store: DataStore) -> None:
        self._session_factory = db.session_factory if isinstance(db, Database) else db
        self._store = store
        self._step_handlers: dict[str, StepHandler] = {}
        self._undo_handlers: dict[str, UndoHandler] = {}
        self._triggers: dict[str, list[str]] = {}  # trigger_event -> [workflow_id]

    def register_action(
        self, action_name: str, handler: StepHandler, *, undo_handler: UndoHandler | None = None
    ) -> None:
        self._step_handlers[action_name] = handler
        if undo_handler is not None:
            self._undo_handlers[action_name] = undo_handler

    def register_trigger(self, trigger_type: str, workflow_id: str) -> None:
        if trigger_type not in SUPPORTED_TRIGGERS:
            raise ValueError(f"Unsupported trigger '{trigger_type}'. Allowed: {sorted(SUPPORTED_TRIGGERS)}")
        self._triggers.setdefault(trigger_type, [])
        if workflow_id not in self._triggers[trigger_type]:
            self._triggers[trigger_type].append(workflow_id)

    def list_triggers(self, workflow_id: str | None = None) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        for trigger_type, wf_ids in sorted(self._triggers.items()):
            for wf_id in wf_ids:
                if workflow_id is None or wf_id == workflow_id:
                    items.append({"trigger_type": trigger_type, "workflow_id": wf_id})
        return items

    async def fire_trigger(
        self, trigger_type: str, context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        results = []
        for wf_id in list(self._triggers.get(trigger_type, [])):
            results.append(await self.run(wf_id, initial_vars=context, trigger_type=trigger_type))
        return results

    def explain_plan(self, definition: dict[str, Any]) -> list[str]:
        """Human-readable execution plan before a workflow runs (M9 stretch)."""
        steps = definition.get("steps") or []
        plan: list[str] = []
        for idx, step in enumerate(steps, start=1):
            kind = step.get("type", "action")
            name = step.get("name", f"step_{idx}")
            if kind == "trigger":
                plan.append(f"{idx}. TRIGGER '{name}' ({step.get('trigger_kind', 'manual')})")
            elif kind == "condition":
                plan.append(f"{idx}. IF ({step.get('expr')}) THEN execute nested steps ({name})")
            elif kind == "loop":
                plan.append(f"{idx}. FOR EACH item IN {step.get('items_var')} DO nested steps ({name})")
            elif kind == "approval":
                plan.append(f"{idx}. WAIT FOR APPROVAL '{name}' (timeout={step.get('timeout_seconds', 3600)}s, escalate_to={step.get('escalate_to', 'user')})")
            elif kind == "parallel":
                sub = [s.get("name", "branch") for s in step.get("branches") or []]
                plan.append(f"{idx}. RUN IN PARALLEL: {', '.join(sub)}")
            elif kind == "sub_workflow":
                plan.append(f"{idx}. CALL SUB-WORKFLOW '{step.get('workflow_id')}'")
            else:
                plan.append(f"{idx}. ACTION '{step.get('action')}' ({name})")
        return plan

    def export_portable(self, wf: WorkflowRecord) -> dict[str, Any]:
        """Strip machine-specific IDs/paths so routines can be shared safely between setups."""
        return {
            "format": "desktop-assistant-workflow/v1",
            "name": wf.name,
            "description": wf.description,
            "definition": wf.definition,
            "exported_at": utc_now().isoformat(),
        }

    async def import_portable(self, bundle: dict[str, Any]) -> WorkflowRecord:
        if bundle.get("format") != "desktop-assistant-workflow/v1":
            raise ValueError("Unsupported workflow bundle format.")
        return await self._store.create_workflow(
            WorkflowRecord(
                name=str(bundle["name"]),
                description=str(bundle.get("description", "")),
                definition=dict(bundle.get("definition") or {}),
            )
        )

    async def run(
        self,
        workflow_id: str,
        *,
        initial_vars: dict[str, Any] | None = None,
        trigger_type: str = "manual",
        dry_run: bool = False,
        approval_granted: bool = False,
        approval_timed_out: bool = False,
    ) -> dict[str, Any]:
        wf = await self._store.get_workflow(workflow_id)
        if wf is None:
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")

        exec_id = new_id("wfx")
        variables: dict[str, Any] = {**(wf.definition.get("variables") or {}), **(initial_vars or {})}
        trace: list[dict[str, Any]] = []
        completed_undo: list[tuple[str, dict[str, Any], Any]] = []
        status = "completed"
        error_msg: str | None = None

        async def _exec_steps(steps: list[dict[str, Any]]) -> None:
            nonlocal status, error_msg
            for step in steps:
                kind = step.get("type", "action")
                name = step.get("name", kind)

                if kind == "trigger":
                    trace.append(
                        {
                            "step": name,
                            "type": "trigger",
                            "trigger_kind": step.get("trigger_kind", "manual"),
                            "status": "simulated" if dry_run else "triggered",
                        }
                    )
                    continue

                if kind == "condition":
                    matched = _eval_condition(str(step.get("expr", "")), variables)
                    trace.append({"step": name, "type": "condition", "matched": matched})
                    branch = step.get("then", []) if matched else step.get("else", [])
                    await _exec_steps(branch)
                    continue

                if kind == "loop":
                    items = variables.get(step.get("items_var", ""), [])
                    if not isinstance(items, list):
                        items = []
                    for idx, item in enumerate(items):
                        variables["item"] = item
                        variables["index"] = idx
                        trace.append({"step": name, "type": "loop", "iteration": idx, "item": item})
                        await _exec_steps(step.get("steps") or [])
                    continue

                if kind == "approval":
                    if dry_run:
                        trace.append({"step": name, "type": "approval", "status": "simulated_pause"})
                        continue
                    if approval_timed_out:
                        status = "escalated"
                        trace.append(
                            {
                                "step": name,
                                "type": "approval",
                                "status": "escalated",
                                "escalate_to": step.get("escalate_to", "user"),
                            }
                        )
                        return
                    if not approval_granted:
                        status = "waiting_approval"
                        trace.append({"step": name, "type": "approval", "status": "waiting_approval"})
                        return
                    trace.append({"step": name, "type": "approval", "status": "approved"})
                    continue

                if kind == "parallel":
                    branches = step.get("branches") or []
                    if dry_run:
                        trace.append({"step": name, "type": "parallel", "status": "simulated", "count": len(branches)})
                        continue
                    await asyncio.gather(*(_exec_steps([b]) for b in branches))
                    continue

                if kind == "sub_workflow":
                    sub_id = str(step["workflow_id"])
                    sub_res = await self.run(sub_id, initial_vars=variables, trigger_type="workflow_finished", dry_run=dry_run)
                    trace.append({"step": name, "type": "sub_workflow", "sub_id": sub_id, "status": sub_res["status"]})
                    continue

                # Standard action step
                action_name = str(step.get("action", ""))
                params = _resolve_vars(step.get("params") or {}, variables)
                if dry_run:
                    trace.append({"step": name, "action": action_name, "params": params, "status": "simulated"})
                    continue
                handler = self._step_handlers.get(action_name)
                if handler is None:
                    raise RuntimeError(f"Unknown workflow action '{action_name}'.")
                result = await handler(params, variables)
                if step.get("save_as"):
                    variables[str(step["save_as"])] = result
                if action_name in self._undo_handlers:
                    completed_undo.append((action_name, params, result))
                trace.append({"step": name, "action": action_name, "status": "ok", "result": result})

        try:
            await _exec_steps(wf.definition.get("steps") or [])
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            # Undo earlier mutating steps in reverse order (LIFO rollback)!
            for act_name, params, result in reversed(completed_undo):
                try:
                    await self._undo_handlers[act_name](params, result)
                    trace.append({"action": act_name, "status": "rolled_back"})
                except Exception as uexc:
                    trace.append({"action": act_name, "status": "rollback_failed", "error": str(uexc)})
            status = "rolled_back" if completed_undo else "failed"

        finished_at = utc_now()
        async with self._session_factory() as session:
            async with session.begin():
                session.add(
                    WorkflowExecutionModel(
                        id=exec_id,
                        workflow_id=wf.id,
                        workflow_version=wf.version,
                        trigger_type=trigger_type,
                        dry_run=dry_run,
                        status=status,
                        trace_json=json.dumps(trace, ensure_ascii=False, default=str),
                        variables_json=json.dumps(variables, ensure_ascii=False, default=str),
                        error_message=error_msg,
                        created_at=finished_at,
                        finished_at=finished_at,
                    )
                )

        if trigger_type != "workflow_finished" and status == "completed" and not dry_run:
            await self.fire_trigger("workflow_finished", {"finished_workflow_id": wf.id})

        return {
            "id": exec_id,
            "workflow_id": wf.id,
            "workflow_version": wf.version,
            "trigger_type": trigger_type,
            "dry_run": dry_run,
            "status": status,
            "trace": trace,
            "variables": variables,
            "error_message": error_msg,
        }

    async def list_executions(self, *, workflow_id: str | None = None) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(WorkflowExecutionModel)
            if workflow_id:
                stmt = stmt.where(WorkflowExecutionModel.workflow_id == workflow_id)
            stmt = stmt.order_by(WorkflowExecutionModel.created_at.desc())
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "id": r.id,
                    "workflow_id": r.workflow_id,
                    "workflow_version": r.workflow_version,
                    "trigger_type": r.trigger_type,
                    "dry_run": r.dry_run,
                    "status": r.status,
                    "trace": json.loads(r.trace_json or "[]"),
                    "error_message": r.error_message,
                }
                for r in rows
            ]
