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
        shot_id = cleaned["imageId"]
        self.assertIn(shot_id, buf.image_store)
        self.assertIn(f"{shot_id}:1", buf.image_store)
        self.assertEqual(buf.slot_to_resource.get("browser_screenshot:latest"), shot_id)

        # Two explicit reference images in round 1 must both survive in round 1
        r1 = buf.ingest_tool_result("mcp_figma_read", "call_ref_1", {**_img_result("cmVmMQ=="), "isReference": True}, round_idx=1)
        r2 = buf.ingest_tool_result("mcp_figma_read", "call_ref_2", {**_img_result("cmVmMg=="), "isReference": True}, round_idx=1)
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

        # Round 2 reference evicts round 1 active_references from context slots while keeping resources in image_store
        buf.ingest_tool_result("mcp_figma_read", "call_ref_3", {**_img_result("cmVmMw=="), "isReference": True}, round_idx=2)
        self.assertNotIn("active_reference:call_ref_1", buf.transient_images)
        self.assertNotIn("active_reference:call_ref_2", buf.transient_images)
        self.assertIn("active_reference:call_ref_3", buf.transient_images)
        self.assertIn("call_ref_1", buf.image_store)
        self.assertIn("call_ref_2", buf.image_store)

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
        self.assertLessEqual(len(s1.media.transient_images), 4)
        self.assertEqual(len(s2.media.transient_images), 0)
        self.assertEqual(len(s2.image_store), 0)

    def test_same_round_screenshot_protection_inspected_dedup_and_compaction_prune(self):
        buf = RunMediaBuffer()
        shot = {**_img_result("c2hvdDE="), "attachmentId": "att-shot-1"}
        buf.ingest_tool_result("browser_screenshot", "c_shot", shot, round_idx=5)

        # Same-round mutating tool preserves unseen screenshot with stale_after_capture note
        buf.invalidate_latest_screenshot(round_idx=5)
        self.assertIn("browser_screenshot:latest", buf.transient_images)
        self.assertTrue(buf.transient_images["browser_screenshot:latest"].get("stale_after_capture"))
        msg = buf.build_visual_context_message()
        texts = [p["text"] for p in msg["content"] if p["type"] == "text"]
        self.assertTrue(any("同轮后续操作可能已变更页面" in t for t in texts))

        # After model has seen it (is_new=False), next invalidation removes it
        buf.invalidate_latest_screenshot(round_idx=6)
        self.assertNotIn("browser_screenshot:latest", buf.transient_images)

        # Inspecting past screenshots via readImage reuses a single dedicated slot
        shot2 = {**_img_result("c2hvdDI="), "attachmentId": "att-shot-2"}
        buf.ingest_tool_result("browser_screenshot", "c_shot2", shot2, round_idx=7)
        buf.ingest_tool_result("readImage", "c_r1", _img_result("c2hvdDE=", meta_id="att-shot-1"), round_idx=8)
        buf.ingest_tool_result("readImage", "c_r2", _img_result("c2hvdDI=", meta_id="att-shot-2"), round_idx=9)
        self.assertIn("browser_screenshot:inspected", buf.transient_images)
        self.assertNotIn("att-shot-1", buf.transient_images)
        self.assertNotIn("att-shot-2", buf.transient_images)

        # Compaction prune keeps active reference and latest screenshot, drops old inspected/readImage entries
        buf.ingest_tool_result("mcp_figma", "c_ref", {**_img_result("cmVm"), "isReference": True}, round_idx=9)
        buf.ingest_tool_result("readImage", "c_other", _img_result("b3RoZXI=", meta_id="file-1"), round_idx=9)
        buf.prune_for_compaction()
        self.assertIn("active_reference:c_ref", buf.transient_images)
        self.assertIn("browser_screenshot:latest", buf.transient_images)
        self.assertNotIn("browser_screenshot:inspected", buf.transient_images)
        self.assertNotIn("file-1", buf.transient_images)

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


    def test_visual_context_labels_include_filename_and_dedup_by_content_hash(self):
        buf = RunMediaBuffer()
        img1 = {
            "meta": {"id": "uuid-1", "name": "figma-bg.png", "width": 1920, "height": 1080},
            "content": [{"type": "image", "data": "SAME_IMAGE_DATA_AAA", "mimeType": "image/png"}],
        }
        img2 = {
            "meta": {"id": "uuid-2", "name": "figma-center.png", "width": 920, "height": 690},
            "content": [{"type": "image", "data": "OTHER_IMAGE_DATA_BBB", "mimeType": "image/png"}],
        }
        img1_repeat = {
            "meta": {"id": "uuid-3-new-random", "name": "figma-bg.png", "width": 1920, "height": 1080},
            "content": [{"type": "image", "data": "SAME_IMAGE_DATA_AAA", "mimeType": "image/png"}],
        }
        buf.ingest_tool_result("readImage", "c1", img1, round_idx=1)
        buf.ingest_tool_result("readImage", "c2", img2, round_idx=2)
        buf.ingest_tool_result("readImage", "c3", img1_repeat, round_idx=3)

        # Same content hash replaces previous slot in-place rather than occupying two slots
        self.assertEqual(len(buf.transient_images), 2)
        self.assertNotIn("uuid-1", buf.transient_images)
        self.assertIn("uuid-2", buf.transient_images)
        self.assertIn("uuid-3-new-random", buf.transient_images)

        msg = buf.build_visual_context_message()
        texts = [p["text"] for p in msg["content"] if p.get("type") == "text"]
        joined = "\n".join(texts)
        self.assertIn("figma-bg.png (1920x1080)", joined)
        self.assertIn("figma-center.png (920x690)", joined)

    def test_file_read_of_screenshot_coalesces_and_invalidates_with_live_viewport(self):
        buf = RunMediaBuffer()
        shot1 = {
            **_img_result("c2hvdDE="),
            "attachmentId": "att-shot-1",
            "path": r"D:\project15\DV-AGENT\data\screenshots\2026-12-18T10-30-00Z-shot1.png",
        }
        buf.ingest_tool_result("browser_screenshot", "c_s1", shot1, round_idx=1)
        buf.build_visual_context_message()  # mark seen

        # Reading the same screenshot via file path (new random meta.id) must coalesce into inspected slot
        file_read = {
            "meta": {
                "id": "random-file-meta-id",
                "name": "2026-12-18T10-30-00Z-shot1.png",
                "path": r"D:\project15\DV-AGENT\data\screenshots\2026-12-18T10-30-00Z-shot1.png",
            },
            "content": [{"type": "image", "data": "c2hvdDE=", "mimeType": "image/png"}],
        }
        buf.ingest_tool_result("readImage", "c_r1", file_read, round_idx=2)
        self.assertIn("browser_screenshot:inspected", buf.transient_images)
        self.assertNotIn("random-file-meta-id", buf.transient_images)
        buf.build_visual_context_message()

        # Page mutation invalidates both latest and inspected slots
        buf.invalidate_latest_screenshot(round_idx=3)
        self.assertNotIn("browser_screenshot:latest", buf.transient_images)
        self.assertNotIn("browser_screenshot:inspected", buf.transient_images)

        # A fresh screenshot supersedes any existing inspected screenshot
        buf.ingest_tool_result("readImage", "c_r2", file_read, round_idx=4)
        self.assertIn("browser_screenshot:inspected", buf.transient_images)
        shot2 = {
            **_img_result("c2hvdDI="),
            "attachmentId": "att-shot-2",
            "path": r"D:\project15\DV-AGENT\data\screenshots\2026-12-18T10-35-00Z-shot2.png",
        }
        buf.ingest_tool_result("browser_screenshot", "c_s2", shot2, round_idx=5)
        self.assertIn("browser_screenshot:latest", buf.transient_images)
        self.assertNotIn("browser_screenshot:inspected", buf.transient_images)

    def test_multi_tab_screenshots_are_isolated_and_lru_capped_at_two_tabs(self):
        buf = RunMediaBuffer()
        shot_a = {
            **_img_result("dGFiQQ=="),
            "tabId": "tab-ref",
            "attachmentId": "att-ref",
            "path": "/tmp/screenshots/ref.png",
        }
        shot_b = {
            **_img_result("dGFiQg=="),
            "tabId": "tab-work",
            "attachmentId": "att-work",
            "path": "/tmp/screenshots/work.png",
        }
        buf.ingest_tool_result("browser_screenshot", "c_a", shot_a, round_idx=1)
        buf.ingest_tool_result("browser_screenshot", "c_b", shot_b, round_idx=2)
        buf.build_visual_context_message()  # mark seen

        self.assertIn("browser_screenshot:tab:tab-ref", buf.transient_images)
        self.assertIn("browser_screenshot:tab:tab-work", buf.transient_images)

        # Mutating tab-work only invalidates tab-work; tab-ref remains intact
        buf.invalidate_latest_screenshot(round_idx=3, tab_id="tab-work")
        self.assertNotIn("browser_screenshot:tab:tab-work", buf.transient_images)
        self.assertIn("browser_screenshot:tab:tab-ref", buf.transient_images)

        # Third tab screenshot evicts oldest live tab (LRU cap = 2)
        buf.ingest_tool_result("browser_screenshot", "c_b2", shot_b, round_idx=4)
        shot_c = {**_img_result("dGFiQw=="), "tabId": "tab-third", "attachmentId": "att-c"}
        buf.ingest_tool_result("browser_screenshot", "c_c", shot_c, round_idx=5)
        live_tabs = [k for k in buf.transient_images if k.startswith("browser_screenshot:tab:")]
        self.assertEqual(len(live_tabs), 2)
        self.assertNotIn("browser_screenshot:tab:tab-ref", buf.transient_images)
        self.assertIn("browser_screenshot:tab:tab-work", buf.transient_images)
        self.assertIn("browser_screenshot:tab:tab-third", buf.transient_images)

    def test_same_basename_reference_image_in_other_directory_is_not_treated_as_screenshot(self):
        buf = RunMediaBuffer()
        shot = {
            **_img_result("c2hvdA=="),
            "tabId": "tab-1",
            "attachmentId": "att-shot",
            "path": r"D:\project15\DV-AGENT\data\screenshots\design.png",
        }
        buf.ingest_tool_result("browser_screenshot", "c_s", shot, round_idx=1)
        buf.build_visual_context_message()

        # Different directory with identical basename must stay as an independent reference/readImage entry
        ref_file = {
            "meta": {
                "id": "att-ref-other-dir",
                "name": "design.png",
                "path": r"C:\Users\linghang\Downloads\design.png",
            },
            "content": [{"type": "image", "data": "cmVm", "mimeType": "image/png"}],
        }
        buf.ingest_tool_result("readImage", "c_ref", ref_file, round_idx=2)
        self.assertIn("att-ref-other-dir", buf.transient_images)
        self.assertNotIn("browser_screenshot:inspected:tab-1", buf.transient_images)

        # Page mutation on tab-1 invalidates tab-1 screenshot but keeps unrelated reference image
        buf.invalidate_latest_screenshot(round_idx=3, tab_id="tab-1")
        self.assertNotIn("browser_screenshot:tab:tab-1", buf.transient_images)
        self.assertIn("att-ref-other-dir", buf.transient_images)

    def test_five_tab_screenshots_evict_both_transient_and_image_store_and_release_stale(self):
        buf = RunMediaBuffer()
        for idx in range(1, 6):
            shot = {
                **_img_result(f"c2hvdC0{idx}"),
                "tabId": f"tab-{idx}",
                "attachmentId": f"att-{idx}",
            }
            buf.ingest_tool_result("browser_screenshot", f"c_{idx}", shot, round_idx=idx)
            buf.build_visual_context_message()

        live_transient = [k for k in buf.transient_images if k.startswith("browser_screenshot:tab:")]
        live_store = [k for k in buf.image_store if isinstance(buf.image_store[k], dict) and buf.image_store[k].get("kind") == "screenshot"]
        self.assertEqual(len(live_transient), 2)
        self.assertEqual(len(live_store), 2)
        self.assertEqual(set(live_transient), {"browser_screenshot:tab:tab-4", "browser_screenshot:tab:tab-5"})
        self.assertEqual(set(live_store), {"att-4", "att-5"})

        # Same-round capture then mutation: shown once with stale note, then auto-dropped from both buffers
        shot6 = {**_img_result("c2hvdC02"), "tabId": "tab-6", "attachmentId": "att-6"}
        buf.ingest_tool_result("browser_screenshot", "c_6", shot6, round_idx=6)
        buf.invalidate_latest_screenshot(round_idx=6, tab_id="tab-6")
        self.assertIn("browser_screenshot:tab:tab-6", buf.transient_images)
        msg = buf.build_visual_context_message()
        self.assertIsNotNone(msg)
        self.assertNotIn("browser_screenshot:tab:tab-6", buf.transient_images)
        self.assertNotIn("att-6", buf.image_store)

    def test_prune_stale_images_uses_lru_capacity_instead_of_fixed_round_eviction(self):
        buf = RunMediaBuffer()
        for idx in range(1, 9):
            buf.transient_images[f"img-{idx}"] = {
                "round": idx,
                "seq": idx,
                "is_active_reference": False,
                "is_new": False,
                "mimeType": "image/png",
                "b64": "AQ==",
            }
        # Default visual_token_budget=8000 fits 5 unknown-size images (5 * 1600 = 8000), evicting 3 oldest-first.
        removed = buf.prune_stale_images()
        self.assertEqual(removed, 3)
        self.assertNotIn("img-1", buf.transient_images)
        self.assertNotIn("img-2", buf.transient_images)
        self.assertNotIn("img-3", buf.transient_images)
        for idx in range(4, 9):
            self.assertIn(f"img-{idx}", buf.transient_images)

        # Calling again with remaining images within visual_token_budget keeps all 5 intact regardless of round age.
        self.assertEqual(buf.prune_stale_images(), 0)
        self.assertEqual(len(buf.transient_images), 5)


if __name__ == "__main__":
    unittest.main()
