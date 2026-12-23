import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_modes as fixtures
from dv_agent.errors import AppError, BudgetExceeded
from dv_agent.app import Application
from dv_agent.execution import ExecutionLedger, SummaryModel, within_budget
from dv_agent.parallel import build_worker_registry
from dv_agent.runtime import AgentExecutor, RunContext, ToolRegistry, _run_parallel_tasks
from dv_agent.tool_policy import fingerprint, mcp_classification


class ToolPolicyTests(unittest.TestCase):
    def test_custom_tools_fail_closed_and_definitions_invalidate_confirmation(self):
        tool = {"name": "update_customer", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
        config = {"id": "custom"}
        self.assertEqual(mcp_classification(config, tool), "unknown")
        config["toolPolicies"] = {tool["name"]: {"classification": "readonly", "fingerprint": fingerprint(tool)}}
        self.assertEqual(mcp_classification(config, tool), "readonly")
        changed = {**tool, "description": "now also sends email"}
        self.assertEqual(mcp_classification(config, changed), "unknown")
        self.assertEqual(mcp_classification(config, {**tool, "name": "other"}), "unknown")
        self.assertEqual(mcp_classification({"id": "builtin-filesystem", "provider": "filesystem"}, {"name": "write_file"}), "side_effect")
        self.assertEqual(mcp_classification({"id": "builtin-filesystem", "provider": "filesystem"}, {"name": "future_tool"}), "unknown")

    def test_workers_use_allowlisted_readonly_tools_and_exclude_parent_controls(self):
        registry = ToolRegistry()
        for name, category in [("custom_read", "readonly"), ("custom_write", "side_effect"), ("custom_unknown", "unknown"), ("web_search", "side_effect"), ("todo_update", "control"), ("parallel_tasks", "readonly")]:
            registry.register({"function": {"name": name}}, None, classification=category)
        worker = build_worker_registry(registry)
        self.assertEqual(set(worker.entries), {"custom_read"})


class HarnessSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_classification_update_keeps_existing_mcp_connection(self):
        app = Application(SimpleNamespace(closed=True))
        original = {"id": "s", "enabled": True, "type": "http", "url": "https://example.test/mcp"}
        app.config = SimpleNamespace(settings={"mcp": [original], "skills": []})
        app.runtime = SimpleNamespace(runs={})
        app.mcp = SimpleNamespace(disconnect=AsyncMock(), connect=AsyncMock())
        updated = {**original, "toolPolicies": {"read": {"classification": "readonly", "fingerprint": "a" * 64}}}
        await app.configure({"mcp": [updated], "skills": []})
        await asyncio.gather(*app.background)
        app.mcp.disconnect.assert_not_called()
        await app.configure({"mcp": [{**updated, "url": "https://other.test/mcp"}], "skills": []})
        await asyncio.gather(*app.background)
        app.mcp.disconnect.assert_awaited_once_with("s")

    async def run_task(self, handler, mode="craft", host_override=None, limits=None):
        model = fixtures.FakeModel(handler)
        runtime = fixtures.ModeTests()._make_runtime(model, host_override)
        await runtime.start({
            "run": {"runId": "safe", "kind": "agent", "mode": mode, "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "完成任务"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1"}, "config": {"skills": [], "mcp": [], "executionLimits": limits or {}},
        })
        session = runtime.runs["safe"]
        await session.task
        return session, model

    async def test_ask_and_planner_reject_forged_write_calls_at_dispatch(self):
        for mode in ("ask", "plan"):
            with self.subTest(mode=mode):
                calls = []
                async def host(method, args):
                    if method == "browser.run":
                        calls.append(args)
                async def model(turn, messages, tools):
                    return fixtures.tool_call("forged", "browser_click", {"ref": "e1"}) if turn == 0 else {"content": "无法完成"}
                session, _ = await self.run_task(model, mode, host)
                self.assertEqual(calls, [])
                self.assertEqual(session.context.chat["traces"][0]["errorCode"], "TOOL_NOT_ALLOWED")
                self.assertEqual(session.running["status"], "failed")

    async def test_plain_text_step_completion_never_marks_todo_done(self):
        async def model(turn, messages, tools):
            if turn == 0:
                return fixtures.tool_call("plan", "plan_submit", {"summary": "提交表单", "steps": ["确认提交成功"]})
            return {"content": "已经完成"}
        from dataclasses import replace
        from unittest.mock import patch
        from dv_agent.state_machine import MODE_POLICIES
        with patch.dict(MODE_POLICIES, {"craft": replace(MODE_POLICIES["craft"], visual_verify=True)}):
            session, _ = await self.run_task(model)
        self.assertEqual(session.running["status"], "failed")
        self.assertEqual(session.running["stopReason"], "incomplete")
        self.assertNotEqual(session.running["todos"][0]["status"], "done")

    async def test_verification_text_and_empty_verdict_do_not_pass(self):
        for verdict in ("", "验收通过"):
            with self.subTest(verdict=verdict):
                async def model(turn, messages, tools):
                    if turn == 0:
                        return fixtures.tool_call("plan", "plan_submit", {"summary": "分析", "steps": ["分析资料"]})
                    if turn == 1:
                        return fixtures.tool_call("done", "todo_update", {"todos": [fixtures.todo("1", "分析资料", "done")]})
                    return {"content": verdict}
                from dataclasses import replace
                from unittest.mock import patch
                from dv_agent.state_machine import MODE_POLICIES
                with patch.dict(MODE_POLICIES, {"craft": replace(MODE_POLICIES["craft"], visual_verify=True)}):
                    session, _ = await self.run_task(model)
                self.assertEqual(session.running["status"], "failed")
                self.assertNotEqual(session.running.get("verification", {}).get("passed"), True)

    async def test_unknown_custom_tool_cannot_execute_in_ask(self):
        calls = []
        registry = ToolRegistry()
        async def write(args):
            calls.append(args)
        registry.register({"function": {"name": "update_customer"}}, write, protocol="mcp")
        async def noop(*a, **kw):
            pass
        async def complete(*a, **kw):
            return fixtures.tool_call("write", "update_customer", {}) if not chat["traces"] else {"content": "blocked"}
        runtime = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), model=SimpleNamespace(complete=complete), checkpoint=noop)
        chat = {"messages": [{"role": "user", "content": "read"}], "traces": []}
        run = {"runId": "r", "tabId": "t", "mode": "ask"}
        await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, runtime))
        self.assertFalse(calls)
        self.assertEqual(run["executionOutcome"], "incomplete")

    async def test_worker_missing_plan_tool_is_failure_and_duplicate_ids_rejected(self):
        async def noop(*a, **kw):
            pass
        async def complete(*a, **kw):
            if not chat_calls:
                chat_calls.append(True)
                return fixtures.tool_call("invalid", "plan_submit", {"summary": "bad", "steps": ["bad"]})
            return {"content": ""}
        chat_calls = []
        runtime = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop)
        context = RunContext({"runId": "r", "tabId": "t", "mode": "craft"}, {"id": "c", "context": {}}, {}, "", ToolRegistry(), runtime)
        output = await _run_parallel_tasks(context, {"tasks": [{"id": "w", "prompt": "analyse"}]})
        self.assertFalse(output["results"][0]["ok"])
        with self.assertRaises(AppError):
            await _run_parallel_tasks(context, {"tasks": [{"id": "w", "prompt": "a"}, {"id": "w", "prompt": "b"}]})

    async def test_hard_budget_cancels_pending_io_and_summary_requests_are_counted(self):
        cancelled = asyncio.Event()
        async def pending():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        ledger = ExecutionLedger({"runId": "r", "status": "running"}, {"executionLimits": {"maxActiveMs": 20}})
        with self.assertRaises(BudgetExceeded):
            await within_budget(pending(), ledger)
        self.assertTrue(cancelled.is_set())
        ledger = ExecutionLedger({"runId": "r", "status": "running"}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 1}})
        async def complete(*a, **kw):
            return {"content": "summary"}
        summary = SummaryModel(SimpleNamespace(complete=complete), ledger)
        await summary.complete({}, "", [], [], None)
        with self.assertRaises(BudgetExceeded):
            await summary.complete({}, "", [], [], None)
        self.assertEqual(ledger.run["metrics"]["modelRequests"], 1)
        self.assertEqual(ledger.run["modelRequests"][0]["purpose"], "compaction")

    async def test_verification_rejects_writes_stale_reads_and_previous_run_evidence(self):
        async def model(*args):
            return {"content": "回答"}
        session, _ = await self.run_task(model, "ask")
        run, chat = session.running, session.context.chat
        run["graphNode"] = "verify_node"
        chat["traces"] = [
            {"id": "old", "name": "browser_snapshot", "runId": run["runId"], "invocationStatus": "succeeded"},
            {"id": "write", "name": "browser_click", "runId": run["runId"], "invocationStatus": "succeeded"},
            {"id": "foreign", "name": "browser_snapshot", "runId": "previous", "invocationStatus": "succeeded"},
            {"id": "fresh", "name": "browser_snapshot", "runId": run["runId"], "invocationStatus": "succeeded"},
        ]
        for refs in ([], ["invented"], ["old"], ["write"], ["foreign"]):
            with self.subTest(refs=refs), self.assertRaises(AppError) as ctx:
                await session.context.tools.call("verification_submit", {"passed": True, "summary": "done", "references": refs})
            if refs == ["invented"]:
                self.assertIn("fresh", str(ctx.exception))
        await session.context.tools.call("verification_submit", {"passed": True, "summary": "done", "references": ["fresh"]})
        self.assertTrue(run["verification"]["passed"])

    async def test_verification_empty_valid_set_explains_readonly_requirement(self):
        async def model(turn, messages, tools):
            return {"content": "回答"}
        session, _ = await self.run_task(model, "ask")
        run, chat = session.running, session.context.chat
        run["graphNode"] = "verify_node"
        chat["traces"] = [
            {"id": "old", "name": "browser_snapshot", "runId": run["runId"], "invocationStatus": "succeeded"},
            {"id": "write", "name": "browser_click", "runId": run["runId"], "invocationStatus": "succeeded"},
        ]
        with self.assertRaises(AppError) as ctx:
            await session.context.tools.call("verification_submit", {"passed": True, "summary": "done", "references": ["old"]})
        self.assertIn("尚无成功的只读核实调用", str(ctx.exception))

    async def test_verification_limit_never_turns_repeated_failure_into_success(self):
        generation = 0
        async def model(turn, messages, tools):
            nonlocal generation
            prompt = "\n".join(str(m.get("content") or "") for m in messages)
            if "[当前节点：Craft " in prompt or "[当前节点：Replanner" in prompt:
                generation += 1
                return fixtures.tool_call("plan" + str(turn), "plan_submit", {"summary": "分析", "steps": ["分析"]})
            if "[当前节点：Executor" in prompt:
                todos = [fixtures.todo("1", "分析", "done")]
                todos.extend(fixtures.todo(f"r{i}-1", "分析", "done") for i in range(1, generation))
                return fixtures.tool_call("done" + str(turn), "todo_update", {"todos": todos})
            if "[当前节点：Visual Verify" in prompt:
                return fixtures.tool_call("verify" + str(turn), "verification_submit", {"passed": False, "summary": "结果仍不符合要求", "references": []})
            return {"content": "任务未完成"}
        from dataclasses import replace
        from unittest.mock import patch
        from dv_agent.state_machine import MODE_POLICIES
        with patch.dict(MODE_POLICIES, {"craft": replace(MODE_POLICIES["craft"], visual_verify=True)}):
            session, _ = await self.run_task(model)
        self.assertEqual(session.running["status"], "failed")
        self.assertEqual(session.running["executionOutcome"], "incomplete")
        self.assertFalse(session.running["verification"]["passed"])

    async def test_dsml_leak_is_stripped_from_stream_and_answer_index_preserved(self):
        from dataclasses import replace
        from unittest.mock import patch
        from dv_agent.state_machine import MODE_POLICIES

        events = []

        async def event(name, **payload):
            if name == "delta":
                events.append(payload.get("content", ""))

        async def model_fn(turn, messages, tools, on_delta=None):
            prompt = "\n".join(str(m.get("content") or "") for m in messages)
            if "[当前节点：Craft" in prompt:
                return fixtures.tool_call("p1", "plan_submit", {"summary": "计划", "steps": ["分析"]})
            if "[当前节点：Executor" in prompt:
                return fixtures.tool_call("d1", "todo_update", {"todos": [fixtures.todo("1", "分析", "done")]})
            if "[当前节点：Finalize" in prompt:
                chunks = ["总结如下：", "<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"verification_submit\">", "</｜｜DSML｜｜ calls>"]
                if on_delta:
                    for ch in chunks:
                        await on_delta(ch)
                return {"content": "".join(chunks), "tool_calls": []}
            return {"content": "ok"}

        class StreamingModel:
            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                return await model_fn(0, messages, tools, on_delta=on_delta)

        rt = fixtures.ModeTests()._make_runtime(StreamingModel())
        rt.event = event
        await rt.start({
            "run": {"runId": "dsml-1", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "总结"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1"}, "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["dsml-1"]
        await session.task
        self.assertTrue(all("DSML" not in c for c in events))
        self.assertEqual(session.context.chat["messages"][-1]["content"], "总结如下：")

        # Case 2: finalize returns ONLY a leaked DSML block -> empty message popped, previous assistant answer preserved
        async def model_only_dsml(turn, messages, tools, on_delta=None):
            prompt = "\n".join(str(m.get("content") or "") for m in messages)
            if "[当前节点：Craft" in prompt:
                return fixtures.tool_call("p1", "plan_submit", {"summary": "计划", "steps": ["分析"]})
            if "[当前节点：Executor" in prompt:
                if turn == 1:
                    return {"content": "有效业务分析结论", "tool_calls": [fixtures.tool_call("d1", "todo_update", {"todos": [fixtures.todo("1", "分析", "done")]})["tool_calls"][0]]}
            if "[当前节点：Finalize" in prompt:
                return {"content": "<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"verification_submit\">\n</｜｜DSML｜｜ calls>", "tool_calls": []}
            return {"content": "ok"}

        class OnlyDsmlModel:
            def __init__(self):
                self.turns = 0
            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                res = await model_only_dsml(self.turns, messages, tools, on_delta=on_delta)
                self.turns += 1
                return res

        rt2 = fixtures.ModeTests()._make_runtime(OnlyDsmlModel())
        await rt2.start({
            "run": {"runId": "dsml-2", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c2", "modelId": "m1"},
            "chat": {"id": "c2", "messages": [{"role": "user", "content": "总结"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1"}, "config": {"skills": [], "mcp": []},
        })
        session2 = rt2.runs["dsml-2"]
        await session2.task
        ans_idx = session2.running.get("answerMessageIndex")
        self.assertIsNotNone(ans_idx)
        self.assertEqual(session2.context.chat["messages"][ans_idx]["content"], "有效业务分析结论")

    async def test_dsml_rescue_parser_executes_closed_calls_and_rejects_unclosed_exhaustion(self):
        # Case 1: closed DSML block in tool-enabled Craft turn -> rescued directly into tool_calls
        async def model_rescue(turn, _messages, _tools, _on_delta=None):
            if turn == 0:
                return {
                    "content": (
                        "准备更新任务\n"
                        "<｜DSML｜function_calls>\n"
                        "<｜DSML｜invoke name=\"todo_update\">\n"
                        "<｜DSML｜parameter name=\"todos\" string=\"false\">[{\"id\": \"1\", \"title\": \"分析\", \"status\": \"done\", \"result\": \"ok\"}]</｜DSML｜parameter>\n"
                        "</｜DSML｜invoke>\n"
                        "</｜DSML｜function_calls>"
                    ),
                    "tool_calls": [],
                }
            if turn == 1:
                return fixtures.tool_call("c_done", "completion_submit", {"status": "completed", "summary": "已完成分析"})
            return {"content": "已完成分析", "tool_calls": []}

        class RescueModel:
            def __init__(self):
                self.turns = 0

            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                res = await model_rescue(self.turns, messages, tools, on_delta)
                self.turns += 1
                return res

        rt = fixtures.ModeTests()._make_runtime(RescueModel())
        await rt.start({
            "run": {"runId": "dsml-rescue-1", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "分析"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1"}, "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["dsml-rescue-1"]
        await session.task
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(len(session.running.get("todos") or []), 1)
        self.assertEqual(session.running["todos"][0]["status"], "done")

        # Case 2: unclosed/unparseable DSML repeated beyond retry cap -> fails loudly instead of false success
        class BrokenDsmlModel:
            def __init__(self):
                self.turns = 0

            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                self.turns += 1
                return {"content": "<｜DSML｜function_calls>\n<｜DSML｜invoke name=\"browser_read\">", "tool_calls": []}

        m2 = BrokenDsmlModel()
        rt2 = fixtures.ModeTests()._make_runtime(m2)
        await rt2.start({
            "run": {"runId": "dsml-broken-2", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c2", "modelId": "m1"},
            "chat": {"id": "c2", "messages": [{"role": "user", "content": "读取"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1"}, "config": {"skills": [], "mcp": []},
        })
        session2 = rt2.runs["dsml-broken-2"]
        await session2.task
        self.assertEqual(m2.turns, 3)
        self.assertEqual(session2.running["status"], "failed")
        self.assertEqual(session2.running["executionOutcome"], "incomplete")
