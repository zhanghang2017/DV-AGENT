import asyncio
import unittest
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.parallel import RunParallelTracker, build_worker_registry, run_parallel_tasks
from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry


class TestParallelOrchestration(unittest.IsolatedAsyncioTestCase):
    def test_worker_registry_allows_only_safe_readonly_tools(self):
        reg = ToolRegistry()

        async def noop(_args):
            return {}

        for name, cls in (
            ("browser_read", "readonly"),
            ("browser_click", "side_effect"),
            ("browser_navigate", "navigation"),
            ("parallel_tasks", "readonly"),
            ("plan_submit", "control"),
            ("mcp_figma_read", "readonly"),
        ):
            reg.register({"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}}, noop, classification=cls)

        worker_reg = build_worker_registry(reg)
        self.assertEqual(set(worker_reg.entries.keys()), {"browser_read", "mcp_figma_read"})

    async def test_parent_cancellation_cancels_and_awaits_all_workers(self):
        started = asyncio.Event()
        cleaned = []

        class SlowModel:
            async def complete(self, *_a, **_kw):
                started.set()
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    cleaned.append("cancelled")
                    raise
                return {"content": "never"}

        tracker = RunParallelTracker()
        parent_run = {"runId": "parent_1", "tabId": "t1", "metrics": {}}
        parent_chat = {"id": "chat_1", "messages": [], "context": {"tokens": 0, "limit": 128000}}
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=SlowModel(),
            parallel_tracker=tracker,
            checkpoint=None,
            host=None,
        )
        parent_ctx = RunContext(parent_run, parent_chat, {"model": "m"}, "k", ToolRegistry(), parent_rt)

        parent_task = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "a"}, {"id": "w2", "prompt": "b"}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 3)
        except TimeoutError:
            if parent_task.done():
                self.fail(f"Workers finished before requesting the model: {parent_task.result()!r}")
            parent_task.cancel()
            await asyncio.gather(parent_task, return_exceptions=True)
            raise
        parent_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await parent_task

        self.assertEqual(len(tracker.active_tasks), 0)
        self.assertGreaterEqual(len(cleaned), 1)

    async def test_low_parent_budget_rejects_parallel_spawn(self):
        parent_run = {"runId": "parent_2", "tabId": "t1"}
        ledger = ExecutionLedger(parent_run, {"executionLimits": {"maxModelRequests": 45}})
        parent_run["metrics"]["modelRequests"] = 43
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=SimpleNamespace(),
            execution=ledger,
        )
        parent_ctx = RunContext(parent_run, {"id": "c2", "messages": []}, {"model": "m"}, "k", ToolRegistry(), parent_rt)
        with self.assertRaises(AppError) as ctx:
            await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "a"}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        self.assertEqual(ctx.exception.code, "BUDGET_LOW")


if __name__ == "__main__":
    unittest.main()
