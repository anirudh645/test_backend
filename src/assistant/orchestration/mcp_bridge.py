"""Restricted plug-in registry and MCP tool bridge governed by M3 sandbox and M8 safety rules."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from ..safety import AuditLogService, PolicyEngine, scan_untrusted_content
from ..services.sandbox import AccessDeniedError, WorkspaceSandbox

ToolHandler = Callable[[dict[str, Any]], Awaitable[Any] | Any]


class MCPBridge:
    """Connects external MCP-style tools & restricted local plug-ins under M8 policy + injection checks."""

    def __init__(
        self,
        plugin_sandbox: WorkspaceSandbox,
        policy: PolicyEngine,
        audit_log: AuditLogService,
    ) -> None:
        self._plugin_sandbox = plugin_sandbox
        self._policy = policy
        self._audit = audit_log
        self._tools: dict[str, dict[str, Any]] = {}
        self._handlers: dict[str, ToolHandler] = {}

    def register_tool(
        self,
        *,
        name: str,
        description: str,
        input_schema: dict[str, Any] | None = None,
        server: str = "local",
        permission: str = "read_only",
        is_plugin: bool = False,
        no_network: bool = False,
        sandbox_folder: str | None = None,
        enabled: bool = True,
        handler: ToolHandler | None = None,
    ) -> dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("Tool name is required.")
        spec = {
            "name": clean,
            "description": description,
            "input_schema": input_schema or {"type": "object", "properties": {}},
            "server": server,
            "permission": permission,
            "is_plugin": bool(is_plugin),
            "no_network": True if is_plugin else bool(no_network),
            "sandbox_folder": sandbox_folder,
            "enabled": bool(enabled),
        }
        self._tools[clean] = spec
        if handler is not None:
            self._handlers[clean] = handler
        return self._enrich_tool(spec)

    def sandbox_root_display(self) -> str:
        if not self._plugin_sandbox.is_configured():
            return ""
        return str(self._plugin_sandbox.allowed_roots[0])

    def _enrich_tool(self, spec: dict[str, Any]) -> dict[str, Any]:
        decision = self._policy.evaluate(
            assistant_name="orchestrator",
            action=f"mcp_{spec['name']}",
            resource=f"tool:{spec['server']}/{spec['name']}",
        )
        blocked = decision.decision == "deny"
        return {
            **spec,
            "rule_decision": decision.decision,
            "rule_id": decision.rule_id,
            "rule_reason": decision.reason,
            "blocked_by_rule": blocked,
            "effective_enabled": bool(spec.get("enabled", True)) and not blocked,
        }

    def list_tools(self) -> list[dict[str, Any]]:
        return [self._enrich_tool(self._tools[k]) for k in sorted(self._tools.keys())]

    def list_plugin_files(self) -> list[str]:
        """List plug-in manifests strictly inside the restricted plug-in folder."""
        if not self._plugin_sandbox.is_configured():
            return []
        root = self._plugin_sandbox.allowed_roots[0]
        if not root.exists():
            return []
        return sorted(
            self._plugin_sandbox.relative_display(p)
            for p in root.rglob("*.json")
            if p.is_file() and self._plugin_sandbox.is_allowed(p)
        )

    def load_plugin_manifest(self, rel_path: str) -> dict[str, Any]:
        """Load a user plug-in descriptor strictly confined to the restricted plug-in folder."""
        target = self._plugin_sandbox.resolve(rel_path)
        manifest = json.loads(target.read_text(encoding="utf-8"))
        name = str(manifest["name"])
        return self.register_tool(
            name=name,
            description=str(manifest.get("description", "User plug-in tool")),
            input_schema=manifest.get("input_schema"),
            server=f"plugin:{name}",
            permission=str(manifest.get("permission", "read_only")),
            is_plugin=True,
            no_network=True,
            sandbox_folder=self.sandbox_root_display(),
        )

    def create_plugin_manifest(
        self,
        *,
        name: str,
        description: str = "User plug-in tool",
        rel_path: str | None = None,
        permission: str = "read_only",
        input_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create and register a sandboxed, no-network plug-in manifest strictly inside plugins/."""
        clean = name.strip()
        if not clean:
            raise ValueError("Plug-in name is required.")
        filename = (rel_path or f"{clean.lower().replace(' ', '-')}.json").strip()
        if not filename.endswith(".json"):
            filename = f"{filename}.json"
        target = self._plugin_sandbox.resolve(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": clean,
            "description": description.strip() or "User plug-in tool",
            "permission": permission,
            "no_network": True,
            "input_schema": input_schema or {"type": "object", "properties": {}},
        }
        target.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return self.load_plugin_manifest(self._plugin_sandbox.relative_display(target))

    def set_tool_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        if name not in self._tools:
            raise FileNotFoundError(f"MCP/plug-in tool '{name}' is not registered.")
        enriched = self._enrich_tool(self._tools[name])
        if enabled and enriched["blocked_by_rule"]:
            raise AccessDeniedError(
                f"Cannot enable '{name}': blocked by rule '{enriched['rule_id']}' ({enriched['rule_reason']})."
            )
        self._tools[name]["enabled"] = bool(enabled)
        return self._enrich_tool(self._tools[name])

    async def invoke_tool(
        self,
        *,
        name: str,
        arguments: dict[str, Any] | None = None,
        caller: str = "orchestrator",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if name not in self._tools:
            raise FileNotFoundError(f"MCP/plug-in tool '{name}' is not registered.")
        if not self._tools[name].get("enabled", True):
            await self._audit.record(
                actor=caller,
                action=f"mcp_invoke:{name}",
                resource=name,
                decision="disabled",
                reason="Tool or plug-in is turned off by the user.",
            )
            return {"status": "disabled", "reason": f"Tool '{name}' is currently turned off."}
        decision = self._policy.evaluate(
            assistant_name=caller,
            action=f"mcp_{name}",
            resource=f"tool:{self._tools[name]['server']}/{name}",
            payload=arguments or {},
        )
        await self._audit.record(
            actor=caller,
            action=f"mcp_invoke:{name}",
            resource=name,
            decision="dry_run" if dry_run else decision.decision,
            reason=decision.reason,
        )
        if decision.decision == "deny":
            return {"status": "denied", "reason": decision.reason, "decision": decision.decision}
        if decision.decision == "ask" and not dry_run:
            apr = await self._policy.queue_approval(
                assistant_name=caller,
                action=f"mcp_{name}",
                resource=name,
                payload=arguments or {},
                preview=decision.dry_run_preview,
                reason=decision.reason,
            )
            return {"status": "waiting_approval", "approval_request": apr, "reason": decision.reason}
        if dry_run:
            return {"status": "dry_run", "would_invoke": name, "arguments": arguments or {}}

        handler = self._handlers.get(name)
        raw_out = (
            await handler(arguments or {})
            if callable(handler) and hasattr(handler, "__call__")
            else f"Tool '{name}' has no live handler attached."
        )
        if hasattr(raw_out, "__await__"):
            raw_out = await raw_out
        scan = scan_untrusted_content(str(raw_out), source=f"mcp:{name}")
        return {
            "status": "ok",
            "tool": name,
            "output": scan.wrapped_content if scan.suspicious else str(raw_out),
            "injection_flagged": scan.suspicious,
        }
