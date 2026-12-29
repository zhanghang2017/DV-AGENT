import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_modes as fixtures
from dv_agent.runtime import TaskRuntime
from dv_agent.tool_policy import builtin_classification, is_deferred_tool


async def _noop(*_args, **_kwargs):
    return None


def _make_mcp_tool(name: str, server: str = "demo", classification: str = "readonly", description: str = "扩展工具"):
    return {
        "server": server,
        "original": name,
        "limitKey": f"{server}:{name}",
        "classification": classification,
        "definition": {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {"input": {"type": "string"}},
                    "required": ["input"],
                    "additionalProperties": False,
                },
            },
        },
    }


class ToolSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_workspace_exec_is_not_activated_by_history_or_when_sandbox_is_unavailable(self):
        from test_phase4a_interactions import _make_session
        from dv_agent.runtime import AgentExecutor

        runtime, session, run, chat = _make_session()
        chat["messages"][:0] = [
            {"role": "assistant", "content": "", "tool_calls": fixtures.tool_call("old", "workspace_exec", {"command": "old"})["tool_calls"]},
            {"role": "tool", "tool_call_id": "old", "content": "{}"},
        ]
        original_host = runtime.host

        async def host(method, args=None, timeout=None):
            if method == "workspace.status":
                return {"available": False, "message": "Modal unavailable"}
            if method == "workspace.exec":
                self.fail("An unavailable sandbox must not execute")
            return await original_host(method, args, timeout)

        async def handler(turn, messages, tools):
            self.assertNotIn("workspace_exec", [tool["function"]["name"] for tool in tools])
            if turn == 0:
                return fixtures.tool_call("activate", "tool_search", {"names": ["workspace_exec"]})
            if turn == 1:
                reply = next(msg for msg in messages if msg.get("tool_call_id") == "activate")
                self.assertEqual(json.loads(reply["content"])["unavailable"], {"workspace_exec": "Modal unavailable"})
                return {"content": "Use public data without a script."}
            return {"content": "Use public data without a script."}

        runtime.host = host
        runtime.model = fixtures.FakeModel(handler)
        session.context.tools = runtime.make_tools(run, session)
        await AgentExecutor().execute(session.context)
        self.assertEqual(run["executionOutcome"], "completed")

    def test_deferral_classification_metadata(self):
        self.assertEqual(builtin_classification("tool_search"), "readonly")
        self.assertFalse(is_deferred_tool("doc_write"))
        self.assertTrue(is_deferred_tool("browser_drag"))
        self.assertTrue(is_deferred_tool("any_mcp_tool", protocol="mcp"))
        self.assertFalse(is_deferred_tool("doc_read"))
        self.assertFalse(is_deferred_tool("artifact_write"))
        self.assertTrue(is_deferred_tool("workspace_exec"))
        self.assertFalse(is_deferred_tool("browser_read"))

    async def test_explicit_document_request_activates_write_schema_without_search(self):
        async def handler(turn, _messages, tools):
            self.assertIn("workspace_exec", [t["function"]["name"] for t in tools])
            return {"content": "ok", "tool_calls": []}

        runtime = fixtures.ModeTests()._make_runtime(fixtures.FakeModel(handler))
        await runtime.start({
            "run": {"runId": "doc", "kind": "agent", "mode": "craft", "tabId": "tab", "chatId": "chat", "modelId": "m1"},
            "chat": {"id": "chat", "messages": [{"role": "user", "content": "请导出 Excel 表格"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session = runtime.runs["doc"]
        await session.task
        self.assertEqual(session.running["executionOutcome"], "completed")
        self.assertIn("workspace_exec", session.running["activatedTools"])

    async def test_first_turn_defers_schemas_and_activates_append_only(self):
        seen_tools: list[list[str]] = []
        seen_messages: list[list[dict]] = []
        mcp_calls: list[dict] = []

        async def handler(turn, messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            seen_messages.append(messages)
            if turn == 0:
                return fixtures.tool_call("ts1", "tool_search", {"names": ["notion_search"]})
            if turn == 1:
                ts_msg = next(m for m in messages if m.get("tool_call_id") == "ts1")
                ts_payload = json.loads(ts_msg["content"])
                self.assertEqual([item["name"] for item in ts_payload["found"]], ["notion_search"])
                self.assertIn("parameters", ts_payload["found"][0])
                return fixtures.tool_call("mc1", "tool_invoke", {"name": "notion_search", "arguments": {"input": "Q4"}})
            return {"content": "检索完成", "tool_calls": []}

        async def host(method, params=None, timeout=None):
            if method == "run.checkpoint":
                return {"sequence": params["sequence"]}
            if method == "mcp.call":
                mcp_calls.append(params)
                return {"ok": True, "hits": ["doc1"]}
            return {"ok": True}

        mcp_entries = [
            _make_mcp_tool("notion_search", server="notion", classification="readonly", description="检索 Notion 页面内容"),
            _make_mcp_tool("notion_write", server="notion", classification="side_effect", description="写入 Notion 页面"),
        ]
        cfg = SimpleNamespace(
            settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
            secret=lambda _k: asyncio.sleep(0, result=""),
        )
        async def mcp_call(server, tool, args):
            mcp_calls.append({"server": server, "tool": tool, "args": args})
            return {"ok": True, "hits": ["doc1"]}

        mcp = SimpleNamespace(tools=lambda: mcp_entries, config=lambda s: {"name": s}, call=mcp_call)
        rt = TaskRuntime(cfg, fixtures.FakeModel(handler), mcp, host, _noop, _noop, [], {})
        await rt.start({
            "run": {"runId": "r-ts-1", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-ts-1", "modelId": "m1"},
            "chat": {"id": "c-ts-1", "messages": [{"role": "user", "content": "查一下 Notion 里关于 Q4 的页面"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        await rt.runs["r-ts-1"].task

        self.assertNotIn("doc_write", seen_tools[0])
        self.assertNotIn("notion_search", seen_tools[0])
        self.assertNotIn("notion_write", seen_tools[0])
        self.assertIn("tool_search", seen_tools[0])
        self.assertIn("tool_invoke", seen_tools[0])

        index_msgs = [m["content"] for m in seen_messages[0] if isinstance(m.get("content"), str) and "[可用扩展工具索引" in m["content"]]
        self.assertEqual(len(index_msgs), 1)
        self.assertIn("notion_search", index_msgs[0])
        self.assertIn("mcp:notion", index_msgs[0])

        # Pure-history tool_search + tool_invoke keeps top-level tools[] immutable across turns (preserving KV cache).
        self.assertEqual(seen_tools[1], seen_tools[0])
        self.assertEqual(seen_tools[2], seen_tools[0])
        self.assertEqual(len(mcp_calls), 1)
        self.assertEqual(mcp_calls[0]["tool"], "notion_search")

    async def test_ask_mode_tool_search_cannot_activate_side_effect_tools(self):
        seen_tools: list[list[str]] = []
        search_results: list[dict] = []

        async def handler(turn, messages, _tools):
            seen_tools.append([t["function"]["name"] for t in _tools])
            if turn == 0:
                return fixtures.tool_call("ts-ask", "tool_search", {"names": ["doc_write", "notion_write", "notion_search"]})
            for msg in messages:
                if msg.get("role") == "tool" and msg.get("tool_call_id") == "ts-ask":
                    search_results.append(json.loads(msg["content"]))
            return {"content": "只读完成", "tool_calls": []}

        async def host(method, params=None, timeout=None):
            if method == "run.checkpoint":
                return {"sequence": params["sequence"]}
            return {"ok": True}

        mcp_entries = [
            _make_mcp_tool("notion_search", server="notion", classification="readonly", description="检索 Notion 页面"),
            _make_mcp_tool("notion_write", server="notion", classification="side_effect", description="写入 Notion 页面"),
        ]
        cfg = SimpleNamespace(
            settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
            secret=lambda _k: asyncio.sleep(0, result=""),
        )
        async def mcp_call(server, tool, args):
            mcp_calls.append({"server": server, "tool": tool, "args": args})
            return {"ok": True, "hits": ["doc1"]}

        mcp = SimpleNamespace(tools=lambda: mcp_entries, config=lambda s: {"name": s}, call=mcp_call)
        rt = TaskRuntime(cfg, fixtures.FakeModel(handler), mcp, host, _noop, _noop, [], {})
        await rt.start({
            "run": {"runId": "r-ts-ask", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c-ts-ask", "modelId": "m1"},
            "chat": {"id": "c-ts-ask", "messages": [{"role": "user", "content": "查一下 Notion"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        await rt.runs["r-ts-ask"].task

        self.assertEqual(len(search_results), 1)
        self.assertEqual(search_results[0]["activated"], ["notion_search"])
        self.assertEqual(seen_tools[1], seen_tools[0])
        self.assertNotIn("doc_write", seen_tools[1])
        self.assertNotIn("notion_write", seen_tools[1])

    async def test_first_turn_passthrough_for_deliverables_and_history(self):
        seen_tools: list[list[str]] = []

        async def handler(_turn, _messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            return {"content": "ok", "tool_calls": []}

        async def host(method, params=None, timeout=None):
            if method == "run.checkpoint":
                return {"sequence": params["sequence"]}
            return {"ok": True}

        mcp_entries = [
            _make_mcp_tool("notion_search", server="notion", classification="readonly", description="检索 Notion 页面"),
        ]
        cfg = SimpleNamespace(
            settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
            secret=lambda _k: asyncio.sleep(0, result=""),
        )
        async def mcp_call(server, tool, args):
            mcp_calls.append({"server": server, "tool": tool, "args": args})
            return {"ok": True, "hits": ["doc1"]}

        mcp = SimpleNamespace(tools=lambda: mcp_entries, config=lambda s: {"name": s}, call=mcp_call)
        rt = TaskRuntime(cfg, fixtures.FakeModel(handler), mcp, host, _noop, _noop, [], {})
        await rt.start({
            "run": {
                "runId": "r-ts-pass",
                "kind": "agent",
                "mode": "craft",
                "tabId": "t1",
                "chatId": "c-ts-pass",
                "modelId": "m1",
                "deliverables": [{"id": "d1", "requirement": "Word 报告", "format": "docx", "required": True}],
            },
            "chat": {
                "id": "c-ts-pass",
                "messages": [
                    {"role": "user", "content": "先查一下"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "old1", "type": "function", "function": {"name": "notion_search", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "old1", "content": "{}"},
                    {"role": "user", "content": "生成 Word 报告"},
                ],
                "traces": [{"id": "old1", "name": "notion_search", "invocationStatus": "succeeded"}],
                "context": {"tokens": 0, "limit": 32000},
            },
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        await rt.runs["r-ts-pass"].task

        self.assertIn("workspace_exec", seen_tools[0])
        self.assertIn("notion_search", seen_tools[0])

    async def test_unactivated_deferred_tool_returns_self_heal_guidance_and_recovers(self):
        seen_tools: list[list[str]] = []

        async def handler(turn, messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            if turn == 0:
                return fixtures.tool_call("call_direct", "notion_search", {"input": "Q4"})
            if turn == 1:
                tool_msg = next(m for m in messages if m.get("tool_call_id") == "call_direct")
                self.assertEqual(json.loads(tool_msg["content"])["code"], "TOOL_DEFERRED_NOT_ACTIVATED")
                self.assertNotIn("notion_search", seen_tools[-1])
                return fixtures.tool_call("direct_retry", "notion_search", {"input": "Q4"})
            if turn == 2:
                tool_msg = next(m for m in messages if m.get("tool_call_id") == "direct_retry")
                self.assertEqual(json.loads(tool_msg["content"])["code"], "TOOL_DEFERRED_NOT_ACTIVATED")
                return fixtures.tool_call("ts_fix", "tool_search", {"names": ["notion_search"]})
            if turn == 3:
                return fixtures.tool_call("call_ok", "tool_invoke", {"name": "notion_search", "arguments": {"input": "Q4"}})
            return {"content": "自愈检索成功", "tool_calls": []}

        async def host(method, params=None, timeout=None):
            if method == "run.checkpoint":
                return {"sequence": params["sequence"]}
            return {"ok": True}

        mcp_entries = [
            _make_mcp_tool("notion_search", server="notion", classification="readonly", description="检索 Notion 页面"),
        ]
        cfg = SimpleNamespace(
            settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
            secret=lambda _k: asyncio.sleep(0, result=""),
        )

        async def mcp_call(server, tool, args):
            return {"ok": True, "hits": ["doc1"]}

        mcp = SimpleNamespace(tools=lambda: mcp_entries, config=lambda s: {"name": s}, call=mcp_call)
        rt = TaskRuntime(cfg, fixtures.FakeModel(handler), mcp, host, _noop, _noop, [], {})
        await rt.start({
            "run": {"runId": "r-ts-heal", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c-ts-heal", "modelId": "m1"},
            "chat": {"id": "c-ts-heal", "messages": [{"role": "user", "content": "查一下 Notion"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["r-ts-heal"]
        await session.task

        self.assertNotIn("notion_search", seen_tools[0])
        self.assertEqual(seen_tools[3], seen_tools[0])
        self.assertEqual(session.context.run["executionOutcome"], "completed")

    async def test_skill_read_batch_files_and_preactivates_declared_tools(self):
        from tempfile import TemporaryDirectory

        seen_tools: list[list[str]] = []
        with TemporaryDirectory() as tmpdir:
            sdir = Path(tmpdir)
            (sdir / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: demo\ntools:\n  - notion_search\n---\n使用 notion_search 检索。\n",
                encoding="utf-8",
            )
            (sdir / "guide.md").write_text("补充指南", encoding="utf-8")

            async def handler(turn, messages, tools):
                seen_tools.append([t["function"]["name"] for t in tools])
                if turn == 0:
                    return fixtures.tool_call("sr1", "skill_read", {"id": "s-demo", "files": ["SKILL.md", "guide.md"]})
                if turn == 1:
                    batch_msg = json.loads(next(m for m in messages if m.get("tool_call_id") == "sr1")["content"])
                    self.assertIn("SKILL.md", batch_msg["files"])
                    self.assertIn("补充指南", batch_msg["files"]["guide.md"])
                    return fixtures.tool_call("ns1", "notion_search", {"input": "hello"})
                return {"content": "完成", "tool_calls": []}

            async def host(method, params=None, timeout=None):
                if method == "run.checkpoint":
                    return {"sequence": params["sequence"]}
                return {"ok": True}

            mcp_entries = [
                _make_mcp_tool("notion_search", server="notion", classification="readonly", description="检索 Notion 页面"),
            ]
            skills_cfg = [{"id": "s-demo", "name": "demo-skill", "description": "demo", "directory": str(sdir), "enabled": True}]
            cfg = SimpleNamespace(
                settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": skills_cfg, "mcp": [], "executionLimits": {}},
                secret=lambda _k: asyncio.sleep(0, result=""),
            )

            async def mcp_call(server, tool, args):
                return {"ok": True}

            mcp = SimpleNamespace(tools=lambda: mcp_entries, config=lambda s: {"name": s}, call=mcp_call)
            rt = TaskRuntime(cfg, fixtures.FakeModel(handler), mcp, host, _noop, _noop, [], {})
            await rt.start({
                "run": {"runId": "r-sr-batch", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-sr-batch", "modelId": "m1"},
                "chat": {"id": "c-sr-batch", "messages": [{"role": "user", "content": "用 demo-skill"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
                "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
                "config": {"skills": skills_cfg, "mcp": []},
            })
            session = rt.runs["r-sr-batch"]
            await session.task

            self.assertTrue(seen_tools, f"model not called: {session.context.run}")
            self.assertNotIn("notion_search", seen_tools[0])
            self.assertIn("notion_search", seen_tools[1])
            self.assertEqual(session.context.run["executionOutcome"], "completed")

    async def test_tool_search_query_ranks_mixed_language_and_exact_name_hits(self):
        from dv_agent.tool_registry import ToolRegistry, register_tool_search

        registry = ToolRegistry()
        registry.register(
            {
                "type": "function",
                "function": {
                    "name": "workspace_exec",
                    "description": "在按需启用的隔离 Modal 沙箱运行 Python。",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            lambda _a: asyncio.sleep(0, result={}),
            deferred=True,
        )
        registry.register(
            {
                "type": "function",
                "function": {
                    "name": "mcp_demo_list",
                    "description": "列出远程项目列表",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            lambda _a: asyncio.sleep(0, result={}),
            deferred=True,
        )
        run = {"runId": "r-q"}

        async def host(method, params=None):
            if method == "workspace.status":
                return {"available": True}
            return {"ok": True}

        register_tool_search(registry, None, run, host)
        res = await registry.call("tool_search", {"query": "workspace_exec python sandbox"})
        self.assertEqual(res["activated"], ["workspace_exec"])
        self.assertEqual(res["totalMatched"], 1)

        # High-confidence cutoff: unrelated multi-word query with only 1 weak word match must not over-activate
        res_empty = await registry.call("tool_search", {"query": "image ocr analyze python"})
        self.assertEqual(res_empty["activated"], [])
        self.assertEqual(res_empty["totalMatched"], 0)


if __name__ == "__main__":
    unittest.main()
