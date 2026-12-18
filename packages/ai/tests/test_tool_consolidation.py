import json
import unittest
from types import SimpleNamespace

from dv_agent.control_tools import handle_ask_user, register_control_tools
from dv_agent.errors import AppError
from dv_agent.react_context import ContextService
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.tool_registry import ToolRegistry, seed_activated_tools
from dv_agent.workspace_tools import _authorize_doc_write, register_workspace_tools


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
        run1 = {"runId": "r1", "tabId": "t1", "plan": {"status": "approved", "approvalSource": "auto", "deliverables": [{"extension": ".docx"}]}, "deliverables": []}
        register_workspace_tools(reg1, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat1, user_text=chat1["messages"][0]["content"])), run1, host, cfg)
        with self.assertRaises(AppError) as err1:
            await reg1.entries["doc_write"][1]({"name": "summary.docx", "content": {"title": "T", "sections": []}})
        self.assertEqual(err1.exception.code, "DOC_WRITE_NOT_AUTHORIZED")

        # 2. User explicitly asks "导出 Excel" without filename -> .xlsx allowed
        reg2 = ToolRegistry()
        chat2 = {"id": "c2", "messages": [{"role": "user", "content": "请帮我导出 Excel 表格"}], "traces": []}
        run2 = {"runId": "r2", "tabId": "t1", "deliverables": [], "messageStartIndex": 1}
        register_workspace_tools(reg2, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat2, user_text=chat2["messages"][0]["content"])), run2, host, cfg)
        ok_res = await reg2.entries["doc_write"][1]({"name": "export.xlsx", "content": {"sheets": [{"name": "S1", "rows": [["a", "b"]]}]}})
        self.assertEqual(ok_res["name"], "export.xlsx")

        # 3. User-confirmed Word deliverable, model attempts PDF -> blocked
        reg3 = ToolRegistry()
        chat3 = {"id": "c3", "messages": [{"role": "user", "content": "导出报告"}], "traces": []}
        run3 = {
            "runId": "r3",
            "tabId": "t1",
            "plan": {"status": "approved", "approvalSource": "user", "deliverables": [{"extension": ".docx"}]},
            "deliverables": [{"id": "d1", "requirement": "PDF 报告", "extension": ".pdf", "required": True}],
        }
        register_workspace_tools(reg3, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat3, user_text=chat3["messages"][0]["content"])), run3, host, cfg)
        with self.assertRaises(AppError) as err3:
            await reg3.entries["doc_write"][1]({"name": "report.pdf", "content": {"title": "T", "sections": []}})
        self.assertEqual(err3.exception.code, "DOC_WRITE_NOT_AUTHORIZED")
        approved = await reg3.entries["doc_write"][1]({"name": "report.docx", "content": {"title": "T", "sections": []}})
        self.assertEqual(approved["name"], "report.docx")

        # 4. Multi-question ask_user response with answers[] authorizes matching format
        reg4 = ToolRegistry()
        ask_payload = {
            "answered": True,
            "cancelled": False,
            "answers": [
                {"id": "indicators", "selectedIds": ["gdp"], "selectedLabels": ["GDP 与经济增长"], "customText": ""},
                {"id": "deliverable", "selectedIds": ["report"], "selectedLabels": ["一份分析报告（Markdown/Word）"], "customText": ""},
            ],
        }
        chat4 = {
            "id": "c4",
            "messages": [
                {"role": "user", "content": "帮我抓取国家统计局数据并分析"},
                {"role": "tool", "tool_call_id": "ask_1", "content": json.dumps(ask_payload, ensure_ascii=False)},
            ],
            "traces": [],
        }
        run4 = {"runId": "r4", "tabId": "t1", "deliverables": []}
        register_workspace_tools(reg4, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat4, user_text=chat4["messages"][0]["content"])), run4, host, cfg)
        with self.assertRaises(AppError):
            await reg4.entries["doc_write"][1]({"name": "report.docx", "content": {"title": "T", "sections": []}})

        async def answer(kind, payload):
            self.assertEqual(kind, "ask_user")
            self.assertIn("DOCX", payload["questions"][1]["options"][0]["description"])
            return {"answers": [{"questionId": "scope", "selectedIds": ["gdp"]}, {"questionId": "delivery", "selectedIds": ["word"]}]}

        with self.assertRaises(AppError) as invalid:
            await handle_ask_user(SimpleNamespace(running=run4, wait_interaction=answer), {
                "question": "Output?", "options": [
                    {"id": "word", "label": "Word", "documentTarget": {"format": "docx", "filename": "report.pdf"}},
                    {"id": "no", "label": "No"},
                ],
            })
        self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        await handle_ask_user(SimpleNamespace(running=run4, wait_interaction=answer), {"questions": [
            {"id": "scope", "question": "Scope?", "options": [{"id": "gdp", "label": "GDP"}, {"id": "other", "label": "Other"}]},
            {"id": "delivery", "question": "Output?", "options": [
                {"id": "word", "label": "Word", "documentTarget": {"format": "docx", "filename": "report.docx"}},
                {"id": "pdf", "label": "PDF", "documentTarget": {"format": "pdf"}},
            ]},
        ]})
        with self.assertRaises(AppError):
            await reg4.entries["doc_write"][1]({"name": "another.docx", "content": {"title": "T", "sections": []}})
        ok_multi = await reg4.entries["doc_write"][1]({"name": "report.docx", "content": {"title": "T", "sections": []}})
        self.assertEqual(ok_multi["name"], "report.docx")

    def test_document_intent_requires_output_and_matches_name(self):
        def check(text, name):
            _authorize_doc_write({}, SimpleNamespace(context=SimpleNamespace(user_text=text)), name, name.rsplit(".", 1)[1])

        for prompt, name in [
            ("请导出 Excel", "auto.xlsx"),
            ("帮我做一个 Excel 表格", "auto.xlsx"),
            ("给我一份 PDF 报告", "report.pdf"),
            ("请生成分析报告.xlsx", "分析报告.xlsx"),
            ("Export as Excel, named Monthly Report.xlsx", "Monthly Report.xlsx"),
            ("读取 input.pdf，导出 Excel", "output.xlsx"),
            ("修改 report.docx", "report.docx"),
            ("生成报告，文件名为 report.xlsx", "report.xlsx"),
            ("生成报告，格式为 PDF", "report.pdf"),
            ("Generate a report in PDF", "report.pdf"),
            ("导出 Excel 为 PDF", "report.pdf"),
            ("导出 `Report (Q4).xlsx`", "Report (Q4).xlsx"),
        ]:
            with self.subTest(prompt=prompt):
                check(prompt, name)
        run = {"plan": {"status": "approved", "approvalSource": "user", "deliverables": [{"extension": ".xlsx"}]}}
        session = SimpleNamespace(context=SimpleNamespace(user_text="导出 report.xlsx"))
        with self.assertRaises(AppError):
            _authorize_doc_write(run, session, "other.xlsx", "xlsx")
        run["confirmedDocumentTargets"] = [{"format": "xlsx", "filename": "other.xlsx"}]
        _authorize_doc_write(run, session, "other.xlsx", "xlsx")

        for prompt, name in [
            ("读取 report.xlsx 并分析", "report.xlsx"),
            ("不要生成 Excel", "auto.xlsx"),
            ("如何导出 Excel", "auto.xlsx"),
            ("生成一份基于 Excel 的报告", "auto.xlsx"),
            ("生成一份报告参考 Excel 数据", "auto.xlsx"),
            ("Generate a report showing Excel data", "auto.xlsx"),
            ("请导出 report.xlsx", "other.xlsx"),
            ("导出 Excel，命名为 report.xlsx", "other.xlsx"),
            ("导出 Excel", "report.pdf"),
            ("导出 Excel 为 PDF", "report.xlsx"),
            ("生成 word_count.csv", "report.docx"),
            ("读取 input.pdf，导出 Excel", "input.pdf"),
        ]:
            with self.subTest(prompt=prompt), self.assertRaises(AppError):
                check(prompt, name)

    async def test_doc_write_pdf_and_docx_support_tables_and_images(self):
        import base64
        import tempfile
        from pathlib import Path
        from dv_agent.doc_tools import read_document

        png_1x1 = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        written: dict[str, bytes] = {}

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "chart.png"
            img_path.write_bytes(png_1x1)

            async def host(method, args=None, **_kwargs):
                if method == "doc.resolve" and args.get("artifactName") == "chart.png":
                    return {"path": str(img_path)}
                if method == "artifact.write":
                    written[args["name"]] = base64.b64decode(args["content"])
                    return {"id": "d1", "name": args["name"], "sizeBytes": len(written[args["name"]]), "previewUrl": "artifact://chat/c/" + args["name"]}
                if method == "artifact.list":
                    return {"items": []}
                return {}

            async def noop(*_, **__):
                pass

            cfg = SimpleNamespace(settings={"skills": []})
            reg = ToolRegistry()
            chat = {"id": "c_img", "messages": [{"role": "user", "content": "请导出 PDF 和 Word 报告"}], "traces": []}
            run = {"runId": "r_img", "tabId": "t1", "deliverables": []}
            register_workspace_tools(reg, SimpleNamespace(host=host, config=cfg, checkpoint=noop, context=SimpleNamespace(chat=chat, user_text=chat["messages"][0]["content"])), run, host, cfg)

            spec = {
                "title": "季度 GDP 分析",
                "sections": [{
                    "heading": "核心指标",
                    "paragraphs": ["2026Q3 GDP 稳中回升。"],
                    "images": [{"artifact": "chart.png", "caption": "图1 季度走势", "widthInches": 4.0}],
                    "table": [["季度", "同比(%)"], ["2026Q3", "4.5"]],
                }],
            }
            await reg.entries["doc_write"][1]({"name": "report.pdf", "content": spec})
            await reg.entries["doc_write"][1]({"name": "report.docx", "content": spec})

            pdf_path = Path(tmp) / "report.pdf"
            docx_path = Path(tmp) / "report.docx"
            pdf_path.write_bytes(written["report.pdf"])
            docx_path.write_bytes(written["report.docx"])

            self.assertIn(b"/Subtype /Image", written["report.pdf"])
            pdf_read = read_document(str(pdf_path))
            self.assertIn("2026Q3", pdf_read["pages"][0]["text"])

            import docx as python_docx
            doc_obj = python_docx.Document(str(docx_path))
            self.assertEqual(len(doc_obj.inline_shapes), 1)
            self.assertEqual(len(doc_obj.tables), 1)
