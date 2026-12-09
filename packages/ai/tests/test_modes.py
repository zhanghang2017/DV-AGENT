import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.context import ExecutionConfig
from dv_agent.runtime import TaskRuntime


class FakeModel:
    def __init__(self, handler):
        self.handler = handler
        self.seen_tools = []
        self.seen_prompts = []

    async def complete(self, model, key, messages, tools, on_delta, **kwargs):
        self.seen_tools.append([t["function"]["name"] for t in tools])
        self.seen_prompts.append(messages[0]["content"])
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
            {"type": "function", "function": {"name": "browser_read", "description": "read", "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {"name": "browser_click", "description": "click", "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "browser_screenshot", "description": "shot", "parameters": {"type": "object", "properties": {}}}},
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
        self.assertIn("browser_read", tools)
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
                return {"content": "步骤1完成", "tool_calls": []}
            if turn == 3:
                return {"content": "步骤2完成", "tool_calls": []}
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
        self.assertFalse(any("Visual Verify" in p for p in model.seen_prompts))
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_mode_auto_approves_replans_on_error_and_runs_visual_verify(self):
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
                return {"content": "点击完成", "tool_calls": []}
            if turn == 4:
                return {"content": "视觉验收通过", "tool_calls": []}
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
        self.assertNotIn("browser_click", model.seen_tools[0])
        self.assertEqual(session.running["plan"]["status"], "approved")
        self.assertEqual(session.running["todos"][0]["status"], "done")
        self.assertTrue(any("Visual Verify" in p for p in model.seen_prompts))
        self.assertEqual(session.running["graphNode"], "end")

    async def test_craft_verify_node_loops_back_to_replan_on_failure(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "调研", "steps": ["抓数据"]})}}]}
            if turn == 1:
                return {"content": "抓完第一页", "tool_calls": []}
            if turn == 2:
                return {"content": "验收未通过：缺少趋势对比数据", "tool_calls": []}
            if turn == 3:
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "补充调研", "steps": ["补抓趋势"]})}}]}
            if turn == 4:
                return {"content": "已补抓趋势数据", "tool_calls": []}
            if turn == 5:
                return {"content": "验收通过：数据完整", "tool_calls": []}
            return {"content": "最终报告完成", "tool_calls": []}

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
        self.assertEqual(session.running["graphNode"], "end")

    async def test_stagnation_circuit_breaker_stops_repeated_identical_action(self):
        async def handler(turn, _messages, _tools):
            if turn == 0:
                return {"content": "", "tool_calls": [{"id": "p1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "点击", "steps": ["点按钮"]})}}]}
            if turn in (1, 2, 3):
                return {"content": "", "tool_calls": [{"id": f"b{turn}", "type": "function", "function": {"name": "browser_read", "arguments": "{}"}}]}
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
