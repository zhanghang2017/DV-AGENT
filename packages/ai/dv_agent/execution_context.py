"""Minimal execution context contract exposed by RunSession and parallel workers."""

from __future__ import annotations

from typing import Any, Protocol


class ExecutionContext(Protocol):
    """Restricted runtime contract visible to executors, loops, and capability modules."""

    config: Any
    host: Any
    event: Any
    changed: Any
    execution: Any
    response_clock: Any
    media: Any
    browser_state: Any
    parallel_tracker: Any
    active_tool_call_id: str
    user_handoff_requested: bool

    async def checkpoint(self) -> None: ...

    async def permission(self, waiting: bool) -> None: ...

    async def wait_interaction(self, kind: str, payload: dict) -> dict: ...

    async def run_user_handoff(self) -> dict: ...

    async def run_skill_workflow(self, context: Any, workflow: dict) -> dict: ...
