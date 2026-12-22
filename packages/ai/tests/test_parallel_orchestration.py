import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.context import ExecutionConfig
from dv_agent.errors import AppError, BudgetExceeded
from dv_agent.execution import ExecutionLedger
from dv_agent.parallel import RunParallelTracker, build_worker_registry, run_parallel_tasks, synthesize_worker_timeout
from dv_agent.runtime import AgentExecutor, RunContext, TaskRuntime, ToolRegistry


class TestParallelOrchestration(unittest.IsolatedAsyncioTestCase):
    def test_worker_registry_allows_only_safe_readonly_tools(self):
        reg = ToolRegistry()

        async def noop(_args):
            return {}

        for name, cls in (
            ("browser_snapshot", "readonly"),
            ("browser_tabs", "readonly"),
            ("web_fetch", "readonly"),
            ("browser_click", "side_effect"),
            ("browser_navigate", "navigation"),
            ("parallel_tasks", "readonly"),
            ("plan_submit", "control"),
            ("mcp_figma_read", "readonly"),
        ):
            reg.register({"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}}, noop, classification=cls)

        worker_reg = build_worker_registry(reg)
        self.assertEqual(set(worker_reg.entries.keys()), {"web_fetch", "mcp_figma_read"})

        # Custom profile can still opt into browser_snapshot when isolated tab support is added
        browser_worker_reg = build_worker_registry(reg, excluded_tools={"parallel_tasks"})
        self.assertIn("browser_snapshot", browser_worker_reg.entries)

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

    async def test_worker_consumption_does_not_spend_parent_allowance(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 10}}
        run = {"runId": "parent", "tabId": "tab"}
        ledger = ExecutionLedger(run, settings)
        run["metrics"]["modelRequests"] = 4
        rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger,
                             model=None, checkpoint=None)
        context = RunContext(run, {"id": "chat", "messages": []}, {}, "", ToolRegistry(), rt)
        include_descendants = False

        class EightRequests:
            async def execute(self, child):
                budget = child.runtime.execution
                for _ in range(8):
                    budget.check(model=True)
                    record = budget.model_record()
                    budget.begin(record, "model")
                    budget.record_usage(record, {"promptTokens": 10, "completionTokens": 3, "cachedTokens": 5})
                    await asyncio.sleep(0)
                    budget.finish(record, "succeeded")
                with self_test.assertRaises(BudgetExceeded):
                    budget.check(model=True)
                # An eventual grandchild is reported once, without inflating own metrics.
                child.run["descendantMetrics"] = {"modelRequests": 2} if include_descendants else {}
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "done"})

        self_test = self
        for batch in range(2):
            result = await run_parallel_tasks(
                context, {"tasks": [{"id": "a", "prompt": "a"}, {"id": "b", "prompt": "b"}]},
                executor_cls=EightRequests, registry_cls=ToolRegistry, context_cls=RunContext)
            self.assertTrue(all(item["ok"] for item in result["results"]))
            if batch == 0:
                self.assertEqual(run["descendantMetrics"]["modelRequests"], 16)
                self.assertEqual(run["metrics"]["modelRequests"] + run["descendantMetrics"]["modelRequests"], 20)
                include_descendants = True
        self.assertEqual(run["metrics"]["modelRequests"], 4)
        self.assertEqual(run["descendantMetrics"]["modelRequests"], 36)
        self.assertEqual(run["descendantMetrics"]["completionTokens"], 96)
        self.assertEqual(run["descendantMetrics"]["promptTokens"], 320)
        for _ in range(6):
            ledger.check(model=True)
            record = ledger.model_record()
            ledger.begin(record, "model")
            ledger.finish(record, "succeeded")
        with self.assertRaises(BudgetExceeded):
            ledger.check(model=True)

    async def test_failed_worker_is_accounted_without_changing_sibling_budget(self):
        run = {"runId": "parent", "tabId": "tab"}
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 8}}
        ledger = ExecutionLedger(run, settings)
        parent = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)

        class Worker:
            async def execute(self, child):
                budget = child.runtime.execution
                for _ in range(2 if child.user_text == "fail" else 8):
                    budget.check(model=True)
                    record = budget.model_record()
                    budget.begin(record, "model")
                    await asyncio.sleep(0)
                    budget.finish(record, "succeeded")
                if child.user_text == "fail":
                    raise AppError("worker failed")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "done"})

        result = await run_parallel_tasks(
            RunContext(run, {"messages": []}, {}, "", ToolRegistry(), parent),
            {"tasks": [{"id": "fail", "prompt": "fail"}, {"id": "ok", "prompt": "ok"}]},
            executor_cls=Worker, registry_cls=ToolRegistry, context_cls=RunContext)
        self.assertEqual([r["ok"] for r in result["results"]], [False, True])
        self.assertEqual(run["metrics"]["modelRequests"], 0)
        self.assertEqual(run["descendantMetrics"]["modelRequests"], 10)

    async def test_summary_is_metered_and_skipped_when_request_or_time_budget_is_exhausted(self):
        run = {"runId": "worker"}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxModelRequests": 2}})
        chat = {"messages": [{"role": "tool", "tool_call_id": "read", "content": "observed data"}]}

        async def complete(_config, _key, _messages, _tools, _delta, **kwargs):
            kwargs["on_usage"]({"promptTokens": 12, "completionTokens": 4})
            return {"content": "partial summary"}

        model = SimpleNamespace(complete=AsyncMock(side_effect=complete))
        self.assertEqual(await synthesize_worker_timeout(model, {}, "", chat, ledger=ledger), "partial summary")
        self.assertEqual(run["metrics"]["modelRequests"], 1)
        self.assertEqual(run["metrics"]["completionTokens"], 4)
        self.assertEqual(run["modelRequests"][0]["purpose"], "worker_summary")
        model.complete.side_effect = RuntimeError("provider failed")
        self.assertEqual(await synthesize_worker_timeout(model, {}, "", chat, ledger=ledger), "")
        self.assertEqual(run["metrics"]["modelRequests"], 2)
        self.assertEqual(run["modelRequests"][-1]["invocationStatus"], "failed")
        self.assertEqual(await synthesize_worker_timeout(model, {}, "", chat, ledger=ledger), "")
        self.assertEqual(model.complete.await_count, 2)
        ledger.limits["maxModelRequests"] = 10
        ledger.limits["maxActiveMs"] = 1
        ledger.active_ms = lambda: 2
        self.assertEqual(await synthesize_worker_timeout(model, {}, "", chat, ledger=ledger), "")
        self.assertEqual(model.complete.await_count, 2)

    async def test_summary_cancellation_records_attempt_and_does_not_retry(self):
        run = {"runId": "worker"}
        ledger = ExecutionLedger(run, {})
        model = SimpleNamespace(complete=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await synthesize_worker_timeout(model, {}, "", {"messages": [{"role": "tool", "content": "data"}]}, ledger=ledger)
        self.assertEqual(run["metrics"]["modelRequests"], 1)
        self.assertEqual(run["modelRequests"][0]["invocationStatus"], "cancelled")
        model.complete.assert_awaited_once()

    async def test_exhausted_worker_returns_collected_evidence_without_extra_summary_request(self):
        run = {"runId": "parent", "tabId": "tab"}
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 8}}
        ledger = ExecutionLedger(run, settings)
        model = SimpleNamespace(complete=AsyncMock())
        parent = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=model, checkpoint=None)

        class ExhaustedWorker:
            async def execute(self, child):
                budget = child.runtime.execution
                for _ in range(8):
                    record = budget.model_record()
                    budget.begin(record, "model")
                    budget.finish(record, "succeeded")
                child.chat["messages"].append({"role": "tool", "tool_call_id": "read", "content": "observed evidence"})
                budget.check(model=True)

        result = await run_parallel_tasks(
            RunContext(run, {"messages": []}, {}, "", ToolRegistry(), parent),
            {"tasks": [{"id": "exhausted", "prompt": "research"}]},
            executor_cls=ExhaustedWorker, registry_cls=ToolRegistry, context_cls=RunContext)
        self.assertTrue(result["results"][0]["partial"])
        self.assertEqual(result["results"][0]["partialOutput"], "observed evidence")
        self.assertEqual(run["descendantMetrics"]["modelRequests"], 8)
        model.complete.assert_not_awaited()

    async def test_runtime_stop_persists_terminal_workers_and_isolates_other_session(self):
        checkpoints, contexts, started = [], {}, {"r1": asyncio.Event(), "r2": asyncio.Event()}

        async def host(method, payload, **_kwargs):
            if method == "run.checkpoint":
                checkpoints.append(copy.deepcopy(payload))
                return {"sequence": payload["sequence"]}
            return {}

        class Worker:
            async def execute(self, child):
                budget = child.runtime.execution
                record = budget.model_record()
                budget.begin(record, "model")
                try:
                    if child.user_text != "done":
                        started[child.run["parentRunId"]].set()
                        await asyncio.Event().wait()
                    child.run["executionOutcome"] = "completed"
                    child.chat["messages"].append({"role": "assistant", "content": "done"})
                finally:
                    budget.finish(record, "succeeded" if child.user_text == "done" else "cancelled")

        class Parent:
            async def execute(self, context):
                contexts[context.run["runId"]] = context
                await run_parallel_tasks(context, {"maxConcurrency": 1, "tasks": [
                    {"id": "finished", "prompt": "done"}, {"id": "running", "prompt": "wait"},
                    {"id": "queued", "prompt": "wait"}]},
                    executor_cls=Worker, registry_cls=ToolRegistry, context_cls=RunContext)

        config = ExecutionConfig({"skills": [], "mcp": []}, "")
        config.secret = AsyncMock(return_value="key")
        rt = TaskRuntime(config, None, SimpleNamespace(tools=lambda: []), host, AsyncMock(), AsyncMock(), [])
        rt.executors["agent"] = Parent()
        for rid in ("r1", "r2"):
            await rt.start({"run": {"runId": rid, "kind": "agent", "chatId": rid, "tabId": rid},
                            "chat": {"id": rid, "messages": [{"role": "user", "content": "parallel"}], "traces": []},
                            "model": {"id": "model"}, "config": {"skills": [], "mcp": []}})
        sessions = dict(rt.runs)
        try:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started.values())), 3)
            await asyncio.wait_for(rt.stop(run_id="r1"), 3)
            first = contexts["r1"].run
            self.assertEqual([w["status"] for w in first["workers"]], ["succeeded", "cancelled", "cancelled"])
            self.assertTrue(all(w["finishedAt"] is not None for w in first["workers"]))
            self.assertIsNone(first["workers"][-1]["startedAt"])
            self.assertEqual(first["workers"][-1]["durationMs"], 0)
            self.assertEqual(first["metrics"]["modelRequests"], 0)
            self.assertEqual(first["descendantMetrics"]["modelRequests"], 2)
            self.assertFalse(sessions["r1"].parallel_tracker.active_tasks)
            self.assertEqual(contexts["r2"].run["workers"][1]["status"], "running")
            self.assertTrue(sessions["r2"].parallel_tracker.active_tasks)
            saved = [p for p in checkpoints if p["runId"] == "r1"][-1]
            self.assertEqual(saved["run"]["workers"], first["workers"])
            self.assertEqual(saved["run"]["descendantMetrics"], first["descendantMetrics"])
        finally:
            await rt.stop()


if __name__ == "__main__":
    unittest.main()
