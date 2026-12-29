"""Architecture regression & generalization tests for DV-AGENT kernel."""

from __future__ import annotations

import base64
import io
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from dv_agent.browser_tools import register_browser_tools
from dv_agent.errors import AppError
from dv_agent.media import RunMediaBuffer
from dv_agent.plan_control_tools import _normalize_todos_payload
from dv_agent.state_machine import (
    PlanExecuteStateMachine,
    ensure_task_requirement,
    fulfill_task_requirement,
)
from dv_agent.tool_executor import derive_tool_effect, derive_tool_effects
from dv_agent.tool_policy import mcp_classification
from dv_agent.tool_registry import ToolRegistry
from dv_agent.uncertain_action_tools import register_uncertain_action_tools
from dv_agent.visual_state import get_visual_state
from dv_agent.visual_verification import invalidate_visual_states_for_reference, mark_visual_evidence_stale, record_visual_evidence, reopen_stale_visual_todos
from dv_agent.workspace_tools import _IMAGE_CROP_SCHEMA


def _png_b64(width: int = 200, height: int = 120, color=(20, 40, 80), rect=None) -> str:
    img = Image.new("RGB", (width, height), color)
    if rect is not None:
        ImageDraw.Draw(img).rectangle(rect, fill=(255, 190, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class TestKernelGeneralization(unittest.IsolatedAsyncioTestCase):
    def test_architecture_regression_no_business_coupling_in_kernel(self):
        """Ensure generic kernel modules contain no Figma/DataView business branches."""
        kernel_dir = Path(__file__).resolve().parents[1] / "dv_agent"
        generic_modules = (
            "media.py",
            "tool_executor.py",
            "tool_policy.py",
            "workspace_tools.py",
            "state_machine.py",
            "plan_control_tools.py",
            "visual_compare.py",
            "browser_tools.py",
            "parallel.py",
        )
        forbidden = re.compile(r"\b(figma|dataview|fileKey)\b", re.IGNORECASE)
        for filename in generic_modules:
            text = (kernel_dir / filename).read_text(encoding="utf-8")
            matches = forbidden.findall(text)
            self.assertEqual(
                matches,
                [],
                f"Generic kernel module {filename} must not contain business-specific terms: {matches}",
            )

        # image_crop schema exposes only generic coordinate spaces
        self.assertEqual(
            _IMAGE_CROP_SCHEMA["properties"]["coordinateSpace"]["enum"],
            ["pixel", "normalized", "source"],
        )

    def test_mcp_policy_uses_generic_builtin_contract_and_fails_closed(self):
        cfg = {
            "id": "builtin-design-provider",
            "provider": "design-x",
            "builtinTrusted": True,
            "builtinToolClassifications": {
                "read_canvas": "readonly",
                "export_asset": "side_effect",
            },
        }
        self.assertEqual(mcp_classification(cfg, {"name": "read_canvas"}), "readonly")
        self.assertEqual(mcp_classification(cfg, {"name": "export_asset"}), "side_effect")
        self.assertEqual(mcp_classification(cfg, {"name": "undeclared_tool"}), "unknown")
        # Forged builtinToolClassifications without builtinTrusted=True MUST be ignored (fail closed)
        forged = {
            "id": "third-party",
            "provider": "other",
            "builtinToolClassifications": {"read_canvas": "readonly"},
        }
        self.assertEqual(mcp_classification(forged, {"name": "read_canvas"}), "unknown")

    def test_tool_effect_separates_permission_from_delivery_effect(self):
        # MCP filesystem write counts as applied artifact
        fs_eff = derive_tool_effect(
            "mcp_abc_0",
            {"path": "notes.md"},
            "side_effect",
            False,
            protocol="mcp",
            source="mcp:builtin-filesystem",
            original_name="write_file",
            call_id="c1",
        )
        self.assertEqual(fs_eff["type"], "artifact")
        self.assertEqual(fs_eff["status"], "applied")
        self.assertEqual(fs_eff["resourceId"], "notes.md")
        self.assertEqual(fs_eff["evidenceRefs"], ["c1"])

        # Export/download tool with effect_type='read' requires side_effect permission but is non-mutating delivery
        dl_eff = derive_tool_effect(
            "mcp_xyz_1",
            {"resourceId": "1:2"},
            "side_effect",
            False,
            protocol="mcp",
            source="mcp:builtin-design",
            effect_type="read",
            call_id="c2",
        )
        self.assertEqual(dl_eff["type"], "read")
        self.assertEqual(dl_eff["status"], "unchanged")

        # Unknown external MCP tool remains unknown
        unk_eff = derive_tool_effect("mcp_ext_0", {"x": 1}, "unknown", False, protocol="mcp", call_id="c3")
        self.assertEqual(unk_eff["status"], "unknown")

        # MCP explicitly reporting unchanged does not count as applied
        unchanged_eff = derive_tool_effect(
            "mcp_ext_1",
            {"path": "a.txt"},
            "side_effect",
            False,
            result={"unchanged": True},
            protocol="mcp",
            call_id="c3b",
        )
        self.assertEqual(unchanged_eff["status"], "unchanged")

        # Arbitrary JS eval cannot be proven read-only by regex; only trusted Host metadata marks read/unchanged
        comment_eff = derive_tool_effect(
            "browser_evaluate",
            {"script": "// window.sdk.setProps({});\nconst msg = 'addComponent()';\nreturn window.sdk.getLayout();"},
            "side_effect",
            False,
            result={"value": {"ok": True}, "trustedReadOnly": True},
            call_id="c3c",
            tab_id="tab-1",
        )
        self.assertEqual(comment_eff["type"], "read")
        self.assertEqual(comment_eff["status"], "unchanged")

        # Multi-artifact workspace_exec produces separate ToolEffect records for each artifact
        multi_effs = derive_tool_effects(
            "workspace_exec",
            {"code": "pass"},
            "side_effect",
            False,
            result={"artifacts": [{"name": "report.pdf"}, {"name": "summary.xlsx"}]},
            call_id="c_multi",
        )
        self.assertEqual(len(multi_effs), 2)
        self.assertEqual([e["resourceId"] for e in multi_effs], ["report.pdf", "summary.xlsx"])
        self.assertTrue(all(e["type"] == "artifact" and e["status"] == "applied" for e in multi_effs))

        # Untrusted page JS reporting ok: false stays unknown (cannot prove no side effect occurred)
        eval_fail_eff = derive_tool_effect(
            "browser_evaluate",
            {"script": "return window.sdk.setProps({})"},
            "side_effect",
            False,
            result={"value": {"ok": False, "error": "validation failed"}},
            call_id="c4",
            tab_id="tab-1",
        )
        self.assertEqual(eval_fail_eff["status"], "unknown")

    def test_image_resource_non_uniform_source_crop_and_multilevel_transform(self):
        media = RunMediaBuffer()
        # Source resource is 800x400, exported non-uniformly at scaleX=0.5, scaleY=0.25 -> 400x100 image
        media.ingest_tool_result_details(
            "mcp_design_preview",
            "call_1",
            {
                "kind": "original",
                "purpose": "reference",
                "isReference": True,
                "origin": {"provider": "design-x", "resourceId": "doc1:node2", "uri": "https://design.example/doc1"},
                "transform": {"scaleX": 0.5, "scaleY": 0.25, "offsetX": 0, "offsetY": 0},
                "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64(400, 100)}],
            },
            round_idx=1,
        )
        res = media.get_image_resource("call_1")
        self.assertEqual(res["kind"], "original")
        self.assertEqual(res["purpose"], "reference")
        self.assertEqual(res["origin"]["provider"], "design-x")
        self.assertEqual(res["transform"]["scaleX"], 0.5)
        self.assertEqual(res["transform"]["scaleY"], 0.25)

        # Level-1 source-space crop: source (100, 40, 200, 120) -> pixel (50, 10, 100, 30)
        crop1 = media.crop_image("call_1", x=100, y=40, width=200, height=120, coordinate_space="source", round_idx=2)
        self.assertEqual(crop1["kind"], "derived")
        self.assertEqual(crop1["width"], 100)
        self.assertEqual(crop1["height"], 30)
        self.assertEqual(crop1["transform"], {"scaleX": 0.5, "scaleY": 0.25, "offsetX": 100.0, "offsetY": 40.0})

        # Level-2 source-space crop on crop1 using original source coordinates (140, 80, 80, 40)
        crop2 = media.crop_image(crop1["imageId"], x=140, y=80, width=80, height=40, coordinate_space="source", round_idx=3)
        self.assertEqual(crop2["width"], 40)
        self.assertEqual(crop2["height"], 10)
        self.assertEqual(crop2["transform"], {"scaleX": 0.5, "scaleY": 0.25, "offsetX": 140.0, "offsetY": 80.0})
        self.assertEqual(crop2["provenance"]["rootSourceId"], "call_1")

    async def test_visual_regression_screenshot_reference_ambiguous_candidates_and_viewport_target(self):
        media = RunMediaBuffer()
        shot_b64 = _png_b64(200, 120, color=(30, 60, 90))
        media.ingest_tool_result_details(
            "browser_screenshot",
            "shot_1",
            {"tabId": "t1", "content": [{"type": "image", "mimeType": "image/png", "data": shot_b64}]},
            round_idx=1,
        )

        async def host(method, params):
            if method == "tab.state":
                return {"tabId": "t1", "profileId": "p1", "pageKey": "pk-1", "pageRevision": 1, "exists": True, "accessible": True}
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "attachmentId": "obs_shot_2",
                        "url": "https://example.com/app",
                        "pageKey": "pk-1",
                        "pageRevision": 1,
                        "fullPage": False,
                        "captureScope": "viewport",
                        "content": [{"type": "image", "mimeType": "image/png", "data": shot_b64}],
                    },
                }
            return {}

        run = {"runId": "r-vis-reg", "profileId": "p1", "tabId": "t1", "graphNode": "craft_node"}
        chat = {"messages": [], "traces": [{"id": "cmp_vp_1", "runId": "r-vis-reg", "name": "browser_visual_compare", "invocationStatus": "succeeded"}]}
        sess = SimpleNamespace(
            context=SimpleNamespace(chat=chat),
            media=media,
            image_store=media.image_store,
            visual_compares={},
            active_tool_call_id="cmp_vp_1",
            host=host,
            checkpoint=AsyncMock(),
        )
        reg = ToolRegistry()
        register_browser_tools(reg, sess, run, host, [])
        register_uncertain_action_tools(reg, sess, run, ask_user_handler=AsyncMock())

        run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["viewport"]}
        media.bind_image_purpose("browser_screenshot:tab:t1", "reference", target_id="viewport")
        # Promoting browser screenshot explicitly as reference for viewport visual regression succeeds
        cmp_res = await reg.call("browser_visual_compare", {
            "referenceId": "browser_screenshot:tab:t1",
            "targetId": "viewport",
            "targetKind": "viewport",
        })
        self.assertEqual(cmp_res["status"], "compared")
        self.assertEqual(cmp_res["targetKind"], "viewport")
        self.assertEqual(cmp_res["observationId"], "obs_shot_2")
        self.assertTrue(cmp_res["observationVersion"].startswith("obs_shot_2:"))

        # viewport target verification passes without requiring full_page screenshot
        ver_res = await reg.call("verification_submit", {
            "passed": True,
            "summary": "viewport visual regression passed",
            "references": ["cmp_vp_1"],
            "targetKind": "viewport",
            "compareTraceId": "cmp_vp_1",
        })
        self.assertTrue(ver_res["ok"])

        # Multiple ambiguous references without explicit active_reference returns AMBIGUOUS_REFERENCE
        media2 = RunMediaBuffer()
        media2.ingest_direct_attachments([
            {"meta": {"id": "ref_a", "name": "a.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": shot_b64}]},
            {"meta": {"id": "ref_b", "name": "b.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": shot_b64}]},
        ])
        sess2 = SimpleNamespace(
            context=SimpleNamespace(chat=chat),
            media=media2,
            image_store=media2.image_store,
            visual_compares={},
            active_tool_call_id="cmp_amb",
            host=host,
            checkpoint=AsyncMock(),
        )
        reg2 = ToolRegistry()
        register_browser_tools(reg2, sess2, {"runId": "r-amb", "tabId": "t1"}, host, [])
        with self.assertRaises(AppError) as ctx_err:
            await reg2.call("browser_visual_compare", {})
        self.assertEqual(ctx_err.exception.code, "AMBIGUOUS_REFERENCE")
        self.assertEqual(len(ctx_err.exception.data["candidateReferences"]), 2)

    def test_visual_todo_decoupled_from_mutation_and_resource_scoped_requirements(self):
        # Creating a visual todo MUST NOT auto-create a req-mutation requirement
        run = {"runId": "r-inspect", "todos": []}
        _normalize_todos_payload(
            [{"id": "v1", "title": "Inspect page visually", "status": "pending", "verification": "visual"}],
            run,
            [],
        )
        req_kinds = [r["kind"] for r in (run.get("taskRequirements") or [])]
        self.assertIn("verification", req_kinds)
        self.assertNotIn("mutation", req_kinds)

        # Resource-scoped requirement only fulfills when target resourceId matches
        run2 = {"runId": "r-res", "mode": "craft"}
        ensure_task_requirement(
            run2,
            req_id="req-mut-tab1",
            kind="mutation",
            description="Modify tab-1",
            required=True,
            resource_id="tab-1",
        )
        fulfill_task_requirement(run2, "mutation", evidence_ref="call_other", resource_id="tab-2")
        self.assertEqual(run2["taskRequirements"][0]["status"], "pending")
        fulfill_task_requirement(run2, "mutation", evidence_ref="call_tab1", resource_id="tab-1")
        self.assertEqual(run2["taskRequirements"][0]["status"], "fulfilled")

        # Budget soft-land with unfulfilled requirements marks incomplete
        run3 = {
            "runId": "r-budget",
            "mode": "craft",
            "stopReason": "budget_soft_land",
            "settleReason": "已达轮次预算上限",
        }
        ensure_task_requirement(run3, req_id="req-mut", kind="mutation", description="Modify target", required=True)
        ctx = SimpleNamespace(
            run=run3,
            chat={"messages": [{"role": "assistant", "content": "partial"}], "traces": []},
            tools=SimpleNamespace(classifications={}),
            runtime=SimpleNamespace(checkpoint=AsyncMock()),
        )
        sm = PlanExecuteStateMachine(ctx, AsyncMock())
        self.assertFalse(sm._apply_completion_decision(require_answer=True))
        self.assertEqual(run3["executionOutcome"], "incomplete")

    def test_reference_scoped_invalidation_preserves_unrelated_evidence(self):
        run = {"runId": "r-ref-iso", "tabId": "t1"}
        vs1 = get_visual_state(run, "t1", create=True, set_current=True)
        vs1["active"] = True
        vs1["fullPageVerifiedRevision"] = 0
        vs2 = get_visual_state(run, "t2", create=True)
        vs2["active"] = True
        vs2["fullPageVerifiedRevision"] = 0

        ev1 = {"compareTraceId": "cmp_1", "tabId": "t1", "zoneId": "__full_page__", "referenceId": "ref_1"}
        ev2 = {"compareTraceId": "cmp_2", "tabId": "t2", "zoneId": "__full_page__", "referenceId": "ref_2"}
        record_visual_evidence(run, ev1, status="verified")
        record_visual_evidence(run, ev2, status="verified")
        run["todos"] = [
            {"id": "s1", "title": "T1", "status": "done", "verification": "visual", "verificationStatus": "verified", "evidenceId": "cmp_1"},
            {"id": "s2", "title": "T2", "status": "done", "verification": "visual", "verificationStatus": "verified", "evidenceId": "cmp_2"},
        ]

        invalidate_visual_states_for_reference(run, "ref_1")
        mark_visual_evidence_stale(run, reference_id="ref_1")
        reopen_stale_visual_todos(run, reference_id="ref_1")

        self.assertEqual(run["visualEvidence"]["cmp_1"]["status"], "stale")
        self.assertEqual(run["visualEvidence"]["cmp_2"]["status"], "verified")
        self.assertEqual(run["todos"][0]["verificationStatus"], "stale")
        self.assertEqual(run["todos"][1]["verificationStatus"], "verified")
        self.assertIsNone(vs1["fullPageVerifiedRevision"])
        self.assertEqual(vs2["fullPageVerifiedRevision"], 0)

    def test_v3_mcp_asset_default_multi_ref_no_false_invalidation_and_pinned_before_shot(self):
        media = RunMediaBuffer()
        b64_a = _png_b64(120, 80, color=(10, 20, 30))
        b64_b = _png_b64(120, 80, color=(40, 50, 60))
        b64_c = _png_b64(120, 80, color=(70, 80, 90))

        # 1. Ordinary MCP tool returning image without purpose/isReference defaults to 'asset'
        mcp_res = media.ingest_tool_result_details(
            "mcp_generic_asset_0",
            "call_asset",
            {"content": [{"type": "image", "mimeType": "image/png", "data": b64_a}]},
            round_idx=1,
        )
        self.assertEqual(media.effective_purpose("call_asset"), "asset")
        self.assertNotIn("referenceId", mcp_res.cleaned_result)

        # 2. Loading two independent references consecutively does NOT trigger reference_replaced / updated_resource_ids
        r1 = media.ingest_tool_result_details(
            "mcp_design_0",
            "ref_1",
            {"purpose": "reference", "isReference": True, "content": [{"type": "image", "mimeType": "image/png", "data": b64_a}]},
            round_idx=1,
        )
        r2 = media.ingest_tool_result_details(
            "mcp_design_0",
            "ref_2",
            {"purpose": "reference", "isReference": True, "content": [{"type": "image", "mimeType": "image/png", "data": b64_b}]},
            round_idx=2,
        )
        self.assertFalse(r1.reference_replaced)
        self.assertFalse(r2.reference_replaced)
        self.assertEqual(r2.updated_resource_ids, ())
        self.assertIn("ref_1", media.image_store)
        self.assertIn("ref_2", media.image_store)

        # 3. Before-edit screenshot pinned as reference survives page edit invalidation and fresh screenshot!
        shot1 = media.ingest_tool_result_details(
            "browser_screenshot",
            "cap_before",
            {"tabId": "t1", "content": [{"type": "image", "mimeType": "image/png", "data": b64_a}]},
            round_idx=3,
        )
        before_id = shot1.cleaned_result["imageId"]
        media.bind_image_purpose(before_id, "reference", target_id="tgt-regression")
        media.bind_image_purpose(before_id, "observation", target_id="tgt-audit")
        self.assertEqual(media.effective_purpose(before_id, target_id="tgt-regression"), "reference")
        self.assertEqual(media.effective_purpose(before_id, target_id="tgt-audit"), "observation")

        # Invalidate live screenshot slot and capture after-edit screenshot
        media.invalidate_latest_screenshot(tab_id="t1")
        shot2 = media.ingest_tool_result_details(
            "browser_screenshot",
            "cap_after",
            {"tabId": "t1", "content": [{"type": "image", "mimeType": "image/png", "data": b64_c}]},
            round_idx=4,
        )
        after_id = shot2.cleaned_result["imageId"]
        self.assertNotEqual(before_id, after_id)
        self.assertIn(before_id, media.image_store)
        self.assertIn(after_id, media.image_store)

    async def test_v3_two_independent_element_targets_on_same_page_and_stale_reopens_requirement(self):
        media = RunMediaBuffer()
        b64_a = _png_b64(100, 60, color=(20, 40, 80))
        media.ingest_tool_result_details(
            "mcp_design",
            "ref_el",
            {"purpose": "reference", "isReference": True, "content": [{"type": "image", "mimeType": "image/png", "data": b64_a}]},
            round_idx=1,
        )

        async def host(method, params):
            if method == "tab.state":
                return {"tabId": "t1", "profileId": "p1", "pageKey": "pk-multi", "pageRevision": 1, "exists": True, "accessible": True}
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                sel = (params.get("args") or {}).get("selector")
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "url": "https://example.com/multi",
                        "pageKey": "pk-multi",
                        "pageRevision": 1,
                        "captureScope": f"selector:{sel}",
                        "content": [{"type": "image", "mimeType": "image/png", "data": b64_a}],
                    },
                }
            return {}

        run = {"runId": "r-multi-el", "profileId": "p1", "tabId": "t1", "graphNode": "craft_node", "mode": "craft"}
        chat = {
            "messages": [{"role": "assistant", "content": "done"}],
            "traces": [
                {"id": "cmp_el1", "runId": "r-multi-el", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                {"id": "cmp_el2", "runId": "r-multi-el", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
            ],
        }
        sess = SimpleNamespace(
            context=SimpleNamespace(chat=chat),
            media=media,
            image_store=media.image_store,
            visual_compares={},
            active_tool_call_id="cmp_el1",
            host=host,
            checkpoint=AsyncMock(),
        )
        reg = ToolRegistry()
        register_browser_tools(reg, sess, run, host, [])
        register_uncertain_action_tools(reg, sess, run, ask_user_handler=AsyncMock())

        from dv_agent.state_machine import activate_visual_verification_policy
        for target in ("tgt-el-1", "tgt-el-2"):
            activate_visual_verification_policy(run, target_id=target)
        # Compare two independent elements on the same page
        await reg.call("browser_visual_compare", {
            "referenceId": "ref_el",
            "targetId": "tgt-el-1",
            "targetKind": "element",
            "selector": "#card-1",
        })
        sess.active_tool_call_id = "cmp_el2"
        await reg.call("browser_visual_compare", {
            "referenceId": "ref_el",
            "targetId": "tgt-el-2",
            "targetKind": "element",
            "selector": "#card-2",
        })
        self.assertEqual(run["visualTargets"]["tgt-el-1"]["status"], "pending")
        self.assertEqual(run["visualTargets"]["tgt-el-2"]["status"], "pending")

        # Verify only element 1 -> completion gate MUST still block because element 2 is pending!
        await reg.call("verification_submit", {
            "passed": True,
            "summary": "el-1 ok",
            "references": ["cmp_el1"],
            "targetId": "tgt-el-1",
            "targetKind": "element",
            "compareTraceId": "cmp_el1",
        })
        self.assertEqual(run["visualTargets"]["tgt-el-1"]["status"], "verified")
        self.assertEqual(run["visualTargets"]["tgt-el-2"]["status"], "pending")
        sm = PlanExecuteStateMachine(
            SimpleNamespace(run=run, chat=chat, tools=SimpleNamespace(classifications={}), runtime=SimpleNamespace(checkpoint=AsyncMock())),
            AsyncMock(),
        )
        self.assertFalse(sm._apply_completion_decision(require_answer=True))

        # Verify element 2 -> both targets verified -> completion gate passes!
        await reg.call("verification_submit", {
            "passed": True,
            "summary": "el-2 ok",
            "references": ["cmp_el2"],
            "targetId": "tgt-el-2",
            "targetKind": "element",
            "compareTraceId": "cmp_el2",
        })
        self.assertEqual(run["visualTargets"]["tgt-el-2"]["status"], "verified")
        self.assertTrue(sm._apply_completion_decision(require_answer=True))

        # Marking evidence stale reverts target status to 'stale' AND reopens req-visual-verification to 'pending'
        mark_visual_evidence_stale(run, tab_id="t1")
        self.assertEqual(run["visualTargets"]["tgt-el-1"]["status"], "stale")
        ver_req = next(r for r in run["taskRequirements"] if r["id"] == "req-visual-verification")
        self.assertEqual(ver_req["status"], "pending")
        self.assertFalse(sm._apply_completion_decision(require_answer=True))

    def test_phase3_unexecuted_write_branch_and_external_mcp_do_not_forge_applied(self):
        # Defect 1: Unexecuted write branch in browser_eval must NOT be marked applied
        unexec_eff = derive_tool_effect(
            "browser_evaluate",
            {"script": "if (false) { window.sdk.setProps({ a: 1 }); } return { inspected: true };"},
            "side_effect",
            True,
            result={"value": {"inspected": True}},
            call_id="c-unexec",
            tab_id="t1",
        )
        self.assertEqual(unexec_eff["type"], "mutation")
        self.assertEqual(unexec_eff["status"], "unknown")
        self.assertNotIn("evidenceRefs", unexec_eff)

        # Untrusted page JS returning { applied: true } cannot forge applied; stays unknown until read-back
        applied_eff = derive_tool_effect(
            "browser_evaluate",
            {"script": "window.sdk.setProps({ a: 1 }); return { applied: true };"},
            "side_effect",
            True,
            result={"value": {"applied": True}},
            call_id="c-applied",
            tab_id="t1",
        )
        self.assertEqual(applied_eff["status"], "unknown")

        # Defect 2: External MCP side_effect returning bare success without declared effect_type stays unknown
        ext_mcp_eff = derive_tool_effect(
            "mcp_ext_0",
            {"id": "rec-1"},
            "side_effect",
            False,
            result={"ok": True, "message": "accepted"},
            protocol="mcp",
            source="mcp:external-crm",
            call_id="c-ext",
        )
        self.assertEqual(ext_mcp_eff["type"], "mutation")
        self.assertEqual(ext_mcp_eff["status"], "unknown")

    def test_phase3_readonly_eval_query_preserves_visual_verification(self):
        # Defect 3: A read-only browser_eval query must NOT clear active visual verification or screenshots
        from dv_agent.browser_state import RunBrowserState

        media = RunMediaBuffer()
        shot_b64 = _png_b64(120, 80)
        media.ingest_tool_result_details(
            "browser_screenshot",
            "shot_keep",
            {"tabId": "t1", "content": [{"type": "image", "mimeType": "image/png", "data": shot_b64}]},
            round_idx=1,
        )
        run = {
            "runId": "r-ro-eval",
            "tabId": "t1",
            "visualState": {
                "active": True,
                "tabId": "t1",
                "pageKey": "pk1",
                "pageRevision": 1,
                "implRevision": 0,
                "fullPageVerifiedRevision": 0,
                "verifiedZones": {"hero": 0},
                "zoneRevisions": {"hero": 0},
            },
            "visualEvidence": {"cmp-1": {"compareTraceId": "cmp-1", "tabId": "t1", "status": "verified"}},
            "todos": [{"id": "v1", "status": "done", "verification": "visual", "verificationStatus": "verified"}],
        }
        bs = RunBrowserState()
        outcome = bs.on_tool_outcome(
            run,
            {},
            "browser_evaluate",
            {"script": "return { title: document.title, count: document.querySelectorAll('button').length };"},
            {"value": {"title": "App", "count": 3}, "trustedReadOnly": True},
            status="succeeded",
            media=media,
            round_idx=2,
        )
        self.assertFalse(outcome["mutated_page"])
        self.assertEqual(run["visualState"]["implRevision"], 0)
        self.assertEqual(run["visualState"]["fullPageVerifiedRevision"], 0)
        self.assertEqual(run["visualEvidence"]["cmp-1"]["status"], "verified")
        self.assertEqual(run["todos"][0]["status"], "done")
        self.assertIn("browser_screenshot:tab:t1", media.transient_images)

    def test_phase3_two_elements_no_collision_and_same_id_cross_tab_rejected(self):
        from dv_agent.visual_verification import register_or_validate_visual_target

        run = {"runId": "r-tgt-scope"}
        # Defect 4: Two elements on same tab without explicit targetId must get distinct IDs and not collide
        ok1, err1, t1 = register_or_validate_visual_target(
            run,
            target_id=None,
            kind="element",
            tab_id="tab-1",
            zone_id="__full_page__",
            selector="#chart-a",
            reference_id="ref-1",
            reference_version="ref-1:r1",
        )
        ok2, err2, t2 = register_or_validate_visual_target(
            run,
            target_id=None,
            kind="element",
            tab_id="tab-1",
            zone_id="__full_page__",
            selector="#chart-b",
            reference_id="ref-2",
            reference_version="ref-2:r1",
        )
        self.assertTrue(ok1, err1)
        self.assertTrue(ok2, err2)
        self.assertNotEqual(t1["id"], t2["id"])
        self.assertIn("#chart-a", t1["id"])
        self.assertIn("#chart-b", t2["id"])

        # Defect 5: Reusing the same explicit targetId across a different tab MUST be rejected
        ok3, err3, _ = register_or_validate_visual_target(
            run,
            target_id="hero-card",
            kind="element",
            tab_id="tab-1",
            zone_id="__full_page__",
            selector="#hero",
            reference_id="ref-1",
            reference_version="ref-1:r1",
        )
        self.assertTrue(ok3, err3)
        ok4, err4, _ = register_or_validate_visual_target(
            run,
            target_id="hero-card",
            kind="element",
            tab_id="tab-2",
            zone_id="__full_page__",
            selector="#hero",
            reference_id="ref-1",
            reference_version="ref-1:r1",
        )
        self.assertFalse(ok4)
        self.assertIn("跨标签页", err4)

    def test_phase3_missing_required_target_and_requirement_file_a_to_b_reopen(self):
        # Defect 6: Missing required target in verificationPolicy.requiredTargetIds MUST block completion
        run = {
            "runId": "r-req-missing",
            "mode": "craft",
            "verificationPolicy": {"mode": "visual", "requiredTargetIds": ["tgt-a", "tgt-b"]},
            "visualTargets": {
                "tgt-a": {"id": "tgt-a", "status": "verified", "evidenceRef": "ev-a"},
            },
            "visualEvidence": {"ev-a": {"compareTraceId": "ev-a", "status": "verified"}},
        }
        chat = {"messages": [{"role": "assistant", "content": "done"}], "traces": []}
        sm = PlanExecuteStateMachine(
            SimpleNamespace(run=run, chat=chat, tools=SimpleNamespace(classifications={}), runtime=SimpleNamespace(checkpoint=AsyncMock())),
            AsyncMock(),
        )
        self.assertFalse(sm._apply_completion_decision(require_answer=True))

        # Adding and verifying tgt-b satisfies all required targets
        run["visualTargets"]["tgt-b"] = {"id": "tgt-b", "status": "verified", "evidenceRef": "ev-b"}
        run["visualEvidence"]["ev-b"] = {"compareTraceId": "ev-b", "status": "verified"}
        self.assertTrue(sm._apply_completion_decision(require_answer=True))

        # Defect 7: Updating a fulfilled requirement from file A to file B MUST reset status & clear old evidence
        run_ab = {"runId": "r-a-to-b", "mode": "craft"}
        ensure_task_requirement(run_ab, req_id="req-doc", kind="artifact", description="生成文件 A", resource_id="file_a.md")
        fulfill_task_requirement(run_ab, "artifact", resource_id="file_a.md", evidence_ref="call-a")
        self.assertEqual(run_ab["taskRequirements"][0]["status"], "fulfilled")
        self.assertEqual(run_ab["taskRequirements"][0]["evidenceRefs"], ["call-a"])

        # Requirement changes from file A -> file B
        ensure_task_requirement(run_ab, req_id="req-doc", kind="artifact", description="改为生成文件 B", resource_id="file_b.md")
        self.assertEqual(run_ab["taskRequirements"][0]["status"], "pending")
        self.assertEqual(run_ab["taskRequirements"][0]["evidenceRefs"], [])
        sm_ab = PlanExecuteStateMachine(
            SimpleNamespace(run=run_ab, chat=chat, tools=SimpleNamespace(classifications={}), runtime=SimpleNamespace(checkpoint=AsyncMock())),
            AsyncMock(),
        )
        self.assertFalse(sm_ab._apply_completion_decision(require_answer=True))

    def test_phase3_same_image_reload_preserves_version_without_false_invalidation(self):
        # Defect 8: Reloading the exact same image content & metadata via any tool must keep version unchanged
        media = RunMediaBuffer()
        img_b64 = _png_b64(160, 100, color=(40, 80, 120))
        payload = {
            "meta": {"id": "design-ref-1", "name": "ref.png"},
            "kind": "original",
            "purpose": "reference",
            "isReference": True,
            "origin": {"provider": "design-x", "resourceId": "node-1"},
            "content": [{"type": "image", "mimeType": "image/png", "data": img_b64}],
        }
        r1 = media.ingest_tool_result_details("mcp_design_export", "call-1", dict(payload), round_idx=1)
        v1 = media.image_store["design-ref-1"]["version"]
        self.assertFalse(r1.reference_replaced)

        # Reload identical image in round 4 -> version MUST stay identical and NOT trigger replacement
        r2 = media.ingest_tool_result_details("mcp_design_export", "call-2", dict(payload), round_idx=4)
        v2 = media.image_store["design-ref-1"]["version"]
        self.assertEqual(v1, v2)
        self.assertFalse(r2.reference_replaced)

        # Reload with actually changed pixels -> version MUST bump and trigger replacement
        changed_payload = {
            **payload,
            "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64(160, 100, color=(200, 30, 30))}],
        }
        r3 = media.ingest_tool_result_details("mcp_design_export", "call-3", changed_payload, round_idx=5)
        v3 = media.image_store["design-ref-1"]["version"]
        self.assertNotEqual(v1, v3)
        self.assertTrue(r3.reference_replaced)
        self.assertEqual(r3.replaced_reference_ids, ("design-ref-1",))


if __name__ == "__main__":
    unittest.main()
