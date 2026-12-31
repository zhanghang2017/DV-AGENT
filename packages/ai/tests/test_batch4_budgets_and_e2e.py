"""Batch 4 E2E tests: unified budgets, step continuation, waiting timeout, and 30-page continuous read."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.browser_state import RunBrowserState
from dv_agent.execution import ExecutionLedger
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.state_machine import PlanExecuteStateMachine
from dv_agent.tool_registry import ToolRegistry


def _make_runner_env(reg: ToolRegistry, model_cls, *, settings: dict | None = None, run_extra: dict | None = None):
    run = {"runId": "r_b4", "tabId": "t1", "status": "running", "metrics": {}, **(run_extra or {})}
    chat = {"messages": [{"role": "user", "content": "run task"}], "traces": []}
    cfg_settings = settings or {}
    ledger = ExecutionLedger(run, cfg_settings)
    rt = SimpleNamespace(
        model=model_cls(),
        config=SimpleNamespace(settings=cfg_settings),
        checkpoint=AsyncMock(),
        emit=AsyncMock(),
        delta=AsyncMock(),
        active_tool_call_id="",
        browser_state=RunBrowserState(),
    )
    ctx = SimpleNamespace(
        runtime=rt,
        run=run,
        chat=chat,
        tools=reg,
        model={"id": "m1", "model": "m1", "contextWindow": 128000},
        key="k",
        tab_url="",
        deferred_tool_names=(),
    )
    runner = ReactLoopRunner(ctx, ledger, system={"role": "system", "content": "sys"})
    return run, chat, ledger, rt, ctx, runner


class Batch4BudgetsAndE2ETests(unittest.TestCase):
    def test_continuous_read_30_pages_completes_with_full_coverage_and_no_write_nudge(self):
        reg = ToolRegistry()
        pages_read = []

        async def read_page(args):
            p = int(args["page"])
            pages_read.append(p)
            return {"executionProgress": {"scope": "read_page", "processed": p}, "page": p, "rows": [f"item_{p}"], "hasMore": p < 30}

        reg.register(
            {"type": "function", "function": {"name": "read_page", "parameters": {"type": "object", "properties": {"page": {"type": "integer"}}}}},
            read_page,
            capabilities={"supportsExecutionProgress": True}, classification="readonly",
        )

        step = 0

        class Model30:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step <= 30:
                    return {
                        "content": "",
                        "tool_calls": [{"id": f"p_{step}", "type": "function", "function": {"name": "read_page", "arguments": json.dumps({"page": step})}}],
                    }
                return {"content": f"Summarized all {len(pages_read)} pages.", "tool_calls": []}

        run, chat, ledger, _rt, _ctx, runner = _make_runner_env(reg, Model30)
        self.assertIsNone(ledger.budget_snapshot()["remainingRounds"])

        outcome = asyncio.run(runner.run())
        self.assertFalse(outcome.get("failed"))
        self.assertEqual(pages_read, list(range(1, 31)))
        self.assertEqual(run.get("finalStopReason"), "completed")
        self.assertNotIn("streakWarning", run)

    def test_default_config_runs_81_batches_and_separate_100_request_safety_cap(self):
        # 1. Default config (maxToolRounds=0) runs 81 tool batches without stopping at 80!
        reg = ToolRegistry()
        calls = 0

        async def next_item(args):
            nonlocal calls
            calls += 1
            return {"executionProgress": {"scope": "next_item", "processed": calls}, "idx": args["i"], "v": f"data_{args['i']}"}

        reg.register(
            {"type": "function", "function": {"name": "next_item", "parameters": {"type": "object", "properties": {"i": {"type": "integer"}}}}},
            next_item,
            capabilities={"supportsExecutionProgress": True}, classification="readonly",
        )

        step = 0

        class Model81:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step <= 81:
                    return {
                        "content": "",
                        "tool_calls": [{"id": f"c_{step}", "type": "function", "function": {"name": "next_item", "arguments": json.dumps({"i": step})}}],
                    }
                return {"content": "Finished 81 batches!", "tool_calls": []}

        run, _chat, ledger, _rt, _ctx, runner = _make_runner_env(reg, Model81, settings={"toolLimits": {"next_item": 200}})
        outcome = asyncio.run(runner.run())
        self.assertFalse(outcome.get("failed"))
        self.assertEqual(calls, 81)
        self.assertEqual(run.get("finalStopReason"), "completed")
        self.assertIsNone(ledger.budget_snapshot(total_tool_rounds=81)["remainingRounds"])

        # 2. Separate default 100-model-request safety cap stops with budget_requests.
        run_cap = {"runId": "r_cap", "metrics": {"modelRequests": 99}}
        ledger_cap = ExecutionLedger(run_cap, {})
        ledger_cap.run["metrics"]["modelRequests"] = 99
        reason, code = ledger_cap.soft_land_info(total_tool_rounds=99)
        self.assertEqual(code, "budget_requests")
        self.assertIsNotNone(reason)

    def test_explicit_max_tool_rounds_1_and_5(self):
        for cap in (1, 5):
            with self.subTest(cap=cap):
                reg = ToolRegistry()
                calls = 0

                async def tick(args):
                    nonlocal calls
                    calls += 1
                    return {"executionProgress": {"scope": "tick", "processed": calls}, "n": args["n"]}

                reg.register(
                    {"type": "function", "function": {"name": "tick", "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}}}},
                    tick,
                    capabilities={"supportsExecutionProgress": True}, classification="readonly",
                )

                step = 0

                class ModelCap:
                    async def complete(self, config, key, messages, tools, delta, **kwargs):
                        nonlocal step
                        step += 1
                        if tools:
                            return {
                                "content": "",
                                "tool_calls": [{"id": f"t_{step}", "type": "function", "function": {"name": "tick", "arguments": json.dumps({"n": step})}}],
                            }
                        return {"content": f"Stopped at {calls}", "tool_calls": []}

                run, _chat, ledger, _rt, _ctx, runner = _make_runner_env(
                    reg, ModelCap, settings={"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0, "maxToolRounds": cap}}
                )
                asyncio.run(runner.run())
                self.assertEqual(run.get("finalStopReason"), "budget_rounds")
                snap = ledger.budget_snapshot(total_tool_rounds=runner.total_tool_rounds)
                self.assertEqual(snap["maxRounds"], cap)
                self.assertIsNotNone(snap["remainingRounds"])
                self.assertLessEqual(calls, cap)

    def test_user_auth_over_5min_never_triggers_waiting_timeout_while_bg_waiting_does(self):
        run = {"runId": "r_wait_budget", "metrics": {}}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxWaitingMs": 1000}})
        # Simulate user authorization lasting 6 minutes (360,000 ms) — must NOT trigger waiting_timeout!
        ledger.authorization_ms = 360_000
        self.assertFalse(ledger.is_waiting_timeout())
        self.assertEqual(ledger.soft_land_info(), (None, None))

        # Trusted background waiting exceeding maxWaitingMs (1000 ms) triggers waiting_timeout!
        ledger.waiting_elapsed_ms = 1200
        self.assertTrue(ledger.is_waiting_timeout())
        reason, code = ledger.soft_land_info()
        self.assertEqual(code, "waiting_timeout")
        self.assertIsNotNone(reason)

        # Resume inherits elapsed waiting time.
        ckpt = ledger.export_loop_checkpoint()
        resumed = ExecutionLedger({"runId": "r_wait_resumed", "loopCheckpoint": ckpt}, {"executionLimits": {"maxWaitingMs": 1000}})
        self.assertEqual(resumed.waiting_elapsed_ms, 1200)
        self.assertTrue(resumed.is_waiting_timeout())

    def test_workflow_step_15_write_yields_and_step_16_continues_without_replaying_write_or_burning_retry(self):
        reg = ToolRegistry()
        write_calls = []
        read_calls = []

        async def do_read(args):
            read_calls.append(args["n"])
            return {"executionProgress": {"scope": "do_read", "processed": len(read_calls)}, "read": args["n"]}

        async def do_write(args):
            write_calls.append(args["payload"])
            return {"written": True, "payload": args["payload"]}

        async def do_todo(args):
            for t in run["todos"]:
                if t["id"] == args["id"]:
                    t["status"] = args["status"]
                    t["result"] = args.get("result", "")
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "do_read", "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}}}}, do_read, capabilities={"supportsExecutionProgress": True}, classification="readonly")
        reg.register({"type": "function", "function": {"name": "do_write", "parameters": {"type": "object", "properties": {"payload": {"type": "string"}}}}}, do_write, classification="side_effect")
        reg.register({"type": "function", "function": {"name": "todo_update", "parameters": {"type": "object", "properties": {"id": {"type": "string"}, "status": {"type": "string"}, "result": {"type": "string"}}}}}, do_todo, classification="control")

        step = 0

        class ModelYield:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step <= 14:
                    return {"content": "", "tool_calls": [{"id": f"r_{step}", "type": "function", "function": {"name": "do_read", "arguments": json.dumps({"n": step})}}]}
                if step == 15:
                    return {"content": "", "tool_calls": [{"id": "w_15", "type": "function", "function": {"name": "do_write", "arguments": '{"payload":"once_only"}'}}]}
                if step == 16:
                    return {"content": "", "tool_calls": [{"id": "r_16", "type": "function", "function": {"name": "do_read", "arguments": json.dumps({"n": 16})}}]}
                if step == 17:
                    return {"content": "", "tool_calls": [{"id": "td_1", "type": "function", "function": {"name": "todo_update", "arguments": '{"id":"s1","status":"done","result":"finished"}'}}]}
                return {"content": "Step done!", "tool_calls": []}

        run, chat, ledger, rt, ctx, runner = _make_runner_env(
            reg,
            ModelYield,
            run_extra={
                "mode": "plan",
                "todos": [{"id": "s1", "title": "Long step", "status": "pending"}],
            },
        )
        sm = PlanExecuteStateMachine(ctx, runner.run)
        result = asyncio.run(sm._executor_node())
        self.assertTrue(result["completed"])
        self.assertEqual(write_calls, ["once_only"])  # Write executed strictly ONCE!
        self.assertIn(16, read_calls)  # Round 16 continued seamlessly!
        self.assertEqual(run["todos"][0]["status"], "done")


if __name__ == "__main__":
    unittest.main()
