import json
import unittest
from types import SimpleNamespace

from dv_agent.control_tools import handle_ask_user, register_control_tools
from dv_agent.errors import AppError
from dv_agent.react_context import ContextService
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.tool_registry import ToolRegistry, seed_activated_tools
from dv_agent.workspace_tools import _requested_file_targets, register_workspace_tools


class ToolConsolidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_alias_dispatch_enforces_canonical_checks_and_preserves_trace(self):
        registry = ToolRegistry()

        async def noop_mouse(_):
            return {"ok": True}

        async def noop_nav(_):
            return {"ok": True}

        registry.register({"type": "function", "function": {"name": "browser_mouse"}}, noop_mouse, classification="side_effect")
        registry.register({"type": "function", "function": {"name": "browser_navigate"}}, noop_nav, classification="navigation")

        host_calls = []

        async def host(method, args=None, **_kwargs):
            host_calls.append((method, args))
            if method == "browser.run" and args["name"] == "browser_hover":
                return {"result": {"hovered": args["args"]["ref"], "x": 10, "y": 20}}
            if method == "browser.run" and args["name"] == "browser_open":
                return {"result": {"tabId": "t-new", "url": args["args"]["url"], "title": "New", "active": True}}
            return {}

        turns = 0

        async def complete(config, key, messages, tools, delta):
            nonlocal turns
            turns += 1
            if turns == 1:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c3", "type": "function", "function": {"name": "task_state_read", "arguments": "{}"}},
                    ],
                }
            return {"role": "assistant", "content": "done"}

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"skills": []})
        rt = SimpleNamespace(config=cfg, model=SimpleNamespace(complete=complete), checkpoint=noop, event=noop, host=host)
        run = {"runId": "r1", "tabId": "t1", "taskState": {"goal": "g1", "currentStep": "s1", "completed": [], "pending": [], "blockers": [], "references": []}}
        chat = {"id": "c1", "messages": [{"role": "user", "content": "run skill"}], "traces": []}
        register_control_tools(registry, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat)), run)

        await AgentExecutor().execute(RunContext(run, chat, {}, "sys", registry, rt))

        self.assertEqual([t["name"] for t in chat["traces"]], ["task_state_read"])
        read_msg = next(m for m in chat["messages"] if m.get("tool_call_id") == "c3")
        self.assertEqual(json.loads(read_msg["content"])["current"]["goal"], "g1")

    def test_deferred_list_tools_are_run_scoped_not_seeded_from_history(self):
        registry = ToolRegistry()
        for n in ("browser_tabs", "artifact_list", "browser_console_messages", "browser_drag"):
            registry.register({"type": "function", "function": {"name": n}}, lambda _: None)
        run = {"runId": "r-new", "activatedTools": []}
        chat = {
            "traces": [
                {"name": "browser_tabs", "invocationStatus": "succeeded", "reportedError": False},
                {"name": "artifact_list", "invocationStatus": "succeeded", "reportedError": False},
                {"name": "browser_console_messages", "invocationStatus": "succeeded", "reportedError": False},
                {"name": "browser_drag", "invocationStatus": "succeeded", "reportedError": False},
            ]
        }
        seeded = seed_activated_tools(run, chat, registry)
        self.assertIn("browser_console_messages", seeded)
        self.assertNotIn("browser_drag", seeded)
        self.assertNotIn("browser_tabs", seeded)
        self.assertNotIn("artifact_list", seeded)

    def test_discovered_tools_are_not_promoted_into_activated_tools(self):
        registry = ToolRegistry()
        registry.register({"type": "function", "function": {"name": "mcp_demo_0"}}, lambda _: None, deferred=True)
        run = {"runId": "r-disc", "activatedTools": [], "discoveredTools": ["mcp_demo_0"]}
        chat = {
            "traces": [
                {"name": "mcp_demo_0", "invocationStatus": "succeeded", "reportedError": False},
            ]
        }
        seeded = seed_activated_tools(run, chat, registry)
        self.assertEqual(seeded, [])

    async def test_artifact_index_lazy_and_tolerant_of_list_failure(self):
        registry = ToolRegistry()
        list_calls = 0

        async def host(method, args=None, **_kwargs):
            nonlocal list_calls
            if method == "artifact.list":
                list_calls += 1
                raise RuntimeError("list temporarily unavailable")
            if method == "artifact.write":
                return {"id": "a1", "name": args["name"], "sizeBytes": len(args["content"]), "previewUrl": "artifact://chat/c/a.txt"}
            return {}

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"skills": []})
        run = {"runId": "r-idx", "tabId": "t1"}
        chat = {"id": "c-idx", "messages": [{"role": "user", "content": "hi"}], "traces": []}
        session = SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat))
        register_workspace_tools(registry, session, run, host, cfg)

        # Unrelated turn should NOT trigger artifact.list
        ctx = await ContextService().prepare_step(
            context=SimpleNamespace(model={"maxContextTokens": 32000}, key="k", tools=registry),
            rt=SimpleNamespace(config=cfg, host=host, checkpoint=noop, browser_state=None),
            run=run,
            chat=chat,
            ledger=SimpleNamespace(limits={}, active_ms=lambda: 0, estimate_with_anchor=lambda m: 100, reset_token_anchor=lambda: None, watermark_notified=False, post_artifact_request_base=None),
            summary_model=None,
            media=SimpleNamespace(inject_into_messages=lambda m, **_: m, build_visual_context_message=lambda: None),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason="",
            total_tool_rounds=0,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
        )
        self.assertEqual(list_calls, 0)
        self.assertTrue(ctx.tools)

        # Writing artifact still succeeds even when artifact.list fails during index refresh
        write_res = await registry.entries["artifact_write"][1]({"name": "note.txt", "content": "hello"})
        self.assertTrue(write_res["verifiedWrite"])
        self.assertGreaterEqual(list_calls, 1)

    def test_requested_file_targets_matches_office_pdf_and_html(self):
        for prompt, expected_fmt, expected_name in [
            ("请导出 Excel", "xlsx", None),
            ("帮我做一个 Excel 表格", "xlsx", None),
            ("给我一份 PDF 报告", "pdf", None),
            ("请生成分析报告.xlsx", "xlsx", "分析报告.xlsx"),
            ("Export as Excel, named Monthly Report.xlsx", "xlsx", "Monthly Report.xlsx"),
            ("读取 input.pdf，导出 Excel", "xlsx", None),
            ("生成报告，文件名为 report.xlsx", "xlsx", "report.xlsx"),
            ("生成报告，格式为 PDF", "pdf", None),
            ("Generate a report in PDF", "pdf", None),
            ("写一个 HTML 页面", "html", None),
            ("生成一个网页报告，命名为 dashboard.html", "html", "dashboard.html"),
        ]:
            with self.subTest(prompt=prompt):
                targets = _requested_file_targets(prompt)
                self.assertTrue(any(t["format"] == expected_fmt for t in targets), f"{prompt} -> {targets}")
                if expected_name:
                    self.assertTrue(any(t.get("filename") == expected_name for t in targets), f"{prompt} -> {targets}")

        for prompt in [
            "读取 report.xlsx 并分析",
            "不要生成 Excel",
            "如何导出 Excel",
            "生成一份基于 Excel 的报告",
            "生成一份报告参考 Excel 数据",
            "Generate a report showing Excel data",
        ]:
            with self.subTest(prompt=prompt):
                self.assertEqual(_requested_file_targets(prompt), [])

    async def test_doc_write_removed_and_artifact_append_and_entry_script_work(self):
        host_calls = []

        async def host(method, args=None, **_kwargs):
            host_calls.append((method, args))
            if method == "artifact.write":
                return {"id": "a1", "name": args["name"], "sizeBytes": len(args["content"]), "previewUrl": "artifact://chat/c/" + args["name"]}
            if method == "artifact.list":
                return {"items": []}
            if method == "workspace.exec":
                return {"ok": True, "exitCode": 0, "artifacts": []}
            return {}

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"skills": []})
        reg = ToolRegistry()
        chat = {"id": "c_new", "messages": [{"role": "user", "content": "生成 HTML 报告"}], "traces": []}
        run = {"runId": "r_new", "tabId": "t1", "deliverables": []}
        register_workspace_tools(reg, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat, user_text="生成 HTML 报告")), run, host, cfg)

        self.assertNotIn("doc_write", reg.entries)

        await reg.entries["artifact_write"][1]({"name": "report.html", "content": "<h1>Hi</h1>", "append": True})
        write_call = next(c for c in host_calls if c[0] == "artifact.write")
        self.assertTrue(write_call[1]["append"])

        await reg.entries["workspace_exec"][1]({"entryScript": ".scratch/build.py", "outputs": ["report.docx"]})
        exec_call = next(c for c in host_calls if c[0] == "workspace.exec")
        self.assertEqual(exec_call[1]["entryScript"], ".scratch/build.py")

        with self.assertRaises(AppError):
            await reg.entries["workspace_exec"][1]({"code": "print(1)", "entryScript": ".scratch/build.py"})

    def test_completion_submit_is_retired_from_plan_control_tools(self):
        from dv_agent.plan_control_tools import register_plan_control_tools

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"skills": []})
        reg = ToolRegistry()
        chat = {"id": "c_done", "messages": [{"role": "user", "content": "生成报告"}], "traces": []}
        run = {"runId": "r_done", "tabId": "t1", "todos": []}
        session = SimpleNamespace(host=noop, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat))
        register_plan_control_tools(reg, session, run)
        self.assertNotIn("completion_submit", reg.entries)
