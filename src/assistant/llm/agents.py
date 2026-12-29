"""First M5 assistants routed strictly through LLMGateway and existing M3 services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from ..config import SettingsManager
from ..domain import ActorType, ConversationRecord, MessageRecord, Priority, TaskStatus
from ..repositories import DataStore
from ..services import CalendarService, TaskService
from .gateway import GatewayResponse, LLMGateway


@dataclass
class AssistantReply:
    assistant: str
    conversation_id: str
    reply: str
    model_id: str
    provider: str
    cost_usd: float
    is_fallback: bool
    tool_calls_executed: list[dict[str, Any]]


def _compact_history(
    messages: list[MessageRecord], *, max_recent: int = 8
) -> list[BaseMessage]:
    """Keep recent turns AND pin early preferences/constraints (e.g. 'never schedule on Fridays')."""
    if len(messages) <= max_recent:
        return [
            HumanMessage(content=m.content) if m.role == ActorType.USER else AIMessage(content=m.content)
            for m in messages
        ]
    older = messages[:-max_recent]
    recent = messages[-max_recent:]
    pin_keywords = ("prefer", "always", "never", "remember", "concise", "short", "call me", "don't", "do not")
    pinned = [
        m.content
        for m in older
        if m.role == ActorType.USER and any(kw in m.content.lower() for kw in pin_keywords)
    ]
    out: list[BaseMessage] = []
    if pinned:
        out.append(
            SystemMessage(
                content="Pinned preferences/constraints from earlier in this conversation:\n- "
                + "\n- ".join(pinned[:6])
            )
        )
    for m in recent:
        out.append(
            HumanMessage(content=m.content) if m.role == ActorType.USER else AIMessage(content=m.content)
        )
    return out


class BaseAssistant:
    def __init__(
        self,
        name: str,
        system_prompt: str,
        gateway: LLMGateway,
        store: DataStore,
        settings_manager: SettingsManager,
        *,
        tools: list[Any] | None = None,
    ) -> None:
        self.name = name
        self.system_prompt = system_prompt
        self._gateway = gateway
        self._store = store
        self._settings_manager = settings_manager
        self._tools = tools or []

    def _build_system_message(self) -> SystemMessage:
        s = self._settings_manager.get()
        style = (
            f"Style preferences: tone={s.tone}, verbosity={s.verbosity}, "
            f"formality={s.formality}, persona={s.persona}, timezone={s.timezone}."
        )
        return SystemMessage(content=f"{self.system_prompt}\n{style}")

    async def chat(
        self,
        user_message: str,
        *,
        conversation_id: str | None = None,
        model_id: str | None = None,
    ) -> AssistantReply:
        if conversation_id:
            conv = await self._store.get_conversation(conversation_id)
            if conv is None:
                conv = await self._store.create_conversation(
                    ConversationRecord(id=conversation_id, title=user_message[:60])
                )
        else:
            conv = await self._store.create_conversation(
                ConversationRecord(title=user_message[:60])
            )

        await self._store.add_message(
            MessageRecord(conversation_id=conv.id, role=ActorType.USER, content=user_message)
        )
        loaded = await self._store.get_conversation(conv.id)
        history_msgs = _compact_history(loaded.messages if loaded else [])
        messages: list[BaseMessage] = [self._build_system_message(), *history_msgs]

        executed_tools: list[dict[str, Any]] = []
        total_cost = 0.0
        tool_map = {t.name: t for t in self._tools}

        # Single gateway loop supporting tool calls (max 3 tool rounds)
        last_resp: GatewayResponse | None = None
        for _ in range(4):
            resp = await self._gateway.invoke(
                messages,
                assistant_name=self.name,
                model_id=model_id,
                tools=self._tools if self._tools else None,
            )
            last_resp = resp
            total_cost += resp.cost_usd
            tool_calls = getattr(resp.raw_message, "tool_calls", None) or []
            if not tool_calls or not tool_map:
                break
            messages.append(resp.raw_message)
            for tc in tool_calls:
                tname = tc.get("name", "")
                targs = tc.get("args") or {}
                tid = tc.get("id", tname)
                if tname in tool_map:
                    t_result = await tool_map[tname].ainvoke(targs)
                    executed_tools.append({"tool": tname, "args": targs, "result": str(t_result)})
                    messages.append(ToolMessage(content=str(t_result), tool_call_id=tid))
                else:
                    messages.append(ToolMessage(content=f"Unknown tool: {tname}", tool_call_id=tid))

        assert last_resp is not None
        await self._store.add_message(
            MessageRecord(conversation_id=conv.id, role=ActorType.ASSISTANT, content=last_resp.text)
        )
        return AssistantReply(
            assistant=self.name,
            conversation_id=conv.id,
            reply=last_resp.text,
            model_id=last_resp.model_id,
            provider=last_resp.provider,
            cost_usd=round(total_cost, 8),
            is_fallback=last_resp.is_fallback,
            tool_calls_executed=executed_tools,
        )


class AssistantRegistry:
    def __init__(self, assistants: dict[str, BaseAssistant]) -> None:
        self._assistants = assistants

    def get(self, name: str) -> BaseAssistant:
        key = name.strip().lower()
        if key not in self._assistants:
            raise KeyError(
                f"Unknown assistant '{name}'. Available: {sorted(self._assistants.keys())}"
            )
        return self._assistants[key]

    def list_names(self) -> list[str]:
        return sorted(self._assistants.keys())


def build_default_assistants(
    gateway: LLMGateway,
    store: DataStore,
    settings_manager: SettingsManager,
    calendar_service: CalendarService,
    task_service: TaskService,
    *,
    vocabulary: list[dict[str, str]] | None = None,
) -> AssistantRegistry:
    vocab_hint = ""
    if vocabulary:
        vocab_lines = [f"- {v['term']}: {v['meaning']}" for v in vocabulary if "term" in v and "meaning" in v]
        if vocab_lines:
            vocab_hint = "\nUser vocabulary:\n" + "\n".join(vocab_lines)

    @tool
    async def list_tasks_tool(status: str = "") -> str:
        """List tasks from the user's task manager, optionally filtered by status (open/in_progress/done)."""
        st = TaskStatus(status) if status in {"open", "in_progress", "done", "cancelled"} else None
        tasks = await task_service.list(status=st)
        return "\n".join(f"[{t.id}] (v{t.version}) {t.title} [{t.status.value}/{t.priority.value}]" for t in tasks) or "No tasks."

    @tool
    async def create_task_tool(title: str, description: str = "", priority: str = "medium") -> str:
        """Create a new task using the local TaskService."""
        pr = Priority(priority) if priority in {"low", "medium", "high", "urgent"} else Priority.MEDIUM
        created = await task_service.create(title=title, description=description, priority=pr, actor="task_assistant")
        return f"Created task {created.id}: {created.title} (v{created.version})"

    @tool
    async def complete_task_tool(task_id: str, expected_version: int) -> str:
        """Mark an existing task as done (requires current version number)."""
        updated = await task_service.update(
            task_id, {"status": TaskStatus.DONE}, expected_version=expected_version, actor="task_assistant"
        )
        return f"Completed task {updated.id}: {updated.title} (v{updated.version})"

    @tool
    async def list_events_tool() -> str:
        """List calendar events from the local CalendarService."""
        events = await calendar_service.list()
        return "\n".join(
            f"[{e.id}] (v{e.version}) {e.title} {e.start_at.isoformat()} -> {e.end_at.isoformat()} ({e.timezone})"
            for e in events
        ) or "No events."

    general = BaseAssistant(
        "general",
        "You are a helpful, accurate local desktop assistant. Be concise and avoid unnecessary filler.",
        gateway,
        store,
        settings_manager,
    )
    personalized = BaseAssistant(
        "personalized",
        f"You are a personalised executive assistant who respects user preferences, style, and terms.{vocab_hint}",
        gateway,
        store,
        settings_manager,
    )
    calendar_asst = BaseAssistant(
        "calendar",
        "You are a calendar assistant. Use tools to read and update events through CalendarService. Never invent dates.",
        gateway,
        store,
        settings_manager,
        tools=[list_events_tool],
    )
    task_asst = BaseAssistant(
        "task",
        "You are a task assistant. Use tools to create, list, and complete tasks through TaskService.",
        gateway,
        store,
        settings_manager,
        tools=[list_tasks_tool, create_task_tool, complete_task_tool],
    )

    return AssistantRegistry(
        {
            "general": general,
            "personalized": personalized,
            "calendar": calendar_asst,
            "task": task_asst,
        }
    )
