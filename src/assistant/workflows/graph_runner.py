"""Durable LangGraph run manager supporting resume, checkpoint inspection, replay, branching, and side-by-side comparison."""

from __future__ import annotations

from typing import Any

from ..domain import new_id
from ..repositories.workflow_memory_repository import WorkflowMemoryRepository
from ..services.progress import ProgressHub


class DurableGraphRunner:
    """Tracks durable workflow executions and enables replay, branching, and comparison."""

    def __init__(
        self,
        repo: WorkflowMemoryRepository,
        progress: ProgressHub,
    ) -> None:
        self._repo = repo
        self._progress = progress

    async def execute(
        self,
        *,
        workflow_name: str,
        input_data: dict[str, Any],
        coro_fn,
        thread_id: str | None = None,
        parent_thread_id: str | None = None,
        parent_checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        tid = thread_id or new_id("thr")
        run = await self._repo.create_run(
            thread_id=tid,
            workflow_name=workflow_name,
            input_data=input_data,
            parent_thread_id=parent_thread_id,
            parent_checkpoint_id=parent_checkpoint_id,
        )
        await self._progress.publish(
            channel="workflow",
            item_id=run["id"],
            status="running",
            progress=0.1,
            message=f"Started {workflow_name} (thread={tid})",
        )
        try:
            output = await coro_fn(input_data)
            finished = await self._repo.finish_run(
                run["id"], status="completed", output_data=output
            )
            await self._progress.publish(
                channel="workflow",
                item_id=run["id"],
                status="completed",
                progress=1.0,
                message=f"Completed {workflow_name}",
            )
            return finished  # type: ignore[return-value]
        except Exception as exc:
            failed = await self._repo.finish_run(
                run["id"], status="failed", error_message=f"{type(exc).__name__}: {exc}"
            )
            await self._progress.publish(
                channel="workflow",
                item_id=run["id"],
                status="failed",
                message=f"{type(exc).__name__}: {exc}",
            )
            return failed  # type: ignore[return-value]

    async def branch_and_replay(
        self,
        source_run_id: str,
        *,
        coro_fn,
        input_overrides: dict[str, Any] | None = None,
        checkpoint_id: str = "start",
    ) -> dict[str, Any]:
        src = await self._repo.get_run(source_run_id)
        if src is None:
            raise FileNotFoundError(f"Workflow run '{source_run_id}' not found.")
        merged_input = {**(src["input"] or {}), **(input_overrides or {})}
        return await self.execute(
            workflow_name=src["workflow_name"],
            input_data=merged_input,
            coro_fn=coro_fn,
            thread_id=new_id("thr"),
            parent_thread_id=src["thread_id"],
            parent_checkpoint_id=checkpoint_id,
        )

    async def compare_runs(self, run_a_id: str, run_b_id: str) -> dict[str, Any]:
        a = await self._repo.get_run(run_a_id)
        b = await self._repo.get_run(run_b_id)
        if a is None or b is None:
            raise FileNotFoundError("One or both workflow runs were not found.")
        out_a = a.get("output") or {}
        out_b = b.get("output") or {}
        keys = sorted(set(out_a.keys()) | set(out_b.keys()))
        diffs = {k: {"run_a": out_a.get(k), "run_b": out_b.get(k)} for k in keys if out_a.get(k) != out_b.get(k)}
        return {
            "run_a_id": run_a_id,
            "run_b_id": run_b_id,
            "workflow_a": a["workflow_name"],
            "workflow_b": b["workflow_name"],
            "different_keys": sorted(diffs.keys()),
            "diffs": diffs,
        }
