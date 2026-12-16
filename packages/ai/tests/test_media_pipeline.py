import asyncio
import unittest
from types import SimpleNamespace

from dv_agent.context import ExecutionConfig
from dv_agent.media import RunMediaBuffer, ensure_media_buffer, extract_tool_images
from dv_agent.runtime import RunSession, TaskRuntime


def _img_result(data: str, *, meta_id: str | None = None):
    res = {"content": [{"type": "text", "text": "ok"}, {"type": "image", "data": data, "mimeType": "image/png"}]}
    if meta_id:
        res["meta"] = {"id": meta_id}
    return res


class TestMediaPipeline(unittest.IsolatedAsyncioTestCase):
    def test_explicit_image_count_and_reference_declaration(self):
        for attached in (1, 8):
            buf = RunMediaBuffer()
            source = {**_img_result("YQ=="), "_attachedImages": attached, "isReference": False}
            detail = buf.ingest_tool_result_details("mcp_figma", "c", source, 1)
            self.assertEqual(detail.new_image_count, 1)
            self.assertEqual(detail.cleaned_result["_attachedImages"], 1)
            self.assertNotIn("referenceId", detail.cleaned_result)
            self.assertIn("c", buf.transient_images)
        detail = buf.ingest_tool_result_details("mcp_figma", "empty", {"_attachedImages": 1}, 2)
        self.assertEqual(detail.new_image_count, 0)
        self.assertNotIn("empty", buf.transient_images)
        result = buf.ingest_tool_result("readImage", "ref", {**_img_result("Yg=="), "isReference": True}, 3)
        self.assertEqual(result["referenceId"], "ref")
        result = buf.ingest_tool_result("browser_screenshot", "shot", {**_img_result("Yw=="), "isReference": True}, 3)
        self.assertNotIn("referenceId", result)

    def test_same_round_multi_image_and_multi_reference_preservation(self):
        buf = RunMediaBuffer()
        buf.ingest_direct_attachments([_img_result("ZGlyZWN0", meta_id="att_1")])

        # Single tool result with two images
        multi = {
            "content": [
                {"type": "image", "data": "aW1nMQ==", "mimeType": "image/png"},
                {"type": "image", "data": "aW1nMg==", "mimeType": "image/png"},
            ]
        }
        cleaned = buf.ingest_tool_result("browser_screenshot", "call_1", multi, round_idx=1)
        self.assertEqual(cleaned["_attachedImages"], 2)
        self.assertIn("browser_screenshot:latest", buf.image_store)
        self.assertIn("browser_screenshot:latest:1", buf.image_store)

        # Two MCP reference images in round 1 must both survive in round 1
        r1 = buf.ingest_tool_result("mcp_figma_read", "call_ref_1", _img_result("cmVmMQ=="), round_idx=1)
        r2 = buf.ingest_tool_result("mcp_figma_read", "call_ref_2", _img_result("cmVmMg=="), round_idx=1)
        self.assertEqual(r1["referenceId"], "call_ref_1")
        self.assertEqual(r1["referenceVersion"], "call_ref_1:r1")
        self.assertEqual(r2["referenceId"], "call_ref_2")
        self.assertIn("active_reference:call_ref_1", buf.transient_images)
        self.assertIn("active_reference:call_ref_2", buf.transient_images)

        msg1 = buf.build_visual_context_message()
        texts1 = [p["text"] for p in msg1["content"] if p["type"] == "text"]
        self.assertTrue(any("[用户初始附件] 图片 ID: att_1" in t for t in texts1))
        self.assertTrue(any("[本轮工具新产出图像] 图片 ID: active_reference:call_ref_1" in t for t in texts1))
        self.assertTrue(any("[本轮工具新产出图像] 图片 ID: active_reference:call_ref_2" in t for t in texts1))
        self.assertFalse(any(v["is_new"] for v in buf.transient_images.values()))

        # Round 2 reference evicts round 1 active_references
        buf.ingest_tool_result("mcp_figma_read", "call_ref_3", _img_result("cmVmMw=="), round_idx=2)
        self.assertNotIn("active_reference:call_ref_1", buf.transient_images)
        self.assertNotIn("active_reference:call_ref_2", buf.transient_images)
        self.assertIn("active_reference:call_ref_3", buf.transient_images)

        msg2 = buf.build_visual_context_message()
        texts2 = [p["text"] for p in msg2["content"] if p["type"] == "text"]
        self.assertTrue(any("[历史视觉上下文缓存 - 非本轮新输入] 图片 ID: browser_screenshot:latest" in t for t in texts2))
        self.assertTrue(any("[本轮工具新产出图像] 图片 ID: active_reference:call_ref_3" in t for t in texts2))

    def test_eviction_exempts_current_round_and_active_reference_and_isolates_sessions(self):
        async def noop(*_a, **_kw):
            return None

        cfg = ExecutionConfig({}, "")
        rt = TaskRuntime(cfg, model=SimpleNamespace(), host=noop, event=noop, changed=noop, mcp=SimpleNamespace(tools=lambda: []), browser_tools=[])
        s1 = RunSession(rt, {"runId": "r1"})
        s2 = RunSession(rt, {"runId": "r2"})
        for i in range(8):
            s1.media.ingest_tool_result("readImage", f"c_{i}", _img_result("YQ==", meta_id=f"img_{i}"), round_idx=i)
        self.assertLessEqual(len(s1.media.transient_images), 6)
        self.assertEqual(len(s2.media.transient_images), 0)
        self.assertEqual(len(s2.image_store), 0)

        stub = SimpleNamespace(image_store={"pre": {"b64": "x", "version": "v0", "tool": "t"}})
        buf = ensure_media_buffer(stub)
        self.assertIs(buf.image_store, stub.image_store)
        self.assertIs(ensure_media_buffer(stub), buf)

    async def test_execute_clears_media_on_success_failure_and_cancel_even_if_checkpoint_fails(self):
        for mode in ("success", "error", "cancel"):
            async def host(method, payload=None, timeout=0):
                return {}

            async def noop(*_a, **_kw):
                return None

            cfg = ExecutionConfig({}, "")
            rt = TaskRuntime(cfg, model=SimpleNamespace(), host=host, event=noop, changed=noop, mcp=SimpleNamespace(tools=lambda: []), browser_tools=[])

            class FakeExecutor:
                async def execute(self, context):
                    session.media.ingest_tool_result("mcp_figma", "ref_1", _img_result("YWJj"), round_idx=1)
                    if mode == "error":
                        raise RuntimeError("boom")
                    if mode == "cancel":
                        raise asyncio.CancelledError()
                    context.run["executionOutcome"] = "completed"

            rt.executors["agent"] = FakeExecutor()
            run = {"runId": f"run_{mode}", "kind": "agent", "chatId": "c1", "status": "running", "timing": {}}
            chat = {"id": "c1", "messages": []}
            session = RunSession(rt, run)

            async def failing_checkpoint():
                raise RuntimeError("checkpoint broken")

            session.checkpoint = failing_checkpoint
            from dv_agent.runtime import RunContext
            session.context = RunContext(run=run, chat=chat, model={}, key="", tools=rt.make_tools(run, session), runtime=session)
            rt.runs[run["runId"]] = session

            await rt._execute(session)
            self.assertTrue(any("checkpoint:" in err for err in session.finalize_errors))

            self.assertEqual(session.media.image_store, {})
            self.assertEqual(session.media.transient_images, {})
            self.assertEqual(session.media.direct_images, {})


if __name__ == "__main__":
    unittest.main()
