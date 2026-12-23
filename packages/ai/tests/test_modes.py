import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.context import ExecutionConfig
from dv_agent.runtime import TaskRuntime


def tool_call(identifier, name, args):
    return {"content": "", "tool_calls": [{"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def todo(identifier, title, status):
    return {"id": identifier, "title": title, "status": status, "result": "已完成分析" if status == "done" else "", "references": []}


class FakeModel:
    def __init__(self, handler):
        self.handler = handler
        self.seen_tools = []
        self.seen_prompts = []

    async def complete(self, model, key, messages, tools, on_delta, **kwargs):
        self.seen_tools.append([t["function"]["name"] for t in tools])
        self.seen_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
        return await self.handler(len(self.seen_tools) - 1, messages, tools)


class ModeTests(unittest.IsolatedAsyncioTestCase):
    def _make_runtime(self, model, host_override=None):
        async def host(method, args, timeout=0):
            if host_override:
                override = await host_override(method, args)
                if override is not None:
                    return override
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            if method == "browser.run":
                return {"tabId": "t1", "result": {"ok": True}}
            return {}

        async def event(*_args, **_kwargs):
            return None

        async def changed():
            return None

        async def secret(_method, _args):
            return "sk-test"

        config = ExecutionConfig({"models": [{"id": "m1"}], "skills": [], "mcp": []}, secret)
        mcp = SimpleNamespace(tools=lambda: [])
        browser_tools = [
            {"type": "function", "function": {"name": "browser_snapshot", "description": "read", "parameters": {"type": "object", "properties": {"include": {"type": "array", "items": {"type": "string"}}, "limit": {"type": "number"}}}}},
            {"type": "function", "function": {"name": "web_search", "description": "search", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_open", "description": "open", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_navigate", "description": "navigate", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_click", "description": "click", "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_eval", "description": "eval", "parameters": {"type": "object", "properties": {"script": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_take_screenshot", "description": "shot", "parameters": {"type": "object", "properties": {}}}},
        ]
        return TaskRuntime(config, model, mcp, host, event, changed, browser_tools)

    async def test_ask_mode_routes_to_qa_node_and_restricts_mutating_tools(self):
        async def handler(_turn, _messages, _tools):
            return {"content": "只读回答", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-ask", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "总结"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task
        tools = model.seen_tools[0]
        self.assertIn("browser_snapshot", tools)
        self.assertIn("web_search", tools)
        self.assertNotIn("browser_open", tools)
        self.assertIn("browser_navigate", tools)
        self.assertNotIn("browser_click", tools)
        self.assertNotIn("plan_submit", tools)
        self.assertNotIn("todo_update", tools)
        self.assertIn("Ask 只读问答", model.seen_prompts[0])
        self.assertEqual(session.running["graphNode"], "end")

    async def test_plan_mode_suspends_for_confirmation_and_skips_visual_verify(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc1",
                        "type": "function",
                        "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "测试计划", "steps": ["步骤1", "步骤2"]})},
                    }],
                }
            if turn == 1:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc2",
                        "type": "function",
                        "function": {"name": "browser_click", "arguments": json.dumps({"ref": "e1"})},
                    }],
                }
            if turn == 2:
                return tool_call("tc3", "todo_update", {"todos": [todo("1", "步骤1", "done"), todo("2", "步骤2", "pending")]})
            if turn == 3:
                return tool_call("tc4", "todo_update", {"todos": [todo("1", "步骤1", "done"), todo("2", "步骤2", "done")]})
            return {"content": "全部执行完毕", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)

        res = await rt.start({
            "run": {"runId": "r-plan", "kind": "agent", "mode": "plan", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "帮我执行"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        for _ in range(50):
            if session.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(session.plan_event)
        self.assertEqual(session.running["graphNode"], "await_confirm")
        self.assertEqual(session.running["plan"]["status"], "pending")
        await rt.confirm_plan(True, run_id=res["runId"])
        await session.task

        self.assertIn("plan_submit", model.seen_tools[0])
        self.assertNotIn("browser_click", model.seen_tools[0])
        self.assertIn("browser_click", model.seen_tools[1])
        self.assertIn("todo_update", model.seen_tools[1])
        self.assertEqual(session.running["plan"]["status"], "approved")
        self.assertTrue(all(t["status"] == "done" for t in session.running["todos"]))
        self.assertEqual(session.running["status"], "succeeded")
        self.assertFalse(any("Visual Verify" in p for p in model.seen_prompts))
        self.assertEqual(session.running["graphNode"], "end")

    async def test_research_plan_requires_confirmation_and_cites_host_evidence(self):
        calls = []
        origin = "https://one.example"
        evidence = {"id": "proof-1", "origin": origin, "url": f"{origin}/report", "title": "Report", "excerpt": "Verified result"}

        async def host_override(method, args):
            if method in ("tab.createIsolated", "tab.closeIsolated", "browser.run"):
                calls.append((method, args["runId"]))
            if method == "tab.createIsolated":
                return {"tabId": "research-tab"}
            if method == "browser.run":
                self.assertEqual(args["name"], "browser_snapshot")
                return {"tabId": "research-tab", "result": {"text": evidence["excerpt"], "researchEvidence": evidence}}
            return None

        async def handler(turn, messages, tools):
            names = {item["function"]["name"] for item in tools}
            if turn == 0:
                return tool_call("plan", "plan_submit", {"summary": "查证", "steps": ["读取报告"], "researchOrigins": [origin]})
            if "browser_snapshot" in names:
                self.assertEqual(names, {"browser_snapshot", "browser_navigate", "browser_take_screenshot"})
                if not any(msg.get("tool_call_id") == "read" for msg in messages):
                    return tool_call("read", "browser_snapshot", {})
                return {"content": "Verified result", "tool_calls": []}
            if "parallel_tasks" in names and not any(msg.get("tool_call_id") == "worker" for msg in messages):
                return tool_call("worker", "parallel_tasks", {"tasks": [{"id": "one", "prompt": "读取报告"}]})
            if "todo_update" in names and not any(msg.get("tool_call_id") == "finished" for msg in messages):
                return tool_call("finished", "todo_update", {"todos": [todo("1", "读取报告", "done")]})
            return {"content": "Verified result [来源:proof-1]", "tool_calls": []}

        rt = self._make_runtime(FakeModel(handler), host_override=host_override)
        await rt.start({
            "run": {"runId": "research", "kind": "agent", "mode": "plan", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "在公开网站查证"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "fixture"}, "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["research"]
        for _ in range(100):
            if session.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(session.plan_event)
        self.assertEqual(calls, [])
        await rt.confirm_plan(True, run_id="research")
        await session.task
        self.assertEqual(session.running["executionOutcome"], "completed")
        self.assertEqual(calls, [(method, "research:worker:one") for method in ("tab.createIsolated", "browser.run", "tab.closeIsolated")])
        self.assertIn("[Report](<https://one.example/report>)", session.context.chat["messages"][-1]["content"])

    async def test_craft_mode_auto_approves_but_unknown_page_write_blocks_completion(self):
        fail_first_click = True

        async def host_override(method, args):
            nonlocal fail_first_click
            if method == "browser.run" and args.get("name") == "browser_click" and fail_first_click:
                fail_first_click = False
                raise RuntimeError("元素未就绪")
            return None

        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "Craft 计划", "steps": ["点击按钮"]})},
                    }],
                }
            if turn == 1:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "browser_click", "arguments": json.dumps({"ref": "e1"})},
                    }],
                }
            if turn == 2:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "c3",
                        "type": "function",
                        "function": {"name": "browser_click", "arguments": json.dumps({"ref": "e1"})},
                    }],
                }
            if turn == 3:
                return tool_call("c4", "todo_update", {"todos": [todo("1", "点击按钮", "done")]})
            return {"content": "总结完成", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model, host_override=host_override)
        res = await rt.start({
            "run": {"runId": "r-craft", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "点击按钮并核对"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertIn("plan_submit", model.seen_tools[0])
        self.assertIn("browser_click", model.seen_tools[0])
        self.assertEqual(session.running["plan"]["status"], "approved")
        self.assertEqual(session.running["todos"][0]["status"], "done")
        self.assertFalse(any("Visual Verify" in p for p in model.seen_prompts))
        self.assertTrue(any("当前阶段无可用工具" in p for p in model.seen_prompts))
        self.assertEqual(session.running["executionOutcome"], "incomplete")
        self.assertTrue(session.running["unresolvedUncertainActions"])
        self.assertEqual(session.running["status"], "failed")
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_navigation_and_eval_do_not_force_verify(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return tool_call("c1", "browser_navigate", {"url": "https://example.com"})
            if turn == 1:
                return tool_call("c2", "browser_eval", {"script": "document.title"})
            if turn == 2:
                return tool_call("c3", "completion_submit", {"status": "completed", "summary": "已完成网页总结", "references": ["c2"]})
            return {"content": "已完成网页总结", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-craft-nav", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "总结当前网页"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertFalse(any("Visual Verify" in p for p in model.seen_prompts))
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_direct_todo_update_creates_and_adjusts_steps_without_plan_submit(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return tool_call("t1", "todo_update", {"todos": [todo("1", "抓取首页", "in_progress"), todo("2", "生成报告", "pending")]})
            if turn == 1:
                return tool_call("t2", "todo_update", {"todos": [
                    todo("1", "抓取首页", "done"),
                    todo("2", "补充GDP数据", "in_progress"),
                    todo("3", "生成报告", "pending"),
                ]})
            if turn == 2:
                return tool_call("t3", "todo_update", {"todos": [
                    todo("1", "抓取首页", "done"),
                    todo("2", "补充GDP数据", "done"),
                    todo("3", "生成报告", "done"),
                ]})
            if turn == 3:
                return tool_call("c_done", "completion_submit", {"status": "completed", "summary": "分析报告已完成"})
            return {"content": "分析报告已完成", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-craft-todo", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "抓取数据生成分析报告"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(len(session.running["todos"]), 3)
        self.assertTrue(all(t["status"] == "done" for t in session.running["todos"]))
        self.assertIsNone(session.running.get("plan"))

    async def test_verify_node_loops_back_to_replan_on_failure_when_enabled(self):
        from dataclasses import replace
        from unittest.mock import patch
        from dv_agent.state_machine import MODE_POLICIES
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "调研", "steps": ["抓数据"]})}}]}
            if turn == 1:
                return tool_call("done1", "todo_update", {"todos": [todo("1", "抓数据", "done")]})
            if turn == 2:
                return tool_call("verify1", "verification_submit", {"passed": False, "summary": "缺少趋势对比数据", "references": []})
            if turn == 3:
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "补充调研", "steps": ["补抓趋势"]})}}]}
            if turn == 4:
                return tool_call("done2", "todo_update", {"todos": [todo("1", "抓数据", "done"), todo("r1-1", "补抓趋势", "done")]})
            if turn == 5:
                return tool_call("proof", "browser_snapshot", {})
            if turn == 6:
                return tool_call("verify2", "verification_submit", {"passed": True, "summary": "数据完整", "references": ["proof"]})
            return {"content": "最终报告完成", "tool_calls": []}

        with patch.dict(MODE_POLICIES, {"craft": replace(MODE_POLICIES["craft"], visual_verify=True)}):
            model = FakeModel(handler)
            rt = self._make_runtime(model)
            res = await rt.start({
                "run": {"runId": "r-verify-loop", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
                "chat": {"id": "c1", "messages": [{"role": "user", "content": "抓数据写报告"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
                "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
                "config": {"skills": [], "mcp": []},
            })
            session = rt.runs[res["runId"]]
            await session.task

        self.assertEqual(session.running["replanCount"], 1)
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(session.running["graphNode"], "end")

    async def test_stagnation_circuit_breaker_stops_repeated_identical_action(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {"content": "", "tool_calls": [{"id": "p1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "点击", "steps": ["点按钮"]})}}]}
            if turn in (1, 2, 3):
                return {"content": "", "tool_calls": [{"id": f"b{turn}", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]}
            if turn == 4:
                return {"content": "换路径失败退出", "tool_calls": []}
            return {"content": "已重规划完成", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-stagnation", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "读取页面"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        traces = session.context.chat["traces"]
        self.assertTrue(any(t.get("circuitBroken") for t in traces))

    async def test_craft_mode_exposes_search_navigate_and_mutating_tools_on_first_turn(self):
        async def handler(_turn, _messages, _tools):
            return tool_call("c_done", "completion_submit", {"status": "completed", "summary": "直接回答"})

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-craft-direct", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "帮我搜一下"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        first_tools = model.seen_tools[0]
        self.assertIn("web_search", first_tools)
        self.assertIn("browser_open", first_tools)
        self.assertIn("browser_navigate", first_tools)
        self.assertIn("browser_click", first_tools)
        self.assertIn("plan_submit", first_tools)
        self.assertNotIn("verification_submit", first_tools)
        self.assertIn("Craft 模式", model.seen_prompts[0])
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_places_node_prompt_in_system_and_keeps_user_turn_last(self):
        seen_messages = []

        async def handler(turn, messages, _tools):
            seen_messages.append(messages)
            return tool_call("c_done", "completion_submit", {"status": "completed", "summary": "因为上一轮还在读取参考信息，尚未发起写入。"})

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-craft-order", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-order"},
            "chat": {
                "id": "c-order",
                "messages": [
                    {"role": "user", "content": "先帮我看看页面"},
                    {"role": "assistant", "content": "已查看"},
                    {"role": "user", "content": "为什么还没有开始写，告诉我原因"},
                ],
                "traces": [],
                "context": {"tokens": 0, "limit": 128000},
            },
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
            "tabContext": [{"id": "t1", "url": "http://localhost:8080", "title": "Designer", "active": True}],
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertEqual(len(seen_messages), 1)
        msgs = seen_messages[0]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertNotIn("[当前节点：Craft 模式]", msgs[0]["content"])
        node_idx = next(i for i, m in enumerate(msgs) if "[当前节点：Craft 模式]" in str(m.get("content", "")))
        self.assertLess(node_idx, len(msgs) - 1)
        self.assertEqual(msgs[-1]["role"], "user")
        self.assertEqual(msgs[-1]["content"], "为什么还没有开始写，告诉我原因")
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_stop_gate_injects_todos_and_recovers_from_premature_stop(self):
        seen_todo_sync = []
        seen_nudge = []

        async def handler(turn, messages, _tools):
            seen_todo_sync.append(any(
                isinstance(m.get("content"), str) and "[当前任务清单状态" in m["content"]
                for m in messages
            ))
            seen_nudge.append(any(
                isinstance(m.get("content"), str) and "仍有未完成的任务步骤" in m["content"]
                for m in messages
            ))
            if turn == 0:
                return tool_call("t1", "todo_update", {"todos": [
                    todo("1", "解析页面", "done"),
                    todo("2", "生成样式", "in_progress"),
                ]})
            if turn == 1:
                return {"content": "现在开始写入完整样式。", "tool_calls": []}
            if turn == 2:
                return tool_call("t2", "todo_update", {"todos": [
                    todo("1", "解析页面", "done"),
                    todo("2", "生成样式", "done"),
                ]})
            if turn == 3:
                return tool_call("c_done", "completion_submit", {"status": "completed", "summary": "全部步骤已完成。"})
            return {"content": "全部步骤已完成。", "tool_calls": []}

        model = FakeModel(handler)
        rt = self._make_runtime(model)
        res = await rt.start({
            "run": {"runId": "r-craft-gate-ok", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "重构页面"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(session.running["executionOutcome"], "completed")
        self.assertFalse(seen_todo_sync[0])
        self.assertTrue(seen_todo_sync[1])
        self.assertTrue(seen_nudge[2])

    async def test_craft_stop_gate_marks_failed_when_retries_exhausted_or_todo_failed(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return tool_call("t1", "todo_update", {"todos": [
                    todo("1", "第一步", "done"),
                    todo("2", "第二步", "in_progress"),
                ]})
            return {"content": "先写样式", "tool_calls": []}

        rt = self._make_runtime(FakeModel(handler))
        res = await rt.start({
            "run": {"runId": "r-craft-gate-fail", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "重构页面"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertEqual(session.running["status"], "failed")
        self.assertEqual(session.running["executionOutcome"], "incomplete")
        self.assertIn("未完成的任务步骤", session.running.get("outcomeReason", ""))

    async def test_malformed_tool_json_returns_precise_parse_feedback(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {"content": "", "tool_calls": [{"id": "bad1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{\"bad\": "}}]}
            return {"content": "已修正", "tool_calls": []}

        rt = self._make_runtime(FakeModel(handler))
        res = await rt.start({
            "run": {"runId": "r-bad-json", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "读取页面"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        tool_msgs = [m for m in session.context.chat["messages"] if m.get("role") == "tool"]
        self.assertTrue(any("JSON 解析失败" in m.get("content", "") for m in tool_msgs))

    async def test_ask_mode_exposes_structured_extract_via_browser_read_and_wraps_nonce(self):
        from dv_agent.tool_policy import builtin_classification

        self.assertEqual(builtin_classification("browser_snapshot"), "readonly")

        async def handler(turn, _messages, _tools):
            if turn == 0:
                return tool_call("ext1", "browser_snapshot", {"include": ["tables"], "limit": 5})
            return {"content": "提取完成", "tool_calls": []}

        async def host_override(method, args):
            if method == "browser.run" and args.get("name") == "browser_snapshot":
                return {"tabId": "t1", "result": {"url": "https://example.com", "title": "T", "totalMatched": 1, "returnedCount": 1, "offset": 0, "hasMore": False, "truncated": False, "tables": [{"headers": ["H"], "rows": [["V"]], "totalRows": 1, "truncated": False}]}}
            return None

        model = FakeModel(handler)
        rt = self._make_runtime(model, host_override=host_override)
        res = await rt.start({
            "run": {"runId": "r-ask-ext", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "提取表格"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs[res["runId"]]
        await session.task

        self.assertIn("browser_snapshot", model.seen_tools[0])
        self.assertNotIn("browser_extract_tables", model.seen_tools[0])
        self.assertNotIn("browser_extract_links", model.seen_tools[0])
        tool_msgs = [m for m in session.context.chat["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertIn("<untrusted_page_content nonce=", tool_msgs[0]["content"])
