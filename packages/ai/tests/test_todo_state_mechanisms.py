import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.react_context import ContextService
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.runtime import RunContext, RunSession, TaskRuntime, ToolRegistry
from dv_agent.state_machine import PlanExecuteStateMachine


def _make_runtime_env(model_complete, *, host_override=None, mode="craft", task_state=None):
    events = []

    async def host(method, args=None, timeout=None):
        if host_override:
            res = await host_override(method, args)
            if res is not None:
                return res
        if method == "run.checkpoint":
            return {"sequence": args["sequence"]}
        if method == "toolResult.save":
            return {"ref": "ref_1", "totalChars": len(args["content"])}
        if method == "browser.run":
            return {"tabId": "tab-1", "result": {"ok": True}}
        return {}

    async def event(name, **payload):
        events.append((name, payload))

    async def changed():
        pass

    config = SimpleNamespace(
        settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
        secret=lambda _k: "",
    )
    browser_tools = [
        {
            "type": "function",
            "function": {
                "name": "browser_snapshot",
                "description": "Read page",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "browser_click",
                "description": "Click element",
                "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}},
            },
        },
    ]
    runtime = TaskRuntime(
        config,
        SimpleNamespace(complete=model_complete),
        SimpleNamespace(tools=lambda: []),
        host,
        event,
        changed,
        browser_tools,
    )
    run = {
        "runId": "run-todo-test",
        "chatId": "chat-todo-test",
        "modelId": "m1",
        "tabId": "tab-1",
        "kind": "agent",
        "mode": mode,
        "status": "running",
        "timing": {"elapsedMs": 0},
        "todos": [],
        "artifacts": [],
        "metrics": {"modelRequests": 0, "toolCalls": 0, "toolErrors": 0, "systemPreloads": 0, "compactions": 0},
        "taskState": task_state if task_state is not None else {
            "goal": "测试任务",
            "currentStep": "",
            "completed": [],
            "pending": [],
            "blockers": [],
            "references": [],
        },
    }
    chat = {
        "id": "chat-todo-test",
        "messages": [{"role": "user", "content": "执行多步测试任务"}],
        "traces": [],
        "context": {"tokens": 0, "limit": 128000},
    }
    session = RunSession(runtime, run)
    registry = runtime.make_tools(run, session)
    context = RunContext(run, chat, {"id": "m1", "model": "gpt-4o"}, "", registry, session, None, "执行多步测试任务", "")
    session.context = context
    runtime.runs[run["runId"]] = session
    ledger = ExecutionLedger(run, config.settings, session.response_clock)
    session.execution = ledger
    return runtime, session, context, run, chat, ledger


def _tc(call_id: str, name: str, args: dict) -> dict:
    return {
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
        "reasoning": "",
    }


class TestTodoStateMechanisms(unittest.IsolatedAsyncioTestCase):
    async def test_todo_update_preserves_result_and_references_and_blocks_missing_id_overwrite(self):
        async def noop(*_a, **_kw):
            return {"content": "ok", "tool_calls": [], "reasoning": ""}

        _rt, _session, context, run, chat, _ledger = _make_runtime_env(noop)
        chat["traces"].append({"id": "call_read_1", "invocationStatus": "succeeded"})
        update_todos = context.tools.entries["todo_update"][1]

        # Initial creation without id is allowed
        await update_todos({"todos": [
            {"title": "第一步", "status": "done", "result": "第一步结果", "references": ["call_read_1"]},
            {"title": "第二步", "status": "in_progress"},
        ]})
        self.assertEqual(run["todos"][0]["id"], "1")
        self.assertEqual(run["todos"][1]["id"], "2")

        # Full-list update omitting result/references on already-done step 1 inherits them without error
        await update_todos({"todos": [
            {"id": "1", "status": "done"},
            {"id": "2", "status": "done", "result": "第二步结果"},
        ]})
        self.assertEqual(run["todos"][0]["result"], "第一步结果")
        self.assertEqual(run["todos"][0]["references"], ["call_read_1"])
        self.assertEqual(run["todos"][1]["status"], "done")
        self.assertEqual(run["taskState"]["completed"], ["第一步", "第二步"])
        self.assertEqual(run["taskState"]["currentStep"], "")

        # Omitting id with unmatched title on existing list must reject instead of overwriting step 1
        with self.assertRaises(AppError) as ctx:
            await update_todos({"todos": [{"title": "新标题未匹配", "status": "in_progress"}]})
        self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(run["todos"][0]["title"], "第一步")

        # Omitting id with unique matching title safely targets that existing step
        await update_todos({"todos": [{"title": "第二步", "status": "in_progress"}]})
        self.assertEqual(run["todos"][1]["status"], "in_progress")
        self.assertEqual(run["todos"][0]["status"], "done")

    async def test_circuit_broken_clears_when_fallback_tool_succeeds(self):
        turn = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal turn
            turn += 1
            if turn <= 5:
                return _tc(f"fail_{turn}", "flaky_tool", {})
            if turn == 6:
                return _tc("fallback_1", "fallback_tool", {})
            return {"content": "已通过兜底工具成功完成。", "tool_calls": [], "reasoning": ""}

        _rt, _session, context, run, chat, ledger = _make_runtime_env(complete)

        # Test the circuit breaker independently of the earlier stall guard.
        _session.config.settings["v3Flags"] = {"taskConvergence": False}

        async def flaky(_args):
            raise AppError("工具暂时不可用", "TEMP_ERR")

        async def fallback(_args):
            return {"ok": True, "source": "fallback"}

        context.tools.register(
            {"type": "function", "function": {"name": "flaky_tool", "description": "Flaky", "parameters": {"type": "object", "properties": {}}}},
            flaky,
            classification="readonly",
        )
        context.tools.register(
            {"type": "function", "function": {"name": "fallback_tool", "description": "Fallback", "parameters": {"type": "object", "properties": {}}}},
            fallback,
            classification="readonly",
        )

        runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=10)
        res = await runner.run(context)
        self.assertTrue(any(t.get("invocationStatus") == "circuit_broken" for t in chat["traces"]))
        self.assertFalse(res["failed"])
        self.assertFalse(res["circuit_broken"])

    async def test_executor_three_layer_funnel_auto_settles_clean_step_and_blocks_visual(self):
        turn = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal turn
            turn += 1
            if turn == 1:
                return _tc("snap1", "browser_snapshot", {})
            # Model forgets todo_update on step 1 even after 1 stop_gate nudge, returning substantive conclusion
            if turn in (2, 3):
                return {"content": "已完成第一步的数据采集并确认所有目标字段齐全，可以继续下一步处理。", "tool_calls": [], "reasoning": ""}
            # Step 2 explicitly calls todo_update(done)
            if turn == 4:
                return _tc("done2", "todo_update", {"todos": [{"id": "2", "status": "done", "result": "第二步已完成"}]})
            return {"content": "全部完成", "tool_calls": [], "reasoning": ""}

        _rt, _session, context, run, _chat, ledger = _make_runtime_env(complete)
        run["plan"] = {"status": "approved", "summary": "两步计划", "steps": [{"id": "1", "title": "采集数据"}, {"id": "2", "title": "整理结果"}]}
        run["todos"] = [
            {"id": "1", "title": "采集数据", "status": "pending"},
            {"id": "2", "title": "整理结果", "status": "pending"},
        ]

        runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=20)
        sm = PlanExecuteStateMachine(context, runner.run)
        outcome = await sm._executor_node()

        self.assertTrue(outcome["completed"])
        self.assertEqual(run["todos"][0]["status"], "done")
        self.assertIn("已完成第一步", run["todos"][0]["result"])
        self.assertEqual(run["todos"][1]["status"], "done")
        self.assertEqual(run["taskState"]["completed"], ["采集数据", "整理结果"])

    async def test_executor_does_not_auto_settle_visual_step_without_evidence(self):
        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            return {"content": "页面看起来已经很整齐美观了，视觉效果完全符合设计要求。", "tool_calls": [], "reasoning": ""}

        _rt, _session, context, run, _chat, ledger = _make_runtime_env(complete, mode="plan")
        run["plan"] = {"status": "approved", "summary": "视觉核验计划", "steps": [{"id": "1", "title": "调整样式"}]}
        run["todos"] = [
            {"id": "1", "title": "调整样式", "status": "pending", "verification": "visual"},
        ]

        runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=10)
        sm = PlanExecuteStateMachine(context, runner.run)
        outcome = await sm._executor_node()

        self.assertFalse(outcome.get("completed"))
        self.assertEqual(run["todos"][0]["status"], "failed")

    async def test_executor_exits_retries_immediately_when_step_marked_failed(self):
        model_calls = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal model_calls
            model_calls += 1
            return _tc(f"mark_fail_{model_calls}", "todo_update", {
                "todos": [{"id": "1", "status": "failed", "result": "目标页面缺少导出入口"}],
            })

        _rt, _session, context, run, _chat, ledger = _make_runtime_env(complete, mode="craft")
        run["plan"] = {"status": "approved", "summary": "导出", "steps": [{"id": "1", "title": "点击导出"}]}
        run["todos"] = [{"id": "1", "title": "点击导出", "status": "pending"}]

        runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=10)
        sm = PlanExecuteStateMachine(context, runner.run)
        outcome = await sm._executor_node()

        # In craft mode max_step_retries=3, but explicit failed must exit after 1 call and request replan
        self.assertEqual(model_calls, 1)
        self.assertTrue(outcome["needs_replan"])
        self.assertEqual(run["todos"][0]["status"], "failed")
        self.assertIn("目标页面缺少导出入口", outcome["error"])

    async def test_step_budget_rounds_stops_step_without_settling_run(self):
        turn = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal turn
            turn += 1
            return _tc(f"snap_{turn}", "browser_snapshot", {})

        _rt, _session, context, run, _chat, ledger = _make_runtime_env(complete)
        run["todos"] = [{"id": "1", "title": "死循环探测", "status": "in_progress"}]

        runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=20)
        res = await runner.run(context, stop_when_step_done="1", step_budget_rounds=3)

        self.assertFalse(res["failed"])
        self.assertTrue(res.get("step_yield"))
        self.assertFalse(run.get("settled", False))
        self.assertEqual(turn, 3)

    async def test_ambient_context_injects_gentle_reminder_after_ten_tool_calls(self):
        async def noop(*_a, **_kw):
            return {"content": "ok", "tool_calls": [], "reasoning": ""}

        _rt, session, context, run, chat, ledger = _make_runtime_env(noop)
        run["todos"] = [{"id": "1", "title": "抓取页面", "status": "in_progress"}]
        run["_lastTodoUpdateToolCalls"] = 1
        ctx_svc = ContextService(max_tool_rounds=20)

        # Below threshold (9 calls since last update): no reminder and never syncRequired
        run["metrics"]["toolCalls"] = 10
        step_low = await ctx_svc.prepare_step(
            context=context, rt=session, run=run, chat=chat, ledger=ledger,
            summary_model=None, media=session.media, system={"role": "system", "content": "sys"},
            workflow=None, final_reply=False, soft_land_reason=None, total_tool_rounds=5,
            tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        todo_msg_low = next(m["content"] for m in step_low.model_messages if "[当前任务清单状态" in str(m.get("content", "")))
        self.assertNotIn("syncRequired", todo_msg_low)
        self.assertNotIn("reminder", todo_msg_low)

        # At threshold (10 calls since last update): gentle reminder injected without syncRequired
        run["metrics"]["toolCalls"] = 11
        step_high = await ctx_svc.prepare_step(
            context=context, rt=session, run=run, chat=chat, ledger=ledger,
            summary_model=None, media=session.media, system={"role": "system", "content": "sys"},
            workflow=None, final_reply=False, soft_land_reason=None, total_tool_rounds=6,
            tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        todo_msg_high = next(m["content"] for m in step_high.model_messages if "[当前任务清单状态" in str(m.get("content", "")))
        self.assertNotIn("syncRequired", todo_msg_high)
        self.assertIn('"reminder":', todo_msg_high)
        self.assertIn("todo_update", todo_msg_high)


if __name__ == "__main__":
    unittest.main()
