import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.browser_tools import handle_browser_handoff
from dv_agent.control_tools import handle_ask_user
from dv_agent.errors import AppError
from dv_agent.runtime import (
    AgentExecutor,
    RunContext,
    RunSession,
    TaskRuntime,
    ToolRegistry,
)
from dv_agent.tool_policy import builtin_classification


def _make_session(handoff_site="https://example.com", handoff_states=None):
    checkpoints = []

    async def host(method, args=None, timeout=None):
        if method == "run.checkpoint":
            checkpoints.append(args)
            return {"sequence": args["sequence"]}
        if method == "run.handoff.pending":
            return {"tabId": "tab-1", "currentUrl": f"{handoff_site}/login", "currentOrigin": handoff_site, "title": "Login"}
        if method == "browser.handoff_state":
            path, login_required = next(handoff_states) if handoff_states is not None else ("/dashboard", False)
            return {"tabId": "tab-1", "currentUrl": handoff_site + path, "currentOrigin": handoff_site, "loginRequired": login_required}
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
    async def _interaction(self, run, previous_id=None):
        async with asyncio.timeout(2):
            while run.get("status") != "waiting_user" or run["pendingInteraction"]["id"] == previous_id:
                await asyncio.sleep(0.005)
        return run["pendingInteraction"]["id"]

    def test_tool_policy_control_classification(self):
        self.assertEqual(builtin_classification("ask_user"), "control")
        self.assertEqual(builtin_classification("browser_handoff"), "control")

    async def test_ask_user_suspend_and_resume(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(handle_ask_user(session, {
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

        with self.assertRaises(AppError):
            await runtime.respond_interaction("stale", {"selectedIds": ["csv"]}, run_id="run-1")
        await runtime.respond_interaction(interaction_id, {"selectedIds": ["md"], "customText": "md格式"}, run_id="run-1")
        result = await task
        self.assertTrue(result["answered"])
        self.assertEqual(result["selectedIds"], ["md"])
        self.assertEqual(result["selectedLabels"], ["对话内 Markdown 总结"])
        self.assertEqual(result["customText"], "md格式")
        self.assertEqual(run["status"], "running")
        self.assertNotIn("pendingInteraction", run)

    async def test_ask_user_cancelled_and_skip(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(handle_ask_user(session, {
            "question": "确认方式",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        }))
        await asyncio.sleep(0.02)
        await runtime.respond_interaction(run["pendingInteraction"]["id"], {"cancelled": True, "skipStep": True}, run_id="run-1")
        result = await task
        self.assertFalse(result["answered"])
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["skipped"])

        task2 = asyncio.create_task(handle_ask_user(session, {
            "question": "确认方式",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        }))
        await asyncio.sleep(0.02)
        await runtime.respond_interaction(run["pendingInteraction"]["id"], {"cancelled": True}, run_id="run-1")
        with self.assertRaises(asyncio.CancelledError):
            await task2

    async def test_ask_user_multi_questions_suspend_and_resume(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(handle_ask_user(session, {
            "questions": [
                {
                    "id": "topic",
                    "header": "指标范围",
                    "question": "请选择要抓取的指标？",
                    "options": [{"id": "macro", "label": "宏观经济"}, {"id": "pop", "label": "人口民生"}],
                    "multiSelect": True,
                },
                {
                    "id": "granularity",
                    "header": "时间粒度",
                    "question": "请选择时间粒度？",
                    "options": [{"id": "annual", "label": "年度"}, {"id": "monthly", "label": "月度"}],
                    "multiSelect": False,
                    "allowCustom": False,
                },
            ]
        }))
        await asyncio.sleep(0.02)
        pending = run["pendingInteraction"]
        self.assertEqual(len(pending["questions"]), 2)
        await runtime.respond_interaction(pending["id"], {
            "answers": [
                {"questionId": "topic", "selectedIds": ["macro", "pop"], "customText": "含PMI"},
                {"questionId": "granularity", "selectedIds": ["annual", "monthly"], "customText": "ignored"},
            ]
        }, run_id="run-1")
        result = await task
        self.assertTrue(result["answered"])
        self.assertEqual(len(result["answers"]), 2)
        self.assertEqual(result["answers"][0]["selectedIds"], ["macro", "pop"])
        self.assertEqual(result["answers"][0]["customText"], "含PMI")
        self.assertEqual(result["answers"][1]["selectedIds"], ["annual"])
        self.assertEqual(result["answers"][1]["customText"], "")

    async def test_ask_user_applies_only_selected_web_source_preference(self):
        runtime, session, run, _ = _make_session()
        requests = []

        original_host = runtime.host

        async def host(method, payload, **kwargs):
            if method == "research.preference":
                requests.append((method, payload))
            return await original_host(method, payload, **kwargs)

        runtime.host = host
        sources = {"mode": "only", "urls": ["https://docs.example.com/guide"]}
        task = asyncio.create_task(handle_ask_user(session, {
            "question": "Which source may be used?",
            "options": [
                {"id": "preferred", "label": "Prefer vendor docs", "webSources": {
                    "mode": "prefer", "urls": ["https://docs.example.com"],
                }},
                {"id": "only", "label": "Use only the guide", "webSources": sources},
            ],
        }))
        await asyncio.sleep(0.02)
        pending = run["pendingInteraction"]
        self.assertIn("https://docs.example.com/guide", pending["questions"][0]["options"][1]["description"])
        self.assertEqual(requests, [])
        await runtime.respond_interaction(pending["id"], {"selectedIds": ["only"]}, run_id="run-1")
        result = await task
        self.assertEqual(result["webSources"], sources)
        self.assertIn(("research.preference", {"runId": "run-1", "mode": "only", "sources": sources["urls"]}), requests)

    async def test_ask_user_validation_errors(self):
        _, session, _, _ = _make_session()
        with self.assertRaises(AppError):
            await handle_ask_user(session, {"questions": []})
        with self.assertRaises(AppError):
            await handle_ask_user(session, {
                "questions": [
                    {"id": "dup", "question": "Q1", "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]},
                    {"id": "dup", "question": "Q2", "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]},
                ]
            })

    def test_tool_streak_keeps_eval_count_across_passive_reads(self):
        from dv_agent.execution import ExecutionLedger
        _, _, run, _ = _make_session()
        ledger = ExecutionLedger(run, {"maxModelRequests": 30, "maxActiveMs": 0})
        for _ in range(5):
            self.assertFalse(ledger.record_tool_streak("browser_eval"))
        self.assertFalse(ledger.record_tool_streak("browser_screenshot"))
        self.assertFalse(ledger.record_tool_streak("browser_snapshot"))
        self.assertTrue(ledger.record_tool_streak("browser_eval"))
        self.assertEqual(ledger.tool_streak, 6)

    async def test_browser_handoff_isolates_credentials_and_reports_url_change(self):
        runtime, session, run, _ = _make_session()
        task = asyncio.create_task(handle_browser_handoff(runtime.host, session, run, {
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

    async def test_uncertain_actions_block_mutating_tools_until_resolved_with_evidence(self):
        from dv_agent.browser_state import browser_url_key
        from dv_agent.control_tools import register_control_tools
        from dv_agent.uncertain_actions import action_fingerprint

        runtime, session, run, chat = _make_session()
        run["profileId"] = "prof-1"
        run["previousTaskState"] = {
            "runId": "old-run",
            "uncertainActions": [
                {
                    "id": "call_1",
                    "runId": "old-run",
                    "profileId": "prof-1",
                    "name": "browser_click",
                    "source": "builtin",
                    "target": {"kind": "browser", "pageKey": browser_url_key("https://example.com/order"), "tabId": "tab-1", "url": "https://example.com/order"},
                    "fingerprint": action_fingerprint("prof-1", "browser_click", {"selector": "#submit"}),
                    "detail": "提交订单",
                    "status": "timeout",
                }
            ],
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
            return {"url": "https://example.com/order", "text": "未支付"}

        register_control_tools(session.context.tools, session, run)
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            do_click,
            classification="side_effect",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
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
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_click", "arguments": "{\"selector\":\"#other\"}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "call_1", "conclusion": "not_applied", "evidenceCallId": "c2"})}}], "reasoning": ""}
            if round_no == 4:
                return {"content": "", "tool_calls": [{"id": "c4", "type": "function", "function": {"name": "browser_click", "arguments": "{\"selector\":\"#other\"}"}}], "reasoning": ""}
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
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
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
                        {"id": "c1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}},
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

    async def test_login_wall_requires_fresh_evidence_after_user_returns_control(self):
        handoffs = iter([("/sessions/two-factor", False), ("/settings/profile", False)])
        runtime, session, run, chat = _make_session("https://github.com", handoffs)
        session.context.tools = runtime.make_tools(run, session)
        run["todos"] = [{"id": "profile", "title": "Read the profile", "status": "in_progress"}]
        destination = "https://github.com/settings/profile"

        async def nav(args):
            if args["url"] != destination:
                return {"tabId": "tab-1", "requestedUrl": args["url"], "url": args["url"], "redirected": False}
            return {
                "tabId": "tab-1", "requestedUrl": args["url"], "url": "https://github.com/login",
                "redirected": True,
            }

        async def read(args):
            if args.get("old"):
                return {"url": destination, "text": "Old profile"}
            return {"url": destination, "text": "Current account bio"}

        for name, handler, classification in (
            ("browser_navigate", nav, "navigation"), ("browser_snapshot", read, "readonly"),
        ):
            session.context.tools.register(
                {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}},
                handler, classification=classification,
            )

        calls = iter([
            ("old", "browser_snapshot", {"old": True}),
            ("navigate", "browser_navigate", {"url": destination}),
            ("first_handoff", "browser_handoff", {"reason": "Please sign in"}),
            ("format", "ask_user", {"question": "Output format?", "options": [{"id": "md", "label": "Markdown"}, {"id": "txt", "label": "Text"}]}),
            ("unrelated", "browser_navigate", {"url": "https://example.org/"}),
            ("early", "todo_update", {"todos": [{"id": "profile", "status": "done", "result": "Old profile", "references": ["old"]}]}),
            ("stale", "browser_task_resolve", {"summary": "Old profile", "references": ["old"]}),
            ("retry", "browser_handoff", {"reason": "Please finish 2FA"}),
            ("read", "browser_snapshot", {}),
            ("resolve", "browser_task_resolve", {"summary": "Current account bio", "references": ["read"]}),
            ("done", "todo_update", {"todos": [{"id": "profile", "status": "done", "result": "Current account bio", "references": ["read"]}]}),
            ("comp", "completion_submit", {"status": "completed", "summary": "Current account bio", "references": ["read"]}),
        ])

        async def complete(_config, _key, _messages, tools, _delta):
            item = next(calls, None)
            if item is None:
                return {"content": "Current account bio", "tool_calls": [], "reasoning": ""}
            call_id, name, args = item
            self.assertIn(name, {tool["function"]["name"] for tool in tools})
            return _tool_response(call_id, name, args)

        runtime.model = SimpleNamespace(complete=complete)
        task = asyncio.create_task(AgentExecutor().execute(session.context))
        first = await self._interaction(run)
        self.assertEqual(run["pendingInteraction"]["tabId"], "tab-1")
        await runtime.respond_interaction(first, {"resumed": True}, run_id="run-1")
        question = await self._interaction(run, first)
        self.assertEqual(run["pendingInteraction"]["kind"], "ask_user")
        self.assertEqual(run["browserBlock"]["state"], "rechecking")
        await runtime.respond_interaction(question, {"selectedIds": ["md"]}, run_id="run-1")
        second = await self._interaction(run, question)
        self.assertNotEqual(first, second)
        self.assertEqual(run["browserBlock"]["state"], "blocked")
        # Multi-hop same-site auth still retains the original requested destination URL
        self.assertEqual(run["browserBlock"]["targetUrl"], destination)
        self.assertEqual(run["browserBlock"]["stepId"], "profile")
        self.assertEqual(run["todos"][0]["status"], "in_progress")
        await runtime.respond_interaction(second, {"resumed": True}, run_id="run-1")
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(run["executionOutcome"], "completed")
        self.assertEqual(run["browserResolution"]["references"], ["read"])
        self.assertNotIn("browserBlock", run)
        self.assertEqual(run["todos"][0]["status"], "done")
        for trace in [trace for trace in chat["traces"] if trace["id"] in ("early", "stale")]:
            self.assertEqual(trace["invocationStatus"], "failed")

    async def test_redirected_navigation_blocks_premature_completion_and_skip_stays_incomplete(self):
        for skip_handoff in (False, True):
            with self.subTest(skip_handoff=skip_handoff):
                runtime, session, run, _ = _make_session()
                session.context.tools = runtime.make_tools(run, session)
                dest = "https://example.com/profile"
                handoff_done = False

                async def nav(_args):
                    return {
                        "tabId": "tab-1", "requestedUrl": dest, "redirected": not handoff_done,
                        "url": dest if handoff_done else "https://example.com/login",
                    }

                async def read(_args):
                    return {"url": dest, "text": "Profile content"}

                session.context.tools.register(
                    {"type": "function", "function": {"name": "browser_navigate", "parameters": {"type": "object"}}},
                    nav, classification="navigation",
                )
                session.context.tools.register(
                    {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object"}}},
                    read, classification="readonly",
                )
                responses = iter([
                    _tool_response("nav", "browser_navigate", {"url": dest}),
                    {"content": "请先登录。", "tool_calls": [], "reasoning": ""},
                    _tool_response("ho", "browser_handoff", {"reason": "请完成登录或扫码"}),
                    _tool_response("rd", "browser_snapshot", {}),
                    _tool_response("res", "browser_task_resolve", {"summary": "Profile content", "references": ["rd"]}),
                    _tool_response("comp", "completion_submit", {"status": "completed", "summary": "Profile content", "references": ["rd"]}),
                ])

                async def complete(*_args):
                    return next(responses, {"content": "Current page", "tool_calls": [], "reasoning": ""})

                runtime.model = SimpleNamespace(complete=complete)
                task = asyncio.create_task(AgentExecutor().execute(session.context))
                interaction = await self._interaction(run)
                if skip_handoff:
                    await runtime.respond_interaction(interaction, {"cancelled": True, "skipStep": True}, run_id="run-1")
                else:
                    handoff_done = True
                    await runtime.respond_interaction(interaction, {"resumed": True}, run_id="run-1")
                await asyncio.wait_for(task, timeout=2)
                self.assertEqual(run["executionOutcome"], "incomplete" if skip_handoff else "completed")


def _tool_response(call_id, name, args):
    return {
        "content": "", "reasoning": "",
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
    }
