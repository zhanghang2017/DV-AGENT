import json
import os
import tempfile
import unittest

import test_modes as fixtures
from dv_agent.doc_tools import read_document, write_document_bytes
from dv_agent.tool_policy import builtin_classification


class Phase3ToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_tool_classifications(self):
        self.assertEqual(builtin_classification("artifact_read"), "readonly")
        self.assertEqual(builtin_classification("artifact_list"), "readonly")
        self.assertEqual(builtin_classification("doc_read"), "readonly")
        self.assertEqual(builtin_classification("artifact_write"), "side_effect")
        self.assertEqual(builtin_classification("doc_write"), "side_effect")
        self.assertEqual(builtin_classification("workspace_exec"), "side_effect")

    def test_document_roundtrip_docx_xlsx_pptx_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            docx_path = os.path.join(tmp, "report.docx")
            with open(docx_path, "wb") as f:
                f.write(write_document_bytes("docx", {
                    "title": "大屏调研报告",
                    "sections": [{"heading": "摘要", "paragraphs": ["第一段结论"], "table": [["指标", "数值"], ["转化率", "92%"]]}],
                }))
            docx_data = read_document(docx_path)
            self.assertEqual(docx_data["format"], "docx")
            self.assertIn("大屏调研报告", docx_data["paragraphs"])
            self.assertEqual(docx_data["tables"][0][1], ["转化率", "92%"])

            xlsx_path = os.path.join(tmp, "metrics.xlsx")
            with open(xlsx_path, "wb") as f:
                f.write(write_document_bytes("xlsx", {
                    "sheets": [{"name": "KPI", "rows": [["区域", "GMV"], ["华东", 1200]]}],
                }))
            xlsx_data = read_document(xlsx_path, sheet="KPI")
            self.assertEqual(xlsx_data["format"], "xlsx")
            self.assertEqual(xlsx_data["rows"][1], ["华东", "1200"])

            pptx_path = os.path.join(tmp, "deck.pptx")
            with open(pptx_path, "wb") as f:
                f.write(write_document_bytes("pptx", {
                    "slides": [{"title": "季度复盘", "bullets": ["目标达成 105%"], "notes": "备注信息"}],
                }))
            pptx_data = read_document(pptx_path)
            self.assertEqual(pptx_data["format"], "pptx")
            self.assertEqual(pptx_data["slides"][0]["title"], "季度复盘")
            self.assertEqual(pptx_data["slides"][0]["notes"], "备注信息")

            pdf_path = os.path.join(tmp, "brief.pdf")
            with open(pdf_path, "wb") as f:
                f.write(write_document_bytes("pdf", {
                    "title": "Brief Report",
                    "paragraphs": ["PDF line one."],
                }))
            pdf_data = read_document(pdf_path)
            self.assertEqual(pdf_data["format"], "pdf")
            self.assertEqual(pdf_data["totalPages"], 1)
            self.assertIn("Brief Report", pdf_data["pages"][0]["text"])

    async def test_craft_artifact_write_registers_run_artifacts_and_ask_excludes_side_effects(self):
        async def host_override(method, args):
            if method == "artifact.write":
                return {
                    "id": "a1",
                    "name": args["name"],
                    "path": "C:/tmp/" + args["name"],
                    "previewUrl": "artifact://chat/" + ("0" * 64) + "/" + args["name"],
                    "mimeType": "text/html; charset=utf-8",
                    "sizeBytes": len(args["content"]),
                    "updatedAt": 1234,
                }
            if method == "artifact.list":
                return [{
                    "id": "a1",
                    "name": "dashboard.html",
                    "path": "C:/tmp/dashboard.html",
                    "previewUrl": "artifact://chat/" + ("0" * 64) + "/dashboard.html",
                    "mimeType": "text/html; charset=utf-8",
                    "sizeBytes": 11,
                    "updatedAt": 1234,
                }]
            return None

        async def ask_handler(_turn, _messages, _tools):
            return {"content": "ok", "tool_calls": []}

        ask_model = fixtures.FakeModel(ask_handler)
        rt_ask = fixtures.ModeTests()._make_runtime(ask_model, host_override=host_override)
        res_ask = await rt_ask.start({
            "run": {"runId": "r-p3-ask", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "hi"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        await rt_ask.runs[res_ask["runId"]].task
        self.assertIn("artifact_read", ask_model.seen_tools[0])
        self.assertIn("doc_read", ask_model.seen_tools[0])
        self.assertNotIn("artifact_write", ask_model.seen_tools[0])
        self.assertNotIn("doc_write", ask_model.seen_tools[0])
        self.assertNotIn("workspace_exec", ask_model.seen_tools[0])

        async def craft_handler(turn, _messages, _tools):
            if turn == 0:
                return fixtures.tool_call("w1", "artifact_write", {"name": "dashboard.html", "content": "<h1>Hi</h1>"})
            if turn == 1:
                return fixtures.tool_call("c_done", "completion_submit", {"status": "completed", "summary": "已生成大屏页面", "references": ["w1"]})
            return {"content": "已生成大屏页面", "tool_calls": []}

        craft_model = fixtures.FakeModel(craft_handler)
        rt_craft = fixtures.ModeTests()._make_runtime(craft_model, host_override=host_override)
        res_craft = await rt_craft.start({
            "run": {"runId": "r-p3-craft", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "生成大屏"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
            "config": {"skills": [], "mcp": []},
        })
        session = rt_craft.runs[res_craft["runId"]]
        await session.task
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(len(session.running.get("artifacts") or []), 1)
        self.assertEqual(session.running["artifacts"][0]["name"], "dashboard.html")
