"""Regression tests for step-scoped visual verification, image restoration, and handoff skip recovery."""

import base64
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image

from dv_agent.artifact_receipts import restore_image_reference
from dv_agent.browser_state import RunBrowserState, is_browser_block_rechecked
from dv_agent.browser_tools import register_browser_tools
from dv_agent.errors import AppError
from dv_agent.media import RunMediaBuffer
from dv_agent.plan_control_tools import _normalize_todos_payload
from dv_agent.state_machine import PlanExecuteStateMachine
from dv_agent.tool_registry import ToolRegistry
from dv_agent.uncertain_action_tools import register_uncertain_action_tools
from dv_agent.visual_compare import compare_pngs, frame_key
from dv_agent.visual_state import restore_declared_checks


def _png_bytes(size=(20, 20), color=(20, 40, 60), rect=None, rect_color=(240, 80, 40)) -> bytes:
    img = Image.new("RGB", size, color)
    if rect is not None:
        rx, ry, rw, rh = rect
        for y in range(ry, min(size[1], ry + rh)):
            for x in range(rx, min(size[0], rx + rw)):
                img.putpixel((x, y), rect_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


class VisualAndHandoffFixTests(unittest.IsolatedAsyncioTestCase):
    def _make_harness(self, *, run=None, host=None, media=None):
        run_state = run if run is not None else {
            "runId": "run-1",
            "profileId": "prof-1",
            "tabId": "tab-1",
            "graphNode": "craft_node",
            "visualStates": {"tab-1": {"active": True, "tabId": "tab-1", "profileId": "prof-1", "pageKey": "pk-1", "pageRevision": 1, "implRevision": 0, "zoneRevisions": {}}},
        }
        media_buf = media if media is not None else RunMediaBuffer()
        chat = {"id": "chat-1", "messages": [], "traces": []}
        session = SimpleNamespace(
            context=SimpleNamespace(chat=chat),
            media=media_buf,
            image_store=media_buf.image_store,
            visual_compares={},
            active_tool_call_id="cmp_1",
            host=host,
            checkpoint=AsyncMock(),
            wait_interaction=AsyncMock(),
            handoff_lock=__import__("asyncio").Lock(),
            browser_navigation={},
        )
        reg = ToolRegistry()
        register_browser_tools(reg, session, run_state, host, [])
        register_uncertain_action_tools(reg, session, run_state, ask_user_handler=AsyncMock())
        return run_state, session, media_buf, reg

    async def test_shared_target_steps_isolation_validation_and_resume(self):
        r1 = {"x": 0, "y": 0, "width": 10, "height": 10}
        r2 = {"x": 10, "y": 10, "width": 10, "height": 10}
        m1 = [{"x": 0, "y": 0, "width": 2, "height": 2}]
        m2 = [{"x": 2, "y": 2, "width": 2, "height": 2}]
        full_b64 = _b64(_png_bytes((20, 20), (10, 20, 30)))

        async def host(method, params):
            if method == "browser.run":
                return {
                    "tabId": "tab-1",
                    "result": {
                        "tabId": "tab-1",
                        "pageKey": "pk-1",
                        "pageRevision": 1,
                        "fullPage": True,
                        "content": [{"type": "image", "data": full_b64}],
                    },
                }
            return {}

        media = RunMediaBuffer()
        media.image_store["ref_shared"] = {
            "b64": _b64(_png_bytes((10, 10), (10, 20, 30))),
            "version": "ref_shared:r1",
            "tool": "direct_attachment",
            "purpose": "reference",
        }
        run, sess, _, reg = self._make_harness(host=AsyncMock(side_effect=host), media=media)
        run["todos"] = _normalize_todos_payload([
            {"id": "s1", "title": "top", "status": "in_progress", "verification": "visual", "targetId": "page", "region": r1, "ignoreRegions": m1},
            {"id": "s2", "title": "bottom", "status": "in_progress", "verification": "visual", "targetId": "page", "region": r2, "ignoreRegions": m2},
        ], run, [])
        compare_fn = reg.entries["browser_visual_compare"][1]
        verify_fn = reg.entries["verification_submit"][1]
        host_mock = reg.entries["browser_visual_compare"][1].__closure__  # keep host_mock via session.host
        _ = host_mock

        # 1. Ambiguous targetId without stepId rejected before screenshot
        before_calls = sess.host.await_count
        with self.assertRaises(AppError):
            await compare_fn({"referenceId": "ref_shared", "targetId": "page"})
        self.assertEqual(sess.host.await_count, before_calls)

        # 2. Fake stepId with valid targetId rejected before screenshot
        with self.assertRaises(AppError):
            await compare_fn({"referenceId": "ref_shared", "targetId": "page", "stepId": "fake"})
        self.assertEqual(sess.host.await_count, before_calls)

        # 3. Mismatched region rejected before screenshot
        with self.assertRaises(AppError):
            await compare_fn({"referenceId": "ref_shared", "targetId": "page", "stepId": "s1", "region": r2})
        self.assertEqual(sess.host.await_count, before_calls)

        # 4. Step s1 inherits region r1 and ignoreRegions m1
        sess.active_tool_call_id = "cmp_s1"
        res1 = await compare_fn({"referenceId": "ref_shared", "stepId": "s1"})
        self.assertEqual(res1["region"], r1)
        self.assertEqual(res1["ignoreRegions"], m1)
        sess.context.chat["traces"].append({"id": "cmp_s1", "runId": "run-1", "name": "browser_visual_compare", "invocationStatus": "succeeded"})
        await verify_fn({"passed": True, "summary": "s1 ok", "references": ["cmp_s1"], "zoneId": res1["zoneId"], "compareTraceId": "cmp_s1", "stepId": "s1"})

        # Step s2 still incomplete -> completion gate blocks
        self.assertTrue(PlanExecuteStateMachine._has_incomplete_visual_state(run))

        # 5. Step s2 succeeds independently on the same targetId
        sess.active_tool_call_id = "cmp_s2"
        res2 = await compare_fn({"referenceId": "ref_shared", "stepId": "s2"})
        self.assertEqual(res2["region"], r2)
        self.assertEqual(res2["ignoreRegions"], m2)
        sess.context.chat["traces"].append({"id": "cmp_s2", "runId": "run-1", "name": "browser_visual_compare", "invocationStatus": "succeeded"})
        await verify_fn({"passed": True, "summary": "s2 ok", "references": ["cmp_s2"], "zoneId": res2["zoneId"], "compareTraceId": "cmp_s2", "stepId": "s2"})

        run["todos"] = _normalize_todos_payload([
            {"id": "s1", "title": "top", "status": "done", "result": "ok", "references": ["cmp_s1"], "resultRef": "cmp_s1", "verification": "visual"},
            {"id": "s2", "title": "bottom", "status": "done", "result": "ok", "references": ["cmp_s2"], "resultRef": "cmp_s2", "verification": "visual"},
        ], run, sess.context.chat["traces"], visual_compares=sess.visual_compares, image_store=sess.image_store)
        self.assertFalse(PlanExecuteStateMachine._has_incomplete_visual_state(run))

        # 6. Resume with stepScopes and conflict/orphan invalidation
        resumed = {
            "runId": "run-2",
            "profileId": "prof-1",
            "tabId": "tab-1",
            "visualStates": {"tab-1": {"active": True, "tabId": "tab-1", "profileId": "prof-1", "pageKey": "pk-1", "pageRevision": 1, "implRevision": 0, "zoneRevisions": {res1["zoneId"]: 0, res2["zoneId"]: 0}}},
            "todos": [
                {"id": "s1", "title": "top", "status": "done", "verification": "visual", "verificationStatus": "verified", "targetId": "page", "region": r1, "ignoreRegions": m1},
                {"id": "s2", "title": "bottom", "status": "done", "verification": "visual", "verificationStatus": "verified", "targetId": "page", "region": r2, "ignoreRegions": [{"x": 1, "y": 1, "width": 2, "height": 2}]},
            ],
        }
        prev_resume = {
            "visualResume": {
                "profileId": "prof-1",
                "requiredTargetIds": ["page"],
                "targets": run["visualTargets"],
                "evidence": run["visualEvidence"],
                "rules": [
                    {"stepId": "s1", "targetId": "page", "zoneId": res1["zoneId"], "region": r1, "ignoreRegions": m1},
                    {"stepId": "s2", "targetId": "page", "zoneId": res2["zoneId"], "region": r2, "ignoreRegions": m2},
                ],
            }
        }
        restore_declared_checks(resumed, prev_resume, "prof-1")
        self.assertEqual(resumed["visualEvidence"]["cmp_s1"]["status"], "verified")
        self.assertEqual(resumed["visualEvidence"]["cmp_s2"]["status"], "stale")
        self.assertEqual(resumed["todos"][1]["verificationStatus"], "stale")

    async def test_reference_authorization_and_restore_from_metadata(self):
        shot_b64 = _b64(_png_bytes((20, 20), (15, 25, 35)))
        restored_b64 = _b64(_png_bytes((20, 20), (15, 25, 35)))

        async def host(method, params):
            if method == "resource.read" and params.get("resourceId") == "meta_only_ref":
                return {"dataBase64": restored_b64, "mimeType": "image/png", "ref": {"version": 2}}
            if method == "browser.run":
                return {"tabId": "tab-1", "result": {"tabId": "tab-1", "pageKey": "pk-1", "pageRevision": 0, "fullPage": True, "content": [{"type": "image", "data": shot_b64}]}}
            return {}

        media = RunMediaBuffer()
        media.image_store["sample_1"] = {"b64": shot_b64, "version": "sample_1:r1", "imageKind": "skill_sample", "tool": "skill_image_read", "purpose": "sample"}
        media.image_store["shot_hist"] = {"b64": shot_b64, "version": "shot_hist:r1", "imageKind": "browser_screenshot", "tool": "browser_screenshot", "purpose": "observation"}
        media.image_store["meta_only_ref"] = {"id": "meta_only_ref", "version": "meta_only_ref:v1", "tool": "direct_attachment", "purpose": "reference"}  # missing b64!
        run, sess, _, reg = self._make_harness(host=AsyncMock(side_effect=host), media=media)
        run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["tgt-1"]}
        compare_fn = reg.entries["browser_visual_compare"][1]

        # 1. Sample/history screenshot blocked for formal verification even with useAsReference=True
        with self.assertRaises(AppError):
            await compare_fn({"referenceId": "sample_1", "targetId": "tgt-1", "useAsReference": True})
        with self.assertRaises(AppError):
            await compare_fn({"referenceId": "shot_hist", "targetId": "tgt-1", "useAsReference": True})

        # 2. Pre-binding shot_hist to tgt-1 grants formal verification permission
        media.bind_image_purpose("shot_hist", "reference", target_id="tgt-1")
        res = await compare_fn({"referenceId": "shot_hist", "targetId": "tgt-1"})
        self.assertEqual(res["status"], "compared")
        self.assertEqual(res["pageRevision"], 0)  # preserves valid 0!

        # 3. restore_image_reference restores metadata-only entry lacking b64
        await restore_image_reference(sess, run, sess.host, "meta_only_ref")
        self.assertEqual(sess.image_store["meta_only_ref"]["b64"], restored_b64)

        # 4. runtimeVerified:False on formal verification returns unverified before host capture
        pre_calls = sess.host.await_count
        unv = await compare_fn({"referenceId": "shot_hist", "targetId": "tgt-1", "runtimeVerified": False})
        self.assertEqual(unv["status"], "unverified")
        self.assertEqual(sess.host.await_count, pre_calls)

    async def test_frame_key_matches_compare_pngs_across_aspect_ratios_and_size_change(self):
        # Reference wider (40x20), current taller (20x40), aligned canvas is 40x40.
        # Reference region (10, 0, 10, 10) maps to (10, 10, 20, 20) on 40x40,
        # which overlaps cur's (0..10, 10..20) in capture coordinates.
        ref_raw = _png_bytes((40, 20), (10, 10, 10))
        cur_a = _png_bytes((20, 40), (10, 10, 10), rect=(2, 12, 4, 4), rect_color=(250, 10, 10))
        cur_b = _png_bytes((20, 40), (10, 10, 10), rect=(2, 12, 4, 4), rect_color=(10, 250, 10))
        # Outside region changed -> must differ
        cur_c = _png_bytes((20, 40), (10, 10, 10), rect=(15, 30, 4, 4), rect_color=(10, 250, 10))
        ignore = [{"x": 10, "y": 0, "width": 10, "height": 10}]
        k_a = frame_key(cur_a, ignore, (40, 20))
        k_b = frame_key(cur_b, ignore, (40, 20))
        k_c = frame_key(cur_c, ignore, (40, 20))
        self.assertEqual(k_a, k_b)
        self.assertNotEqual(k_a, k_c)
        diff_ab = compare_pngs(ref_raw, cur_b, ignore_regions=ignore)
        self.assertGreater(diff_ab["ignoredPixelPct"], 0)
        # Dimension change resets frame_key even with same solid color
        self.assertNotEqual(frame_key(_png_bytes((20, 20), (10, 10, 10)), [], (40, 20)),
                            frame_key(_png_bytes((22, 20), (10, 10, 10)), [], (40, 20)))

    async def test_corrupt_inputs_and_missing_revision_handling(self):
        good_b64 = _b64(_png_bytes((12, 12), (20, 20, 20)))

        async def host_bad_shot(method, params):
            if method == "browser.run":
                return {"tabId": "tab-1", "result": {"tabId": "tab-1", "content": [{"type": "image", "data": "not-valid-png"}]}}
            return {}

        media = RunMediaBuffer()
        media.image_store["good"] = {"b64": good_b64, "version": "good:r1", "tool": "direct_attachment", "purpose": "reference"}
        media.image_store["bad_b64"] = {"b64": "!!!", "version": "bad:r1"}
        run, _, _, reg = self._make_harness(host=AsyncMock(side_effect=host_bad_shot), media=media)
        compare_fn = reg.entries["browser_visual_compare"][1]

        # Corrupted screenshot -> unverified (not INVALID_ARGUMENT)
        res = await compare_fn({"referenceId": "good"})
        self.assertEqual(res["status"], "unverified")

        # Corrupted image_compare rightImageId -> INVALID_ARGUMENT mentioning rightImageId
        with self.assertRaises(AppError) as ctx:
            await reg.call("image_compare", {"leftImageId": "good", "rightImageId": "bad_b64"})
        self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
        self.assertIn("rightImageId", str(ctx.exception))

    async def test_handoff_skip_recheck_and_url_change(self):
        async def host(method, params):
            if method == "run.handoff.pending":
                return {"tabId": "tab-1", "currentUrl": "https://example.com/auth?step=1", "currentOrigin": "https://example.com", "title": "Login"}
            if method == "browser.handoff_state":
                return {"tabId": "tab-1", "currentUrl": "https://example.com/auth?step=2", "currentOrigin": "https://example.com", "title": "Login 2"}
            return {}

        run, sess, _, reg = self._make_harness(host=AsyncMock(side_effect=host))
        # 1. Query/hash change detected while sanitized URL hides query
        sess.wait_interaction = AsyncMock(return_value={"cancelled": False})
        handoff_res = await reg.call("browser_handoff", {"reason": "login"})
        self.assertTrue(handoff_res["urlChanged"])
        self.assertNotIn("step=2", handoff_res["currentUrl"])

        # 2. SkipStep sets skipped + afterTrace, keeps pre_dispatch locked until valid page_read on same tabId
        sess.wait_interaction = AsyncMock(return_value={"cancelled": True, "skipStep": True})
        skip_res = await reg.call("browser_handoff", {"reason": "login"})
        self.assertTrue(skip_res["skipped"])
        self.assertEqual(run["browserBlock"]["state"], "skipped")
        self.assertFalse(is_browser_block_rechecked(run, sess.context.chat["traces"]))

        # Navigation alone does not unlock
        bs = RunBrowserState(sess.browser_navigation)
        nav_trace = {"id": "t_nav", "runId": "run-1", "invocationStatus": "succeeded", "toolName": "browser_navigate"}
        sess.context.chat["traces"].append(nav_trace)
        bs.on_tool_outcome(run, nav_trace, "browser_navigate", {}, {"url": "https://example.com/home"}, status="succeeded")
        self.assertFalse(is_browser_block_rechecked(run, sess.context.chat["traces"]))

        # Valid page read on same tabId unlocks operations, while resolve_browser_task still rejects skipped
        read_trace = {"id": "t_read", "runId": "run-1", "invocationStatus": "succeeded", "toolName": "browser_snapshot"}
        sess.context.chat["traces"].append(read_trace)
        bs.on_tool_outcome(run, read_trace, "browser_snapshot", {}, {"url": "https://example.com/home", "text": "Dashboard"}, status="succeeded")
        self.assertTrue(is_browser_block_rechecked(run, sess.context.chat["traces"]))
        with self.assertRaises(AppError):
            await reg.call("browser_task_resolve", {"summary": "done", "references": ["t_read"]})

    async def test_pixel_bounds_subpixel_rounding_and_exceeding_cells(self):
        from dv_agent.visual_compare import pixel_bounds

        # Subpixel floats from getBoundingClientRect() snap cleanly to enclosing integer bounds
        self.assertEqual(
            pixel_bounds({"x": 324.3, "y": 446.8, "width": 289.8, "height": 107.1}, 1920, 1080),
            (324, 446, 615, 554),
        )
        # Invalid rectangles remain strictly rejected
        for bad in (
            {"x": -1.0, "y": 0, "width": 10, "height": 10},
            {"x": 0, "y": 0, "width": 0, "height": 10},
            {"x": True, "y": 0, "width": 10, "height": 10},
            {"x": float("nan"), "y": 0, "width": 10, "height": 10},
            {"x": 1915, "y": 0, "width": 10, "height": 10},
        ):
            with self.assertRaises(ValueError):
                pixel_bounds(bad, 1920, 1080)

        # compare_pngs returns all exceedingCells with bounds + position while preserving topDiffCells
        ref = _png_bytes((40, 40), (20, 20, 20))
        cur = _png_bytes((40, 40), (20, 20, 20), rect=(0, 0, 40, 20), rect_color=(240, 240, 240))
        diff = compare_pngs(ref, cur, diff_threshold_pct=5.0)
        self.assertEqual(diff["diffThresholdPct"], 5.0)
        self.assertEqual(len(diff["topDiffCells"]), 3)
        self.assertGreaterEqual(diff["exceedingCellCount"], 8)
        self.assertEqual(len(diff["exceedingCells"]), diff["exceedingCellCount"])
        first_cell = diff["exceedingCells"][0]
        self.assertIn("bounds", first_cell)
        self.assertIn("position", first_cell)
        self.assertEqual(set(first_cell["bounds"].keys()), {"x", "y", "width", "height"})

    async def test_browser_visual_compare_float_region_and_batch_regions_single_screenshot(self):
        shot_calls = 0
        ref_full = _png_bytes((40, 40), (20, 20, 20))
        # Current page matches top half (y 0..20) and differs on bottom half (y 20..40)
        cur_full = _png_bytes((40, 40), (20, 20, 20), rect=(0, 20, 40, 20), rect_color=(230, 60, 60))
        cur_b64 = _b64(cur_full)

        async def host(method, params):
            nonlocal shot_calls
            if method == "browser.run":
                shot_calls += 1
                return {
                    "tabId": "tab-1",
                    "result": {
                        "tabId": "tab-1",
                        "pageKey": "pk-1",
                        "pageRevision": 2,
                        "fullPage": True,
                        "content": [{"type": "image", "mimeType": "image/png", "data": cur_b64}],
                    },
                }
            return {}

        run, sess, media, reg = self._make_harness(host=host)
        media.image_store["ref_top"] = {"b64": _b64(_png_bytes((20, 20), (20, 20, 20))), "version": "ref_top:r1", "purpose": "reference"}
        media.image_store["ref_bot"] = {"b64": _b64(_png_bytes((20, 20), (20, 20, 20))), "version": "ref_bot:r1", "purpose": "reference"}

        # 1. Single float region succeeds without INVALID_ARGUMENT
        res_float = await reg.call("browser_visual_compare", {
            "referenceId": "ref_bot",
            "region": {"x": 0.2, "y": 20.1, "width": 19.4, "height": 19.3},
        })
        self.assertEqual(res_float["status"], "compared")
        self.assertEqual(res_float["region"], {"x": 0, "y": 20, "width": 20, "height": 20})
        self.assertGreater(res_float["exceedingCellCount"], 0)
        self.assertIn("batchFixHint", res_float)
        self.assertEqual(shot_calls, 1)

        # 2. Batch regions takes ONE screenshot and returns all regions + exceedingRegions + batchFixHint
        res_batch = await reg.call("browser_visual_compare", {
            "regions": [
                {"id": "header", "referenceId": "ref_top", "region": {"x": 0.0, "y": 0.0, "width": 20.0, "height": 20.0}},
                {"id": "body", "referenceId": "ref_bot", "region": {"x": 0.2, "y": 20.1, "width": 19.4, "height": 19.3}},
            ],
            "diffThresholdPct": 5.0,
        })
        self.assertEqual(shot_calls, 2)  # Only 1 additional screenshot for 2 regions!
        self.assertEqual(res_batch["mode"], "batch_regions")
        self.assertEqual(res_batch["regionCount"], 2)
        self.assertEqual(res_batch["exceedingRegionCount"], 1)
        self.assertEqual(res_batch["exceedingRegions"][0]["id"], "body")
        self.assertTrue(res_batch["regions"][0]["passed"])
        self.assertFalse(res_batch["regions"][1]["passed"])
        self.assertIn("batchFixHint", res_batch)

        # 3. Mixing regions with stepId/targetId is rejected before screenshot
        with self.assertRaises(AppError) as ctx:
            await reg.call("browser_visual_compare", {
                "stepId": "s1",
                "regions": [{"id": "header", "referenceId": "ref_top", "region": {"x": 0, "y": 0, "width": 20, "height": 20}}],
            })
        self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(shot_calls, 2)
