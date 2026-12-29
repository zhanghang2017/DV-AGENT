"""Regression tests for side-effect-free comparisons and declared verification."""
import base64
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image

from dv_agent.browser_tools import register_browser_tools
from dv_agent.errors import AppError
from dv_agent.state_machine import PlanExecuteStateMachine, get_verification_policy
from dv_agent.tool_registry import ToolRegistry
from dv_agent.visual_state import restore_declared_checks
from dv_agent.visual_compare import compare_pngs, crop_png


def png(color, size=(8, 8)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


HALF = {"x": 0, "y": 0, "width": 4, "height": 8}


class VisualPortability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.run_state = {"runId": "r", "tabId": "a"}
        self.session = SimpleNamespace(
            active_tool_call_id="cmp", visual_compares={}, checkpoint=AsyncMock(),
            image_store={
                name: {"b64": base64.b64encode(png(color)).decode(), "version": "v1", "purpose": "observation"}
                for name, color in (("before", "black"), ("after", "white"))
            })
        self.host = AsyncMock(return_value=self.shot("after"))
        self.registry = ToolRegistry()
        register_browser_tools(self.registry, self.session, self.run_state, self.host, [])
        self.compare = self.registry.entries["browser_visual_compare"][1]

    def shot(self, name, revision=1):
        return {"result": {"tabId": "a", "pageRevision": revision,
                           "content": [{"type": "image", "data": self.session.image_store[name]["b64"]}]}}

    def test_ignored_pixels_are_excluded_from_denominators(self):
        diff = compare_pngs(png("black"), png("white"), ignore_regions=[HALF, HALF])
        self.assertEqual(diff["similarityScore"], 0)
        self.assertEqual(diff["comparedPixelCount"], 32)
        self.assertEqual(diff["ignoredPixelPct"], 50)
        self.assertTrue(all(cell["col"] > 2 for cell in diff["topDiffCells"]))
        with self.assertRaises(ValueError):
            compare_pngs(png("black"), png("white"), ignore_regions=[HALF, {**HALF, "x": 4}])
        with self.assertRaises(ValueError):
            crop_png(png("black"), {**HALF, "x": 8})
        self.assertEqual(compare_pngs(png("white"), png("white"))["similarityScore"], 100)

    async def test_exploration_leaves_required_target_and_reference_alone(self):
        self.run_state.update(verificationPolicy={"mode": "visual", "requiredTargetIds": ["A"]},
                              visualTargets={"A": {"status": "verified", "evidenceRef": "ok"}},
                              visualEvidence={"ok": {"status": "verified"}})
        first = await self.registry.call("image_compare", {"leftImageId": "before", "rightImageId": "after"})
        self.assertEqual(first["similarityScore"], 0)
        self.host.assert_not_awaited()
        result = await self.compare({"referenceId": "before", "selector": "#nav", "runtimeVerified": False})
        self.assertEqual(result["targetKind"], "element")
        self.assertNotIn("converged", result)
        self.assertNotIn("visualStates", self.run_state)
        self.assertEqual(self.session.visual_compares, {})
        self.assertEqual(list(self.run_state["visualTargets"]), ["A"])
        self.assertEqual(list(self.run_state["visualEvidence"]), ["ok"])
        self.assertEqual(self.session.image_store["before"]["purpose"], "observation")
        self.assertFalse(PlanExecuteStateMachine._has_incomplete_visual_state(self.run_state))
        self.run_state["visualTargets"]["A"]["status"] = "stale"
        self.assertTrue(PlanExecuteStateMachine._has_incomplete_visual_state(self.run_state))

    async def test_stability_and_region(self):
        result = await self.compare({"referenceId": "before", "region": HALF, "stabilize": "observe"})
        self.assertEqual(result["stability"], "stable")
        self.assertEqual(result["curSize"], {"width": 4, "height": 8})
        self.assertEqual(self.host.await_count, 2)
        self.assertTrue(self.host.await_args.args[1]["args"]["fullPage"])
        self.assertEqual(get_verification_policy(self.run_state)["mode"], "none")
        self.host.side_effect = [self.shot("before"), self.shot("after"), self.shot("before")]
        result = await self.compare({"referenceId": "before", "stabilize": "observe"})
        self.assertEqual(result["stability"], "unstable")
        self.host.side_effect = [self.shot("before"), self.shot("before", 2)]
        changed = await self.compare({"referenceId": "before", "stabilize": "observe"})
        self.assertEqual(changed["status"], "unverified")
        self.assertIn("变化", changed["reason"])

    async def test_declared_rules_and_preview_source(self):
        self.session.image_store["ref_doc"] = {
            "b64": self.session.image_store["before"]["b64"],
            "version": "v1",
            "tool": "direct_attachment",
            "purpose": "reference",
        }
        self.run_state["todos"] = [{"id": "check", "verification": "visual", "status": "pending",
                                    "requirePreview": True, "previewUrl": "https://example.org/preview"}]
        with self.assertRaises(AppError):
            await self.compare({"referenceId": "ref_doc", "stepId": "check", "ignoreRegions": [HALF]})
        args = {"referenceId": "ref_doc", "stepId": "check", "runtimeVerified": True}
        result = await self.compare(args)
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("visualTargets", self.run_state)
        live = {"tabId": "a", "exists": True, "accessible": True,
                "url": "https://example.org/preview", "pageRevision": 1}
        self.host.side_effect = [self.shot("after"), live]
        result = await self.compare(args)
        self.assertTrue(result["previewVerified"])
        self.assertIn("cmp", self.run_state["visualEvidence"])
        self.assertTrue(PlanExecuteStateMachine._has_incomplete_visual_state(self.run_state))

    def test_resume_requires_declared_targets_and_matching_identity(self):
        previous = {"visualResume": {"profileId": "p", "requiredTargetIds": ["A"],
            "targets": {"A": {"tabId": "a", "status": "verified", "evidenceRef": "e"},
                        "B": {"tabId": "a", "status": "pending"}},
            "evidence": {"e": {"targetId": "A", "tabId": "a", "status": "verified",
                               "pageKey": "page", "pageRevision": 4, "implRevision": 1}}}}
        state = {"active": True, "tabId": "a", "pageKey": "page", "pageRevision": 4, "implRevision": 1}
        self.run_state["visualStates"] = {"a": state}
        restore_declared_checks(self.run_state, previous, "another-profile")
        self.assertNotIn("verificationPolicy", self.run_state)
        restore_declared_checks(self.run_state, previous, "p")
        self.assertEqual(list(self.run_state["visualTargets"]), ["A"])
        self.assertFalse(PlanExecuteStateMachine._has_incomplete_visual_state(self.run_state))
        state["pageRevision"] += 1
        restore_declared_checks(self.run_state, previous, "p")
        self.assertTrue(PlanExecuteStateMachine._has_incomplete_visual_state(self.run_state))
        self.assertEqual(self.run_state["visualEvidence"]["e"]["status"], "stale")
