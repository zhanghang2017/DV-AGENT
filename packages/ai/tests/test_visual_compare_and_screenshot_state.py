"""Batch 2 tests: explicit visual_changed tool contract and RunBrowserState screenshot dedup."""

from __future__ import annotations

import asyncio
import base64
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from dv_agent.browser_state import RunBrowserState
from dv_agent.browser_tools import register_browser_tools
from dv_agent.errors import AppError
from dv_agent.tool_registry import ToolRegistry
from dv_agent.visual_compare import compare_pngs


def _png_bytes(color=(10, 20, 30), size=(32, 32), pixel_override=None) -> bytes:
    img = Image.new("RGB", size, color)
    if pixel_override is not None:
        x, y, c = pixel_override
        img.putpixel((x, y), c)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class VisualCompareAndScreenshotStateTests(unittest.TestCase):
    def test_zero_threshold_requires_actual_pixel_diff_and_uses_pre_rounding(self):
        img_a = _png_bytes((50, 60, 70), size=(32, 32))
        same = compare_pngs(img_a, img_a, diff_threshold_pct=0.0)
        self.assertFalse(same["visual_changed"])
        self.assertEqual(same["exceedingCellCount"], 0)

        # Tiny 1-pixel difference (below 0.01% rounded) must still trigger visual_changed when threshold == 0.
        img_tiny = _png_bytes((50, 60, 70), size=(64, 64), pixel_override=(0, 0, (51, 60, 70)))
        tiny_diff = compare_pngs(_png_bytes((50, 60, 70), size=(64, 64)), img_tiny, diff_threshold_pct=0.0)
        self.assertTrue(tiny_diff["visual_changed"])
        self.assertGreaterEqual(tiny_diff["exceedingCellCount"], 1)

        # Invalid threshold values rejected.
        with self.assertRaises(ValueError):
            compare_pngs(img_a, img_a, diff_threshold_pct=-1.0)
        with self.assertRaises(ValueError):
            compare_pngs(img_a, img_a, diff_threshold_pct=101.0)
        with self.assertRaises(ValueError):
            compare_pngs(img_a, img_a, diff_threshold_pct=float("nan"))

    def test_full_ignore_raises_error_and_omits_visual_changed(self):
        img_a = _png_bytes((10, 20, 30), size=(32, 32))
        with self.assertRaises(ValueError):
            compare_pngs(img_a, img_a, ignore_regions=[{"x": 0, "y": 0, "width": 32, "height": 32}])

    def test_both_compare_entrypoints_agree_and_multi_region_captures_once(self):
        img_ref = _png_bytes((20, 20, 20), size=(64, 64))
        img_cur = _png_bytes((20, 20, 20), size=(64, 64))
        # Paint bottom-right quadrant bright red.
        cur_pil = Image.open(io.BytesIO(img_cur))
        for y in range(32, 64):
            for x in range(32, 64):
                cur_pil.putpixel((x, y), (250, 20, 20))
        buf = io.BytesIO()
        cur_pil.save(buf, format="PNG")
        img_cur = buf.getvalue()

        ref_b64 = base64.b64encode(img_ref).decode("ascii")
        cur_b64 = base64.b64encode(img_cur).decode("ascii")
        capture_calls = []

        async def fake_host(method, payload):
            if method == "browser.run" and payload.get("name") == "browser_take_screenshot":
                capture_calls.append(payload)
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "url": "https://example.test/app",
                        "pageKey": "pk1",
                        "pageRevision": 1,
                        "content": [{"type": "image", "mimeType": "image/png", "data": cur_b64}],
                    },
                }
            return {"ok": True}

        session = SimpleNamespace(
            image_store={
                "ref1": {"b64": ref_b64, "mimeType": "image/png", "version": 1},
                "cur1": {"b64": cur_b64, "mimeType": "image/png", "version": 1},
            },
            media=None,
            visual_compares={},
            active_tool_call_id="cmp_1",
            browser_navigation={},
            context=SimpleNamespace(chat={"traces": []}),
            checkpoint=lambda: asyncio.sleep(0),
        )
        run = {"runId": "r1", "tabId": "t1", "profileId": "p1"}
        reg = ToolRegistry()
        register_browser_tools(reg, session, run, fake_host, [])

        async def _run():
            ic_res = await reg.call("image_compare", {"leftImageId": "ref1", "rightImageId": "cur1", "diffThresholdPct": 5})
            bvc_res = await reg.call("browser_visual_compare", {"referenceId": "ref1", "diffThresholdPct": 5})
            self.assertEqual(ic_res["visual_changed"], bvc_res["visual_changed"])
            self.assertTrue(ic_res["visual_changed"])

            # Multi-region reuses ONE screenshot capture.
            capture_calls.clear()
            ref_top_b64 = base64.b64encode(_png_bytes((20, 20, 20), size=(32, 32))).decode("ascii")
            session.image_store["ref_q"] = {"b64": ref_top_b64, "mimeType": "image/png", "version": 1}
            multi = await reg.call(
                "browser_visual_compare",
                {
                    "referenceId": "ref_q",
                    "diffThresholdPct": 5,
                    "regions": [
                        {"id": "top_left", "region": {"x": 0, "y": 0, "width": 32, "height": 32}},
                        {"id": "bottom_right", "region": {"x": 32, "y": 32, "width": 32, "height": 32}},
                    ],
                },
            )
            self.assertEqual(len(capture_calls), 1)
            self.assertTrue(multi["visual_changed"])
            self.assertFalse(multi["regions"][0]["visual_changed"])
            self.assertTrue(multi["regions"][0]["passed"])
            self.assertTrue(multi["regions"][1]["visual_changed"])
            self.assertFalse(multi["regions"][1]["passed"])

            # Missing reference raises AppError and never emits visual_changed.
            with self.assertRaises(AppError):
                await reg.call("image_compare", {"leftImageId": "missing", "rightImageId": "cur1"})

        asyncio.run(_run())

    def test_ordinary_screenshot_dedup_is_isolated_per_tab_and_scope_and_never_calls_compare_pngs(self):
        state = RunBrowserState()
        run = {"runId": "r1", "tabId": "t1"}
        media = SimpleNamespace(image_store={"img_1": {"b64": "abc"}}, transient_images={})

        with patch("dv_agent.visual_compare.compare_pngs", side_effect=AssertionError("ordinary screenshot must not call compare_pngs")):
            r1 = {"tabId": "t1", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_1"}
            self.assertFalse(state.record_ordinary_screenshot(run, {"fullPage": False}, r1, media=media))
            self.assertNotIn("unchangedSinceLastScreenshot", r1)

            # Same tab, same scope, same hash -> unchanged + previousImageId since img_1 is readable.
            r2 = {"tabId": "t1", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_2"}
            self.assertTrue(state.record_ordinary_screenshot(run, {"fullPage": False}, r2, media=media))
            self.assertTrue(r2["unchangedSinceLastScreenshot"])
            self.assertEqual(r2["previousImageId"], "img_1")

            # If old image is evicted/unreadable, previousImageId is omitted.
            media.image_store.clear()
            r3 = {"tabId": "t1", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_3"}
            self.assertTrue(state.record_ordinary_screenshot(run, {"fullPage": False}, r3, media=media))
            self.assertNotIn("previousImageId", r3)

            # Different scope (fullPage=True) has independent baseline.
            r4 = {"tabId": "t1", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_4"}
            self.assertFalse(state.record_ordinary_screenshot(run, {"fullPage": True}, r4, media=media))

            # Different tab has independent baseline.
            r5 = {"tabId": "t2", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_5"}
            self.assertFalse(state.record_ordinary_screenshot(run, {"fullPage": False}, r5, media=media))

            # Tab close releases screenshot cache for t1 only.
            state.clear_tab_screenshots("t1")
            r6 = {"tabId": "t1", "pageRevision": 1, "imageContentHash": "h1", "imageId": "img_6"}
            self.assertFalse(state.record_ordinary_screenshot(run, {"fullPage": False}, r6, media=media))


if __name__ == "__main__":
    unittest.main()
