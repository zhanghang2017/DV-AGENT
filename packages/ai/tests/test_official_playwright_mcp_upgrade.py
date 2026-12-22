"""Phase 2 & 3 tests: Official Playwright MCP single tool catalog, visual compare, and trusted effects."""

from __future__ import annotations

import base64
import io
import unittest
from types import SimpleNamespace

from PIL import Image

from dv_agent.browser_state import RunBrowserState
from dv_agent.browser_tools import register_browser_tools
from dv_agent.media import extract_tool_images, _purpose_from_kind, _resource_kind_from_legacy
from dv_agent.tool_executor import derive_tool_effects, is_readonly_eval_call
from dv_agent.tool_policy import builtin_classification
from dv_agent.tool_registry import ToolRegistry


def _make_png_b64(color: tuple[int, int, int] = (20, 120, 220), size: tuple[int, int] = (64, 48)) -> str:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _tool_def(name: str, *, mcp_source: str | None = None, params: dict | None = None) -> dict:
    item: dict = {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Tool {name}",
            "parameters": params or {"type": "object", "properties": {}},
        },
    }
    if mcp_source:
        item["mcpSource"] = mcp_source
    return item


class OfficialPlaywrightMcpUpgradeTests(unittest.IsolatedAsyncioTestCase):
    def test_browser_mcp_catalog_is_single_source(self):
        official_names = [
            "browser_navigate",
            "browser_navigate_back",
            "browser_snapshot",
            "browser_find",
            "browser_click",
            "browser_type",
            "browser_fill_form",
            "browser_select_option",
            "browser_hover",
            "browser_drag",
            "browser_drop",
            "browser_press_key",
            "browser_file_upload",
            "browser_handle_dialog",
            "browser_take_screenshot",
            "browser_evaluate",
            "browser_tabs",
            "browser_wait_for",
            "browser_console_messages",
            "browser_network_requests",
            "browser_network_request",
            "browser_resize",
            "browser_emulate_media",
            "browser_close",
        ]
        catalog = [
            _tool_def("readImage"),
            _tool_def("web_search"),
            _tool_def("web_fetch"),
            _tool_def("browser_select"),
            *[_tool_def(n, mcp_source="official_playwright_mcp") for n in official_names],
            # Even if passed in defensively, browser_run_code_unsafe must never be registered
            _tool_def("browser_run_code_unsafe", mcp_source="official_playwright_mcp"),
        ]

        registry = ToolRegistry()
        session = SimpleNamespace(context=SimpleNamespace(chat={"traces": []}), visual_compares={}, image_store={})
        run = {"runId": "r-cat", "tabId": "tab-1"}

        async def noop_host(_m, _a, **_kw):
            return {"result": {}, "tabId": "tab-1"}

        register_browser_tools(registry, session, run, noop_host, catalog)
        registered = set(registry.entries.keys())

        # Unsafe server-side code execution tool must not be registered
        self.assertNotIn("browser_run_code_unsafe", registered)
        # Legacy duplicate automation tools must not exist in model catalog
        for legacy_dup in ("browser_read", "browser_eval", "browser_input", "browser_screenshot", "browser_mouse", "browser_press", "browser_scroll", "browser_wait", "browser_upload_file"):
            self.assertNotIn(legacy_dup, registered)

        # All official tools are registered with official_playwright_mcp source
        for name in official_names:
            self.assertIn(name, registered)
            self.assertEqual(registry.source(name), "official_playwright_mcp")

        # Policy classifications match Host safety model
        self.assertEqual(builtin_classification("browser_snapshot"), "readonly")
        self.assertEqual(builtin_classification("browser_take_screenshot"), "readonly")
        self.assertEqual(builtin_classification("browser_wait_for"), "readonly")
        self.assertEqual(builtin_classification("browser_navigate"), "navigation")
        self.assertEqual(builtin_classification("browser_navigate_back"), "navigation")
        self.assertEqual(builtin_classification("browser_click"), "side_effect")
        self.assertEqual(builtin_classification("browser_type"), "side_effect")
        self.assertEqual(builtin_classification("browser_evaluate"), "side_effect")
        self.assertEqual(builtin_classification("browser_file_upload"), "side_effect")
        # Unknown future official browser tool fails closed as side_effect
        self.assertEqual(builtin_classification("browser_future_unknown_tool"), "side_effect")

    async def test_official_mcp_screenshot_reaches_model_and_visual_compare(self):
        ref_b64 = _make_png_b64((20, 120, 220))
        cur_b64 = _make_png_b64((20, 120, 220))

        # 1. Verify extract_tool_images extracts inline PNG from official MCP multi-part content
        official_shot_result = {
            "source": "official_playwright_mcp",
            "tool": "browser_take_screenshot",
            "tabId": "tab-1",
            "pageRevision": 3,
            "executionState": "completed",
            "attachmentId": "att-shot-1",
            "content": [
                {"type": "text", "text": "### Result\nTook viewport screenshot"},
                {"type": "image", "mimeType": "image/png", "data": cur_b64},
            ],
        }
        cleaned, image_parts = extract_tool_images(official_shot_result)
        self.assertEqual(len(image_parts), 1)
        self.assertEqual(image_parts[0]["type"], "image_url")
        self.assertTrue(image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(cleaned["_attachedImages"], 1)
        self.assertEqual(_purpose_from_kind("", "browser_take_screenshot"), "observation")
        self.assertEqual(_resource_kind_from_legacy("", "browser_take_screenshot"), "screenshot")

        # 2. Verify browser_visual_compare calls official browser_take_screenshot and decodes image at index 1
        called: list[tuple[str, dict]] = []

        async def mock_host(method, args, **_kw):
            called.append((method, args))
            return {"result": official_shot_result, "tabId": "tab-1"}

        async def noop_checkpoint():
            return None

        session = SimpleNamespace(
            active_tool_call_id="call-vc-1",
            context=SimpleNamespace(chat={"traces": []}),
            visual_compares={},
            image_store={
                "ref-1": {
                    "b64": ref_b64,
                    "version": "ref-1:r0",
                    "purpose": "reference",
                    "kind": "original",
                    "imageKind": "design_reference",
                }
            },
            checkpoint=noop_checkpoint,
        )
        run = {"runId": "r-vc", "tabId": "tab-1"}
        registry = ToolRegistry()
        register_browser_tools(
            registry,
            session,
            run,
            mock_host,
            [_tool_def("browser_take_screenshot", mcp_source="official_playwright_mcp")],
        )

        res = await registry.call("browser_visual_compare", {"referenceId": "ref-1", "targetKind": "full_page"})
        self.assertEqual(res["status"], "compared")
        self.assertGreaterEqual(res["similarityScore"], 0.99)
        self.assertEqual(called[0][0], "browser.run")
        self.assertEqual(called[0][1]["name"], "browser_take_screenshot")
        self.assertEqual(called[0][1]["args"].get("scale"), "css")
        self.assertEqual(called[0][1]["args"].get("fullPage"), True)
        self.assertEqual(len(res["content"]), 3)

    def test_eval_effects_never_trust_untrusted_js_output_or_regex(self):
        # Untrusted JS returning {applied: true}, {changed: false}, or {ok: false} cannot forge certainty
        self.assertFalse(is_readonly_eval_call({"function": "() => document.title"}, {"ok": False}))
        self.assertFalse(is_readonly_eval_call({"function": "() => document.title"}, {"changed": False}))
        self.assertFalse(is_readonly_eval_call({"script": "document.title"}, {"value": {"ok": True}}))
        # Only trusted Host metadata marks read-only
        self.assertTrue(is_readonly_eval_call({"function": "() => 1"}, {"trustedReadOnly": True}))

        eff_applied_claim = derive_tool_effects(
            "browser_evaluate",
            {"function": "() => ({ applied: true })"},
            "side_effect",
            mutated_page=True,
            result={"content": [{"type": "text", "text": '{"applied": true}'}]},
        )
        self.assertEqual(eff_applied_claim[0]["status"], "unknown")

        eff_unchanged_claim = derive_tool_effects(
            "browser_evaluate",
            {"function": "() => ({ changed: false })"},
            "side_effect",
            mutated_page=True,
            result={"content": [{"type": "text", "text": '{"changed": false}'}]},
        )
        self.assertEqual(eff_unchanged_claim[0]["status"], "unknown")

        # Official mutating browser_evaluate invalidates visual state
        bs = RunBrowserState()
        run = {
            "runId": "r-ev",
            "tabId": "tab-1",
            "visualState": {"active": True, "tabId": "tab-1", "implRevision": 1, "verifiedZones": {"z1": 1}, "fullPageVerifiedRevision": 1},
        }
        bs.on_tool_outcome(
            run,
            {},
            "browser_evaluate",
            {"function": "() => document.title"},
            {"tabId": "tab-1", "executionState": "completed"},
            status="succeeded",
        )
        self.assertEqual(run["visualState"]["verifiedZones"], {})
        self.assertIsNone(run["visualState"]["fullPageVerifiedRevision"])

    def test_phase1_and_phase4_mcp_protocol_worker_routing_evidence_and_media(self):
        from dv_agent.parallel import build_worker_registry
        from dv_agent.uncertain_actions import BROWSER_EVIDENCE_TOOLS
        from dv_agent.media import RunMediaBuffer

        session = SimpleNamespace(context=SimpleNamespace(chat={"traces": []}), visual_compares={}, image_store={})
        run = {"runId": "r-p4", "tabId": "tab-1"}
        registry = ToolRegistry()
        official_defs = [
            _tool_def("browser_snapshot", mcp_source="official_playwright_mcp"),
            _tool_def("browser_find", mcp_source="official_playwright_mcp"),
            _tool_def("browser_wait_for", mcp_source="official_playwright_mcp"),
            _tool_def("browser_take_screenshot", mcp_source="official_playwright_mcp"),
            _tool_def("browser_navigate", mcp_source="official_playwright_mcp"),
            _tool_def("browser_click", mcp_source="official_playwright_mcp"),
            _tool_def("browser_tabs", mcp_source="official_playwright_mcp"),
        ]
        register_browser_tools(registry, session, run, lambda *_a, **_k: None, official_defs)

        # Phase 1: hosted official Playwright MCP tools have protocol="mcp" (not None)
        self.assertEqual(registry.protocols["browser_snapshot"], "mcp")
        self.assertEqual(registry.sources["browser_snapshot"], "official_playwright_mcp")
        self.assertFalse(registry.is_deferred("browser_snapshot"))
        # Phase 2.2: browser_tabs is NOT unconditionally readonly
        self.assertNotEqual(registry.classifications["browser_tabs"], "readonly")

        # Phase 4.1: research worker gets official readonly + navigate tools and never mutating tools
        worker_reg = build_worker_registry(registry, allow_isolated_browser=True)
        self.assertIn("browser_snapshot", worker_reg.entries)
        self.assertIn("browser_find", worker_reg.entries)
        self.assertIn("browser_wait_for", worker_reg.entries)
        self.assertIn("browser_take_screenshot", worker_reg.entries)
        self.assertIn("browser_navigate", worker_reg.entries)
        self.assertNotIn("browser_click", worker_reg.entries)

        # Phase 4.1: official read tools qualify as uncertain-action recovery evidence
        for name in ("browser_snapshot", "browser_find", "browser_take_screenshot"):
            self.assertIn(name, BROWSER_EVIDENCE_TOOLS)

        # Phase 4.2: browser_take_screenshot registers real attachmentId + tabId + pageRevision and invalidates on mutation
        img_b64 = _make_png_b64((10, 20, 30, 255))
        media = RunMediaBuffer()
        shot_result = {
            "source": "official_playwright_mcp",
            "tool": "browser_take_screenshot",
            "tabId": "tab-42",
            "pageRevision": 7,
            "attachmentId": "att-shot-99",
            "content": [
                {"type": "text", "text": "Took screenshot"},
                {"type": "image", "mimeType": "image/png", "data": img_b64},
            ],
        }
        details = media.ingest_tool_result_details("browser_take_screenshot", "call-shot-1", shot_result, round_idx=1)
        self.assertEqual(details.new_image_count, 1)
        self.assertTrue(details.cleaned_result.get("visualContextLoaded"))
        self.assertIn("att-shot-99", media.image_store)
        self.assertEqual(media.image_store["att-shot-99"].get("tabId"), "tab-42")
        self.assertEqual(media.image_store["att-shot-99"].get("pageRevision"), 7)
        self.assertEqual(media.image_store["att-shot-99"].get("imageKind"), "browser_screenshot")
        self.assertIn("browser_screenshot:tab:tab-42", media.transient_images)

        # Page mutation invalidates the tab's screenshot slot
        bs = RunBrowserState()
        bs.on_tool_outcome(
            {"runId": "r-p4", "tabId": "tab-42"},
            {},
            "browser_click",
            {"target": "e1"},
            {"tabId": "tab-42", "executionState": "completed"},
            status="succeeded",
            media=media,
        )
        self.assertNotIn("browser_screenshot:tab:tab-42", media.transient_images)

    def test_builtin_mcp_sync_untrusted_offload_and_official_tool_alignment(self):
        import asyncio
        from dv_agent.app import Application
        from dv_agent.execution import ExecutionLedger
        from dv_agent.tool_registry import register_tool_result_read

        # 1. builtinMcp.sync dynamically updates runtime.browser_tools
        class _FakePeer:
            closed = False
            async def event(self, *_a, **_k): pass
            async def request(self, *_a, **_k): return {}

        app = Application(_FakePeer())
        app.ready = True
        app.runtime = SimpleNamespace(browser_tools=[], runs={}, builtin_skills={})
        app.mcp = SimpleNamespace(state=lambda: [])
        new_tools = [_tool_def("browser_snapshot", mcp_source="official_playwright_mcp")]
        sync_res = asyncio.run(app.handle("builtinMcp.sync", {"browserTools": new_tools}))
        self.assertEqual(sync_res["count"], 1)
        self.assertEqual(app.runtime.browser_tools[0]["function"]["name"], "browser_snapshot")

        # 2. tool_result_read wraps offloaded official browser_snapshot / browser_evaluate in <untrusted_page_content>
        reg = ToolRegistry()
        async def _fake_host(method, payload, **_kw):
            self.assertEqual(method, "toolResult.read")
            return {"tool": "browser_snapshot", "content": "page body content"}
        register_tool_result_read(reg, {"runId": "r-sync"}, _fake_host)
        read_res = asyncio.run(reg.call("tool_result_read", {"ref": "ref-1"}))
        self.assertIn("<untrusted_page_content", read_res["content"])

        # 3. ExecutionLedger streak ignores snapshot/screenshot immediately following browser_evaluate
        ledger = ExecutionLedger({"runId": "r-sync"}, {})
        ledger.record_tool_streak("browser_evaluate")
        self.assertFalse(ledger.record_tool_streak("browser_snapshot"))
        self.assertFalse(ledger.record_tool_streak("browser_take_screenshot"))

        # 4. RunBrowserState handles official browser_tabs(action="select") for tab visual switching
        bs = RunBrowserState()
        run = {"runId": "r-sync", "tabId": "tab-1"}
        bs.on_tool_outcome(
            run,
            {},
            "browser_tabs",
            {"action": "select", "index": 1},
            {"tabId": "tab-2", "url": "https://example.com/b", "revision": 3},
            status="succeeded",
        )
        self.assertEqual(run.get("visualState", {}).get("tabId"), "tab-2")


if __name__ == "__main__":
    unittest.main()
