import base64
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from unittest.mock import AsyncMock
from PIL import Image, ImageDraw

from dv_agent.runtime import TaskRuntime
from dv_agent.state_machine import PlanExecuteStateMachine, resolve_mode_policy
from dv_agent.visual_compare import compare_pngs
from dv_agent.visual_state import default_visual_state, invalidate_visual_state, resume_visual_state


def _png_bytes(width: int, height: int, bg=(20, 30, 50), rect=None) -> bytes:
    img = Image.new("RGB", (width, height), bg)
    if rect is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(rect, fill=(255, 180, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestVisualLoopAndBudget(unittest.IsolatedAsyncioTestCase):
    def test_compare_pngs_preserves_aspect_ratio_and_flags_mismatch(self):
        ref = _png_bytes(200, 100, rect=(10, 10, 80, 80))
        cur_same = _png_bytes(200, 100, rect=(10, 10, 80, 80))
        res_same = compare_pngs(ref, cur_same)
        self.assertFalse(res_same["ratioMismatch"])
        self.assertEqual(res_same["similarityScore"], 100.0)

        cur_diff_ratio = _png_bytes(100, 200, rect=(10, 10, 50, 50))
        res_diff = compare_pngs(ref, cur_diff_ratio)
        self.assertTrue(res_diff["ratioMismatch"])
        self.assertLess(res_diff["similarityScore"], 99.0)
        self.assertEqual(len(res_diff["topDiffCells"]), 3)

    def test_resume_visual_state_requires_matching_profile_page_and_revision(self):
        saved = {
            "active": True,
            "profileId": "p1",
            "pageKey": "k1",
            "pageRevision": 3,
            "implRevision": 2,
            "fullPageVerifiedRevision": None,
            "verifiedZones": {"zoneA": {"implRevision": 2}},
            "zoneRevisions": {"zoneA": 1},
        }
        ok, reason = resume_visual_state(saved, profile_id="p1", page_key="k1", page_revision=3)
        self.assertIsNone(reason)
        self.assertIn("zoneA", ok["verifiedZones"])

        for kwargs in (
            {"profile_id": "p2", "page_key": "k1", "page_revision": 3},
            {"profile_id": "p1", "page_key": "k2", "page_revision": 3},
            {"profile_id": "p1", "page_key": "k1", "page_revision": 4},
        ):
            reset, r = resume_visual_state(saved, **kwargs)
            self.assertIsNotNone(r)
            self.assertEqual(reset["verifiedZones"], {})

    def test_zone_invalidation_vs_conservative_global_invalidation(self):
        vs = default_visual_state("p1", "k1", 1)
        vs["active"] = True
        vs["verifiedZones"] = {"z1": {"implRevision": 0}, "z2": {"implRevision": 0}}
        vs["fullPageVerifiedRevision"] = 0

        invalidate_visual_state(vs, zone_id="z1")
        self.assertNotIn("z1", vs["verifiedZones"])
        self.assertIn("z2", vs["verifiedZones"])
        self.assertIsNone(vs["fullPageVerifiedRevision"])

        invalidate_visual_state(vs)
        self.assertEqual(vs["implRevision"], 1)
        self.assertEqual(vs["verifiedZones"], {})

    async def test_budget_soft_land_keeps_incomplete_and_preserves_in_progress_todo(self):
        run = {
            "runId": "r1",
            "kind": "agent",
            "mode": "craft",
            "settled": True,
            "settleReason": "单次任务执行轮数即将达到上限",
            "settleReasonCode": "budget_requests",
            "stopReason": "budget_soft_land",
            "todos": [
                {"id": "1", "title": "Zone A", "status": "done"},
                {"id": "2", "title": "Zone B", "status": "in_progress"},
            ],
            "visualState": {"active": True, "implRevision": 1, "fullPageVerifiedRevision": None, "verifiedZones": {}},
        }
        chat = {"messages": [{"role": "assistant", "content": "阶段总结", "runId": "r1"}], "traces": []}

        class _StubRuntime:
            async def checkpoint(self):
                pass

        class _StubTools:
            classifications = {}

        class _StubContext:
            def __init__(self):
                self.run = run
                self.chat = chat
                self.runtime = _StubRuntime()
                self.tools = _StubTools()

        async def _stub_loop(_ctx, **_kwargs):
            return {"mutated_page": True, "failed": False}

        sm = PlanExecuteStateMachine(_StubContext(), _stub_loop)
        await sm.run()
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertEqual(run["stopReason"], "budget_soft_land")
        self.assertEqual(run["todos"][1]["status"], "in_progress")

    async def test_verification_submit_rejects_unverified_stale_or_other_page_evidence(self):
        with TemporaryDirectory() as tmp:
            hosts = []

            async def host(method, params):
                hosts.append((method, params))
                if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                    cur = _png_bytes(160, 120, rect=(20, 20, 60, 60))
                    return {
                        "result": {
                            "url": "http://localhost:8080/preview",
                            "pageKey": "page_preview_1",
                            "revision": 1,
                            "content": [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(cur).decode("ascii")}],
                        }
                    }
                return {}

            rt = TaskRuntime(
                type("Cfg", (), {"settings": {"skills": [], "mcp": []}, "secret": AsyncMock()})(),
                type("Mod", (), {})(),
                type("Mcp", (), {"tools": lambda _s: [], "definitions": lambda _s: [], "classifications": lambda _s: {}})(),
                host,
                AsyncMock(),
                AsyncMock(),
                [],
            )
            run = {
                "runId": "run_v1",
                "graphNode": "craft_node",
                "visualState": default_visual_state("prof1", "page_preview_1", 1),
            }
            chat = {
                "id": "chat1",
                "messages": [],
                "traces": [
                    {"id": "call_cmp_1", "runId": "run_v1", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                    {"id": "call_unv_1", "runId": "run_v1", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                ],
            }

            class _FakeSession:
                def __init__(self):
                    self.running = run
                    self.context = type("Ctx", (), {"chat": chat})()
                    self.image_store = {
                        "ref_1": {
                            "b64": base64.b64encode(_png_bytes(160, 120, rect=(20, 20, 60, 60))).decode("ascii"),
                            "version": "ref_1:r1",
                            "tool": "figma_render_preview",
                        }
                    }
                    self.visual_compares = {}
                    self.active_tool_call_id = "call_cmp_1"

                async def checkpoint(self):
                    pass

            sess = _FakeSession()
            reg = rt.make_tools(run, sess)
            compare_fn = reg.entries["browser_visual_compare"][1]
            verify_fn = reg.entries["verification_submit"][1]

            run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["zoneA"]}
            # 1. Unverified evidence must be rejected by verification_submit
            sess.active_tool_call_id = "call_unv_1"
            unv = await compare_fn({"referenceId": "ref_1", "zoneId": "zoneA", "selector": "#a", "targetId": "zoneA", "runtimeVerified": False})
            self.assertEqual(unv["status"], "unverified")
            with self.assertRaises(Exception):
                await verify_fn({
                    "passed": True,
                    "summary": "try unverified",
                    "references": ["call_unv_1"],
                    "zoneId": "zoneA",
                    "compareTraceId": "call_unv_1",
                })

            # 2. Valid compare -> verification_submit succeeds
            sess.active_tool_call_id = "call_cmp_1"
            cmp_res = await compare_fn({"referenceId": "ref_1", "zoneId": "zoneA", "selector": "#a", "targetId": "zoneA"})
            self.assertEqual(cmp_res["status"], "compared")
            ok = await verify_fn({
                "passed": True,
                "summary": "zoneA matched",
                "references": ["call_cmp_1"],
                "zoneId": "zoneA",
                "compareTraceId": "call_cmp_1",
                "referenceId": "ref_1",
                "referenceVersion": "ref_1:r1",
            })
            self.assertTrue(ok["ok"])
            self.assertIn("zoneA", run["visualState"]["verifiedZones"])

            # 3. Stale implRevision -> verification_submit rejects old compareTraceId
            invalidate_visual_state(run["visualState"])
            with self.assertRaises(Exception):
                await verify_fn({
                    "passed": True,
                    "summary": "stale impl",
                    "references": ["call_cmp_1"],
                    "zoneId": "zoneA",
                    "compareTraceId": "call_cmp_1",
                })

            # 4. Different pageKey -> verification_submit rejects
            run["visualState"]["implRevision"] = 0
            run["visualState"]["pageKey"] = "other_page"
            with self.assertRaises(Exception):
                await verify_fn({
                    "passed": True,
                    "summary": "wrong page",
                    "references": ["call_cmp_1"],
                    "zoneId": "zoneA",
                    "compareTraceId": "call_cmp_1",
                })

    async def test_budget_soft_land_without_todos_or_visual_state_marks_incomplete(self):
        run = {
            "runId": "r2",
            "kind": "agent",
            "mode": "craft",
            "settled": True,
            "settleReason": "单次任务执行轮数即将达到上限",
            "settleReasonCode": "budget_requests",
            "stopReason": "budget_soft_land",
            "visualState": {"active": False, "implRevision": 0, "fullPageVerifiedRevision": None, "verifiedZones": {}},
        }
        chat = {"messages": [{"role": "assistant", "content": "达到上限未全部完成", "runId": "r2"}], "traces": []}

        class _StubRuntime:
            async def checkpoint(self):
                pass

        class _StubTools:
            classifications = {}

        class _StubContext:
            def __init__(self):
                self.run = run
                self.chat = chat
                self.runtime = _StubRuntime()
                self.tools = _StubTools()

        async def _stub_loop(_ctx, **_kwargs):
            return {"mutated_page": True, "failed": False}

        sm = PlanExecuteStateMachine(_StubContext(), _stub_loop)
        await sm.run()
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertEqual(run["stopReason"], "budget_soft_land")
        self.assertIn("上限", run.get("outcomeReason", ""))

    async def test_multi_tab_visual_compare_routing_and_same_url_isolation(self):
        from dv_agent.browser_state import RunBrowserState

        hosts = []

        async def host(method, params):
            hosts.append((method, params))
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                req_tab = (params.get("args") or {}).get("tabId") or "tab-a"
                cur = _png_bytes(160, 120, rect=(20, 20, 60, 60))
                return {
                    "tabId": req_tab,
                    "result": {
                        "tabId": req_tab,
                        "url": "http://localhost:8080/same-url",
                        "pageKey": "same_page_key",
                        "revision": 1,
                        "content": [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(cur).decode("ascii")}],
                    },
                }
            return {}

        rt = TaskRuntime(
            type("Cfg", (), {"settings": {"skills": [], "mcp": []}, "secret": AsyncMock()})(),
            type("Mod", (), {})(),
            type("Mcp", (), {"tools": lambda _s: [], "definitions": lambda _s: [], "classifications": lambda _s: {}})(),
            host,
            AsyncMock(),
            AsyncMock(),
            [],
        )
        run = {
            "runId": "run_mt",
            "tabId": "tab-a",
            "graphNode": "craft_node",
            "visualState": default_visual_state("prof1", "same_page_key", 1, tab_id="tab-a"),
        }
        chat = {
            "id": "chat_mt",
            "messages": [],
            "traces": [
                {"id": "cmp_a", "runId": "run_mt", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                {"id": "cmp_b", "runId": "run_mt", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                {"id": "cmp_full", "runId": "run_mt", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
            ],
        }

        class _FakeSession:
            def __init__(self):
                self.running = run
                self.context = type("Ctx", (), {"chat": chat})()
                self.image_store = {
                    "ref_1": {
                        "b64": base64.b64encode(_png_bytes(160, 120, rect=(20, 20, 60, 60))).decode("ascii"),
                        "version": "ref_1:r1",
                        "tool": "figma_render_preview",
                    }
                }
                self.visual_compares = {}
                self.active_tool_call_id = "cmp_a"

            async def checkpoint(self):
                pass

        sess = _FakeSession()
        reg = rt.make_tools(run, sess)
        compare_fn = reg.entries["browser_visual_compare"][1]
        verify_fn = reg.entries["verification_submit"][1]
        bs = RunBrowserState()

        run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["zoneA", "zoneB", "whole"]}
        # 1. Compare and verify zoneA on tab-a
        sess.active_tool_call_id = "cmp_a"
        res_a = await compare_fn({"referenceId": "ref_1", "targetId": "zoneA", "selector": "#zoneA", "zoneId": "zoneA", "tabId": "tab-a"})
        self.assertEqual(res_a["tabId"], "tab-a")
        self.assertEqual(hosts[-1][1]["args"].get("tabId"), "tab-a")
        self.assertNotIn("tabId", hosts[-1][1])
        ok_a = await verify_fn({
            "passed": True,
            "summary": "tab-a zoneA ok",
            "references": ["cmp_a"],
            "zoneId": "zoneA",
            "compareTraceId": "cmp_a",
        })
        self.assertTrue(ok_a["ok"])

        # 2. Switch to tab-b (same URL!) -> tab-a evidence must NOT be accepted for tab-b
        run["tabId"] = "tab-b"
        bs.on_tool_outcome(
            run,
            {},
            "browser_select",
            {"tabId": "tab-b"},
            {"tabId": "tab-b", "url": "http://localhost:8080/same-url", "pageKey": "same_page_key", "revision": 1},
            status="succeeded",
        )
        with self.assertRaises(Exception):
            await verify_fn({
                "passed": True,
                "summary": "reuse tab-a on tab-b",
                "references": ["cmp_a"],
                "zoneId": "zoneA",
                "compareTraceId": "cmp_a",
            })

        # 3. Compare on explicit tab-b sends args.tabId = "tab-b"
        sess.active_tool_call_id = "cmp_b"
        res_b = await compare_fn({"referenceId": "ref_1", "targetId": "zoneB", "selector": "#zoneB", "zoneId": "zoneB", "tabId": "tab-b"})
        self.assertEqual(res_b["tabId"], "tab-b")
        self.assertEqual(hosts[-1][1]["args"].get("tabId"), "tab-b")

        # 4. Switch back to tab-a -> tab-a verifiedZones preserved, and full-page verify records fullPageVerifiedRevision
        run["tabId"] = "tab-a"
        bs.on_tool_outcome(
            run,
            {},
            "browser_tabs",
            {"action": "select", "index": 0},
            {"tabId": "tab-a", "url": "http://localhost:8080/same-url", "pageKey": "same_page_key", "revision": 1},
            status="succeeded",
        )
        self.assertIn("zoneA", run["visualState"]["verifiedZones"])
        sess.active_tool_call_id = "cmp_full"
        await compare_fn({"referenceId": "ref_1", "targetId": "whole", "zoneId": "__full_page__", "tabId": "tab-a"})
        ok_full = await verify_fn({
            "passed": True,
            "summary": "full page ok",
            "references": ["cmp_full"],
            "zoneId": "__full_page__",
            "compareTraceId": "cmp_full",
        })
        self.assertTrue(ok_full["ok"])
        self.assertEqual(run["visualState"]["fullPageVerifiedRevision"], run["visualState"]["implRevision"])

        # 5. Cross-zone rejection: zoneA compareTraceId cannot pass __full_page__ or zoneB verification
        with self.assertRaises(Exception):
            await verify_fn({
                "passed": True,
                "summary": "wrong zone",
                "references": ["cmp_a"],
                "zoneId": "__full_page__",
                "compareTraceId": "cmp_a",
            })
        with self.assertRaises(Exception):
            await verify_fn({
                "passed": True,
                "summary": "wrong zoneB",
                "references": ["cmp_a"],
                "zoneId": "zoneB",
                "compareTraceId": "cmp_a",
            })

        # 6. Updated reference image invalidates old compareTraceId
        sess.image_store["ref_1"]["version"] = "ref_1:r99"
        with self.assertRaises(Exception):
            await verify_fn({
                "passed": True,
                "summary": "stale ref",
                "references": ["cmp_a"],
                "zoneId": "zoneA",
                "compareTraceId": "cmp_a",
            })

    def test_resume_visual_states_uses_real_revisions_and_drops_closed_or_drifted_tabs(self):
        from dv_agent.visual_state import resume_visual_states

        prev_states = {
            "tab-a": {
                "active": True,
                "profileId": "p1",
                "tabId": "tab-a",
                "pageKey": "key_a",
                "pageRevision": 3,
                "implRevision": 1,
                "fullPageVerifiedRevision": 1,
                "verifiedZones": {"z1": {"zoneRevision": 0}},
                "zoneRevisions": {},
            },
            "tab-b": {
                "active": True,
                "profileId": "p1",
                "tabId": "tab-b",
                "pageKey": "key_b",
                "pageRevision": 2,
                "implRevision": 1,
                "fullPageVerifiedRevision": None,
                "verifiedZones": {"z2": {"zoneRevision": 0}},
                "zoneRevisions": {},
            },
            "tab-closed": {
                "active": True,
                "profileId": "p1",
                "tabId": "tab-closed",
                "pageKey": "key_c",
                "pageRevision": 1,
                "implRevision": 1,
                "fullPageVerifiedRevision": None,
                "verifiedZones": {"z3": {"zoneRevision": 0}},
                "zoneRevisions": {},
            },
        }
        # tab-a matches revision=3, tab-b drifted to revision=5, tab-closed missing from live_tabs
        states, current = resume_visual_states(
            prev_states,
            None,
            profile_id="p1",
            active_tab_id="tab-a",
            active_page_key="key_a",
            active_page_revision=3,
            live_tabs=[
                {"id": "tab-a", "url": "https://a.test/", "revision": 3},
                {"id": "tab-b", "url": "https://b.test/", "revision": 5},
            ],
            url_key_fn=lambda u: "key_b" if "b.test" in u else "key_a",
        )
        self.assertIn("tab-a", states)
        self.assertIn("z1", current["verifiedZones"])
        self.assertNotIn("tab-b", states)
        self.assertNotIn("tab-closed", states)

    async def test_unified_completion_gate_blocks_incomplete_visual_or_uncertain_actions(self):
        class _StubRuntime:
            async def checkpoint(self):
                pass

        class _StubTools:
            classifications = {}

        async def _stub_loop(_ctx, **_kwargs):
            return {"mutated_page": False, "failed": False}

        for extra_field, extra_val in (
            ("unresolvedUncertainActions", [{"id": "u1"}]),
            ("browserBlock", {"state": "blocked", "tabId": "t1", "targetUrl": "https://a.test"}),
            ("pendingNavigationTarget", {"requestedUrl": "https://a.test", "landedUrl": "https://login.test"}),
            ("verificationPolicy", {"mode": "visual", "requiredTargetIds": ["pending"]}),
            ("visualStates", {"tab-other": {"active": True, "implRevision": 1, "fullPageVerifiedRevision": None, "verifiedZones": {"z1": {}}}}),
        ):
            run = {"runId": "r_gate", "kind": "agent", "mode": "ask", extra_field: extra_val}
            chat = {"messages": [{"role": "assistant", "content": "已完成", "runId": "r_gate"}], "traces": []}
            ctx = type("Ctx", (), {"run": run, "chat": chat, "runtime": _StubRuntime(), "tools": _StubTools()})()
            sm = PlanExecuteStateMachine(ctx, _stub_loop)
            await sm.run()
            expected = "completed" if extra_field == "visualStates" else "incomplete"
            self.assertEqual(run["executionOutcome"], expected, extra_field)
