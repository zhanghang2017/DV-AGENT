import json
import unittest
from types import SimpleNamespace

from dv_agent.control_tools import register_control_tools
from dv_agent.errors import AppError
from dv_agent.react_context import ContextService
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.tool_registry import ToolRegistry, seed_activated_tools
from dv_agent.workspace_tools import register_workspace_tools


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
                        {"id": "c1", "type": "function", "function": {"name": "browser_hover", "arguments": '{"ref":"b1"}'}},
                        {"id": "c2", "type": "function", "function": {"name": "browser_open", "arguments": '{"url":"https://example.com","activate":true}'}},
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

        self.assertEqual([t["name"] for t in chat["traces"]], ["browser_hover", "browser_open", "task_state_read"])
        self.assertEqual([c[1]["name"] for c in host_calls], ["browser_hover", "browser_open"])
        read_msg = next(m for m in chat["messages"] if m.get("tool_call_id") == "c3")
        self.assertEqual(json.loads(read_msg["content"])["current"]["goal"], "g1")

    def test_deferred_list_tools_are_run_scoped_not_seeded_from_history(self):
        registry = ToolRegistry()
        for n in ("browser_tabs", "artifact_list", "browser_drag"):
            registry.register({"type": "function", "function": {"name": n}}, lambda _: None)
        run = {"runId": "r-new", "activatedTools": []}
        chat = {
            "traces": [
                {"name": "browser_tabs", "invocationStatus": "succeeded", "reportedError": False},
                {"name": "artifact_list", "invocationStatus": "succeeded", "reportedError": False},
                {"name": "browser_drag", "invocationStatus": "succeeded", "reportedError": False},
            ]
        }
        seeded = seed_activated_tools(run, chat, registry)
        self.assertIn("browser_drag", seeded)
        self.assertNotIn("browser_tabs", seeded)
        self.assertNotIn("artifact_list", seeded)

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
            ledger=SimpleNamespace(limits={}, active_ms=lambda: 0, estimate_with_anchor=lambda m: 100, reset_token_anchor=lambda: None, watermark_notified=False, post_artifact_request_base=None, check_budget_watermark=lambda: None),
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

    async def test_doc_write_authorization_distinguishes_auto_vs_user_and_format(self):
        async def host(method, args=None, **_kwargs):
            if method == "artifact.write":
                return {"id": "d1", "name": args["name"], "sizeBytes": 100, "previewUrl": "artifact://chat/c/" + args["name"]}
            if method == "artifact.list":
                return {"items": []}
            return {}

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"skills": []})

        # 1. Auto-approved plan without explicit format -> blocked
        reg1 = ToolRegistry()
        chat1 = {"id": "c1", "messages": [{"role": "user", "content": "帮我整理一份总结"}], "traces": []}
        run1 = {"runId": "r1", "tabId": "t1", "plan": {"status": "approved", "approvalSource": "auto"}, "deliverables": []}
        register_workspace_tools(reg1, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat1)), run1, host, cfg)
        with self.assertRaises(AppError) as err1:
            await reg1.entries["doc_write"][1]({"name": "summary.docx", "content": {"title": "T", "sections": []}})
        self.assertEqual(err1.exception.code, "DOC_WRITE_NOT_AUTHORIZED")

        # 2. User explicitly asks "导出 Excel" without filename -> .xlsx allowed
        reg2 = ToolRegistry()
        chat2 = {"id": "c2", "messages": [{"role": "user", "content": "请帮我导出 Excel 表格"}], "traces": []}
        run2 = {"runId": "r2", "tabId": "t1", "deliverables": []}
        register_workspace_tools(reg2, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat2)), run2, host, cfg)
        ok_res = await reg2.entries["doc_write"][1]({"name": "export.xlsx", "content": {"sheets": [{"name": "S1", "rows": [["a", "b"]]}]}})
        self.assertEqual(ok_res["name"], "export.xlsx")

        # 3. User-confirmed Word deliverable, model attempts PDF -> blocked
        reg3 = ToolRegistry()
        chat3 = {"id": "c3", "messages": [{"role": "user", "content": "导出报告"}], "traces": []}
        run3 = {
            "runId": "r3",
            "tabId": "t1",
            "plan": {"status": "approved", "approvalSource": "user"},
            "deliverables": [{"id": "d1", "requirement": "Word 报告", "extension": ".docx", "required": True}],
        }
        register_workspace_tools(reg3, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat3)), run3, host, cfg)
        with self.assertRaises(AppError) as err3:
            await reg3.entries["doc_write"][1]({"name": "report.pdf", "content": {"title": "T", "sections": []}})
        self.assertEqual(err3.exception.code, "DOC_WRITE_NOT_AUTHORIZED")
