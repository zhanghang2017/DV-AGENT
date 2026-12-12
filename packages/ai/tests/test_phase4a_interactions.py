import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.runtime import (
    AgentExecutor,
    RunContext,
    RunSession,
    TaskRuntime,
    ToolRegistry,
    _handle_ask_user,
    _handle_browser_handoff,
)
from dv_agent.tool_policy import builtin_classification


def _make_session():
    checkpoints = []

    async def host(method, args=None, timeout=None):
        if method == "run.checkpoint":
            checkpoints.append(args)
            return {"sequence": args["sequence"]}
        if method == "browser.activate":
            return {"tabId": "tab-1", "currentUrl": "https://example.com/login", "currentOrigin": "https://example.com", "title": "Login"}
        if method == "browser.handoff_state":
            return {"tabId": "tab-1", "currentUrl": "https://example.com/dashboard", "currentOrigin": "https://example.com", "title": "Dashboard"}
        return {}

    async def event(*_args, **_kwargs):
        pass

    async def changed():
        pass

    config = SimpleNamespace(settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}}, secret=lambda _k: "")
    runtime = TaskRuntime(config, SimpleNamespace(), SimpleNamespace(tools=lambda: []), host, event, changed, [])
    run = {"runId": "run-1", "chatId": "chat-1", "modelId": "m1", "tabId": "tab-1", "kind": "agent", "mode": "craft", "status": "running", "timing": {"elapsedMs": 0}, "todos": [], "artifacts": [], "metrics": {"modelRequests": 0, "toolCalls": 0, "toolErrors": 0, "systemPreloads": 0, "compactions": 0}, "taskState": {}}
    chat = {"id": "chat-1", "messages": [], "traces": []}
    session = RunSession(runtime, run)
    session.context = RunContext(run, chat, {"id": "m1"}, "", ToolRegistry(), session, None, "test", "")
    runtime.runs["run-1"] = session
    return runtime, session, run, chat


class Phase4AInteractionsTest(unittest.IsolatedAsyncioTestCase):
    def test_tool_policy_control_classification(self):
        self.assertEqual(builtin_classification("ask_user"), "control")
        self.assertEqual(builtin_classification("browser_handoff"), "control")

    async def test_ask_user_suspend_and_resume(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(_handle_ask_user(session, {
            "question": "请选择输出格式",
            "options": [
                {"id": "md", "label": "对话内 Markdown 总结"},
                {"id": "csv", "label": "导出 CSV 表格"},
            ],
            "multiSelect": False,
        }))
        await asyncio.sleep(0.02)
        self.assertEqual(run["status"], "waiting_user")
        self.assertEqual(run["pendingInteraction"]["kind"], "ask_user")
        interaction_id = run["pendingInteraction"]["id"]

        await runtime.respond_interaction(interaction_id, {"selectedIds": ["csv"], "customText": "保留两位小数"}, run_id="run-1")
        result = await task
        self.assertTrue(result["answered"])
        self.assertEqual(result["selectedIds"], ["csv"])
        self.assertEqual(result["selectedLabels"], ["导出 CSV 表格"])
        self.assertEqual(result["customText"], "保留两位小数")
        self.assertEqual(run["status"], "running")
        self.assertNotIn("pendingInteraction", run)

    async def test_ask_user_cancelled_and_skip(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(_handle_ask_user(session, {
            "question": "确认方式",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        }))
        await asyncio.sleep(0.02)
        await runtime.respond_interaction(run["pendingInteraction"]["id"], {"cancelled": True, "skipStep": True}, run_id="run-1")
        result = await task
        self.assertFalse(result["answered"])
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["skipped"])

        task2 = asyncio.create_task(_handle_ask_user(session, {
            "question": "确认方式",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        }))
        await asyncio.sleep(0.02)
        await runtime.respond_interaction(run["pendingInteraction"]["id"], {"cancelled": True}, run_id="run-1")
        with self.assertRaises(asyncio.CancelledError):
            await task2

    async def test_browser_handoff_isolates_credentials_and_reports_url_change(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(_handle_browser_handoff(runtime.host, session, run, {
            "reason": "请完成登录验证",
            "expectedState": "进入控制台首页",
        }))
        await asyncio.sleep(0.02)
        self.assertEqual(run["status"], "waiting_user")
        self.assertEqual(run["pendingInteraction"]["kind"], "handoff")
        await runtime.respond_interaction(run["pendingInteraction"]["id"], {"resumed": True}, run_id="run-1")
        result = await task
        self.assertTrue(result["resumed"])
        self.assertTrue(result["urlChanged"])
        self.assertEqual(result["currentUrl"], "https://example.com/dashboard")
        self.assertEqual(result["currentOrigin"], "https://example.com")

    async def test_todo_update_inherits_existing_title(self):
        runtime, session, run, _ = _make_session()
        registry = runtime.make_tools(run, session)
        update_todos = registry.entries["todo_update"][1]

        await update_todos({"todos": [{"id": "1", "title": "抓取页面数据", "status": "in_progress"}]})
        self.assertEqual(run["todos"][0]["title"], "抓取页面数据")

        # Updating status by id without repeating title should inherit existing title
        await update_todos({"todos": [{"id": "1", "status": "done", "result": "已获取 10 条数据"}]})
        self.assertEqual(run["todos"][0]["title"], "抓取页面数据")
        self.assertEqual(run["todos"][0]["status"], "done")

        # New unknown id without title must still fail
        with self.assertRaises(AppError):
            await update_todos({"todos": [{"id": "2", "status": "pending"}]})

    async def test_todo_update_partial_by_id_merges_existing_steps(self):
        runtime, session, run, _ = _make_session()
        registry = runtime.make_tools(run, session)
        update_todos = registry.entries["todo_update"][1]

        await update_todos({"todos": [
            {"id": "1", "title": "步骤一", "status": "done", "result": "完成1"},
            {"id": "2", "title": "步骤二", "status": "in_progress"},
        ]})
        await update_todos({"todos": [{"id": "2", "status": "done", "result": "完成2"}]})
        self.assertEqual(len(run["todos"]), 2)
        self.assertEqual(run["todos"][0]["id"], "1")
        self.assertEqual(run["todos"][0]["status"], "done")
        self.assertEqual(run["todos"][1]["title"], "步骤二")
        self.assertEqual(run["todos"][1]["status"], "done")

    async def test_uncertain_actions_block_mutating_tools_until_readonly_check(self):
        runtime, session, run, chat = _make_session()
        run["previousTaskState"] = {
            "runId": "old-run",
            "uncertainActions": [{"id": "call_1", "name": "browser_click", "detail": "提交订单", "status": "timeout"}],
        }
        mutating_calls = 0
        readonly_calls = 0

        async def do_click(_args):
            nonlocal mutating_calls
            mutating_calls += 1
            return {"done": True}

        async def do_read(_args):
            nonlocal readonly_calls
            readonly_calls += 1
            return {"url": "https://example.com", "text": "已支付"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {}}}},
            do_click,
            classification="side_effect",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_read", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )

        round_no = 0
        seen_contents = []

        async def complete(_config, _key, messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            seen_contents.extend(str(m.get("content") or "") for m in messages)
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "browser_read", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}], "reasoning": ""}
            return {"content": "已核查并完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)
        self.assertEqual(readonly_calls, 1)
        self.assertEqual(mutating_calls, 1)
        tool_msgs = [m["content"] for m in chat["messages"] if m.get("role") == "tool"]
        self.assertIn("上轮中断存在结果未知的写操作", "\n".join(tool_msgs))
        self.assertIn("防重复提交保护", "\n".join(seen_contents))

    async def test_user_handoff_truncates_remaining_batch_calls(self):
        runtime, session, run, chat = _make_session()
        executed = []

        async def step_one(_args):
            executed.append("step_one")
            session.user_handoff_requested = True
            return {"ok": True}

        async def step_two(_args):
            executed.append("step_two")
            return {"ok": True}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_read", "parameters": {"type": "object", "properties": {}}}},
            step_one,
            classification="readonly",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {}}}},
            step_two,
            classification="side_effect",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "browser_read", "arguments": "{}"}},
                        {"id": "c2", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}},
                    ],
                    "reasoning": "",
                }
            return {"content": "接管后已完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        exec_task = asyncio.create_task(AgentExecutor().execute(session.context))
        for _ in range(30):
            await asyncio.sleep(0.02)
            if run.get("status") == "waiting_user":
                await runtime.respond_interaction(run["pendingInteraction"]["id"], {"resumed": True}, run_id="run-1")
                break
        await exec_task
        self.assertEqual(executed, ["step_one"])
        self.assertTrue(any("用户已主动接管网页" in str(m.get("content")) for m in chat["messages"] if m.get("role") == "tool"))
