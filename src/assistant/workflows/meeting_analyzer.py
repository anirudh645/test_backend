"""Meeting notes analyzer LangGraph workflow with parallel branches, partial-failure handling, speaker attribution, trends, and idempotent commitments."""

from __future__ import annotations

import hashlib
import re
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from ..domain import Priority
from ..repositories.workflow_memory_repository import WorkflowMemoryRepository
from ..services.task_service import TaskService

_LINE_RE = re.compile(r"^\[(?P<ts>\d{2}:\d{2}:\d{2})\]\s*(?P<speaker>[^:]+):\s*(?P<text>.+)$")
_COMMIT_MARKERS = (
    "i'll ",
    "i will ",
    "somebody needs to",
    "we need to",
    "can you keep sending",
    "will send",
    "action:",
    "follow up",
    "please share",
)
_DUE_RE = re.compile(
    r"(?i)\b(by\s+(?:the\s+)?[A-Za-z0-9\s]+?(?:March|April|May|June|July|August|September|October|November|December|Friday|Monday|tomorrow|end of week)|four o'clock|friday)\b"
)


class MeetingState(TypedDict, total=False):
    transcript: str
    meeting_title: str
    meeting_date: str
    participants: list[str]
    statements: list[dict[str, str]]
    commitments_found: list[dict[str, Any]]
    created_tasks: list[dict[str, Any]]
    trends: list[str]
    branch_errors: list[str]
    simulate_trend_failure: bool


def _parse_transcript_node(state: MeetingState) -> dict[str, Any]:
    lines = state.get("transcript", "").splitlines()
    title = state.get("meeting_title") or (lines[0].strip() if lines else "Untitled Meeting")
    date_str = state.get("meeting_date") or ""
    participants: list[str] = []
    statements: list[dict[str, str]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("date:") and not date_str:
            date_str = stripped.split(":", 1)[1].strip()
            continue
        if stripped.lower().startswith("participants:"):
            raw_p = stripped.split(":", 1)[1].strip()
            participants = [p.strip() for p in raw_p.split(",") if p.strip()]
            continue
        m = _LINE_RE.match(stripped)
        if m:
            statements.append(
                {
                    "timestamp": m.group("ts"),
                    "speaker": m.group("speaker").strip(),
                    "text": m.group("text").strip(),
                }
            )
    return {
        "meeting_title": title,
        "meeting_date": date_str,
        "participants": participants,
        "statements": statements,
    }


def _extract_commitments_node(state: MeetingState) -> dict[str, Any]:
    found: list[dict[str, Any]] = []
    title = state.get("meeting_title", "Meeting")
    for st in state.get("statements") or []:
        low = st["text"].lower()
        if any(marker in low for marker in _COMMIT_MARKERS):
            owner: str | None = st["speaker"]
            if "somebody needs to" in low or "we need to" in low:
                owner = None  # Ambiguous owner flagged explicitly
            due_match = _DUE_RE.search(st["text"])
            due_hint = due_match.group(1).strip() if due_match else None
            # Stable source hash ensures re-running the exact transcript NEVER creates duplicates!
            digest = hashlib.sha256(
                f"{title}|{st['speaker']}|{st['text'].strip().lower()}".encode("utf-8")
            ).hexdigest()
            found.append(
                {
                    "source_hash": digest,
                    "speaker": st["speaker"],
                    "owner": owner,
                    "statement": st["text"],
                    "due_hint": due_hint,
                }
            )
    return {"commitments_found": found}


def _merge_list(left: list[str] | None, right: list[str] | None) -> list[str]:
    return [*(left or []), *(right or [])]


class MeetingAnalyzerWorkflow:
    """Parallel LangGraph analyzer extracting attributed commitments & cross-meeting trends."""

    def __init__(self, repo: WorkflowMemoryRepository, task_service: TaskService) -> None:
        self._repo = repo
        self._tasks = task_service
        self._graph = self._build()

    def _build(self):
        async def persist_commitments_node(state: MeetingState) -> dict[str, Any]:
            created_tasks: list[dict[str, Any]] = []
            title = state.get("meeting_title", "Meeting")
            mdate = state.get("meeting_date", "")
            for item in state.get("commitments_found") or []:
                existing = await self._repo.get_commitment_by_hash(item["source_hash"])
                if existing is not None:
                    continue
                due_note = f" (due hint: {item['due_hint']})" if item["due_hint"] else " (no due date stated)"
                owner_note = item["owner"] or "Unassigned"
                task = await self._tasks.create(
                    title=item["statement"][:120],
                    description=f"From '{title}' ({mdate}) — speaker: {item['speaker']}, owner: {owner_note}{due_note}",
                    priority=Priority.MEDIUM,
                    actor="meeting_analyzer",
                )
                commitment, is_new = await self._repo.create_commitment(
                    source_hash=item["source_hash"],
                    meeting_title=title,
                    meeting_date=mdate,
                    speaker=item["speaker"],
                    owner=item["owner"],
                    statement=item["statement"],
                    due_hint=item["due_hint"],
                    task_id=task.id,
                )
                if is_new:
                    created_tasks.append({"task_id": task.id, "commitment_id": commitment["id"], "statement": item["statement"]})
            return {"created_tasks": created_tasks}

        async def trends_node(state: MeetingState) -> dict[str, Any]:
            # Partial-failure rule: if trend branch fails, record error and let commitment branch finish!
            try:
                if state.get("simulate_trend_failure"):
                    raise RuntimeError("Simulated trend branch failure")
                existing = await self._repo.list_commitments()
                open_by_speaker: dict[str, int] = {}
                for c in existing:
                    if c["status"] == "open":
                        key = c["owner"] or "Unassigned"
                        open_by_speaker[key] = open_by_speaker.get(key, 0) + 1
                trends = [
                    f"{owner}: {count} open commitment(s) across tracked meetings"
                    for owner, count in sorted(open_by_speaker.items(), key=lambda kv: -kv[1])
                ]
                return {"trends": trends, "branch_errors": []}
            except Exception as exc:
                return {"trends": [], "branch_errors": [f"trends_branch: {type(exc).__name__}: {exc}"]}

        builder = StateGraph(MeetingState)
        builder.add_node("parse_transcript", _parse_transcript_node)
        builder.add_node("extract_commitments", _extract_commitments_node)
        builder.add_node("persist_commitments", persist_commitments_node)
        builder.add_node("detect_trends", trends_node)

        builder.add_edge(START, "parse_transcript")
        # Parallel fan-out: commitment extraction AND trend detection run concurrently
        builder.add_edge("parse_transcript", "extract_commitments")
        builder.add_edge("parse_transcript", "detect_trends")
        builder.add_edge("extract_commitments", "persist_commitments")
        builder.add_edge("persist_commitments", END)
        builder.add_edge("detect_trends", END)
        return builder.compile()

    async def analyze(
        self,
        transcript: str,
        *,
        meeting_title: str | None = None,
        meeting_date: str | None = None,
        simulate_trend_failure: bool = False,
    ) -> dict[str, Any]:
        state: MeetingState = {
            "transcript": transcript,
            "simulate_trend_failure": simulate_trend_failure,
        }
        if meeting_title:
            state["meeting_title"] = meeting_title
        if meeting_date:
            state["meeting_date"] = meeting_date
        result = await self._graph.ainvoke(state)
        return dict(result)
