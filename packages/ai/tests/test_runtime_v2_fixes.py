"""Comprehensive verification tests for Run 3bfe226d architectural runtime fixes."""

from __future__ import annotations

import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.artifact_receipts import restore_image_reference
from dv_agent.browser_state import RunBrowserState
from dv_agent.compact import (
    USER_FACTS_VERSION,
    compact_history,
    extract_user_facts,
    render_user_facts,
)
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.media import RunMediaBuffer
from dv_agent.model import request_config_fingerprint
from dv_agent.model_service import ModelRequestService
from dv_agent.react_context import ContextService
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.tool_policy import is_deferred_tool
from dv_agent.tool_registry import ToolRegistry


def _png_b64(tag: str) -> str:
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + tag.encode("utf-8")).decode("ascii")


class RuntimeV2FixesTests(unittest.IsolatedAsyncioTestCase):
    # ------------------------------------------------------------------
    # 1. Versioned user facts independent of LLM summary
    # ------------------------------------------------------------------
    async def test_user_facts_override_semantics_ask_user_filtering_and_two_compactions(self):
        class FakeModel:
            def __init__(self):
                self.prompts = []

            async def complete(self, cfg, key, messages, tools, delta):
                self.prompts.append(messages[-1]["content"])
                return {"role": "assistant", "content": "## 已完成操作与观察结果\n完成了布局探查"}

        model = FakeModel()
        chat = {
            "id": "chat-facts",
            "messages": [
                {"id": "m0", "role": "user", "runId": "r1", "content": "先按蓝色主题实现模块 " + ("a" * 800)},
                {
                    "role": "assistant",
                    "runId": "r1",
                    "content": None,
                    "tool_calls": [
                        {"id": "ask_ok", "type": "function", "function": {"name": "ask_user", "arguments": json.dumps({"questions": [{"id": "q1", "question": "是否允许新增子组件"}]})}},
                        {"id": "ask_cancel", "type": "function", "function": {"name": "ask_user", "arguments": json.dumps({"questions": [{"id": "q2", "question": "配色方案"}]})}},
                    ],
                },
                {"id": "t_ok", "role": "tool", "runId": "r1", "tool_call_id": "ask_ok", "content": json.dumps({"answers": [{"id": "q1", "selectedLabels": ["允许新增子组件"]}]})},
                {"id": "t_cancel", "role": "tool", "runId": "r1", "tool_call_id": "ask_cancel", "content": json.dumps({"cancelled": True, "answers": []})},
                {"id": "rt_synth", "role": "user", "origin": "runtime", "content": "[执行反馈] 合成提示不应入事实"},
                {"id": "m1", "role": "user", "runId": "r2", "content": "更正：改成暗黑主题并允许新建子组件 " + ("b" * 800)},
                {"role": "assistant", "runId": "r2", "content": "已收到更正 " + ("c" * 800)},
                {"id": "m2", "role": "user", "runId": "r3", "content": "继续执行第三轮"},
            ],
            "traces": [],
        }

        # Compaction #1
        hist1, changed1 = await compact_history(chat, {"role": "system", "content": "sys"}, model, {"contextWindow": 8192}, "k", manual=True)
        self.assertTrue(changed1)
        facts1 = chat["compact"]["userFacts"]
        self.assertEqual(facts1["version"], USER_FACTS_VERSION)
        rec_ids = [r["id"] for r in facts1["records"]]
        self.assertIn("m0", rec_ids)
        self.assertIn("t_ok", rec_ids)
        self.assertIn("m1", rec_ids)
        self.assertNotIn("t_cancel", rec_ids)
        self.assertNotIn("rt_synth", rec_ids)
        # Override semantics: chronological order + explicit override statement
        top_msg = hist1[0]["content"]
        self.assertIn("后续用户修正或补充覆盖先前冲突要求", top_msg)
        self.assertLess(top_msg.index("先按蓝色主题实现模块"), top_msg.index("更正：改成暗黑主题并允许新建子组件"))
        self.assertNotIn("配色方案", top_msg)
        # Summary prompt strips model authority to fabricate user constraints
        self.assertIn("禁止在摘要中重写、总结或推断“用户约束/禁止项”", model.prompts[0])

        # Compaction #2 after adding another turn — deduplicates by message ID
        chat["messages"].extend([
            {"role": "assistant", "runId": "r3", "content": "第三轮处理结果 " + ("d" * 1200)},
            {"id": "m3", "role": "user", "runId": "r4", "content": "第四轮验收"},
        ])
        hist2, changed2 = await compact_history(chat, {"role": "system", "content": "sys"}, model, {"contextWindow": 8192}, "k", manual=True)
        self.assertTrue(changed2)
        rec_ids2 = [r["id"] for r in chat["compact"]["userFacts"]["records"]]
        self.assertEqual(len(rec_ids2), len(set(rec_ids2)))
        self.assertIn("m2", rec_ids2)
        self.assertIn("继续执行第三轮", hist2[0]["content"])

    async def test_legacy_summary_with_fabricated_constraint_rebuilds_facts_on_resume_and_omits_duplicate_excerpt(self):
        chat = {
            "id": "chat-legacy",
            "messages": [
                {"id": "u0", "role": "user", "runId": "r-res", "content": "实现 RISE 品牌竞争力模块"},
                {"role": "assistant", "runId": "r-res", "content": "探查完成"},
                {"role": "assistant", "runId": "r-res", "content": "准备继续"},
            ],
            "compact": {
                "upto": 2,
                "summary": "旧摘要含伪造约束：用户只允许修改已有组件，不能新建组件",
            },
            "traces": [],
        }
        registry = ToolRegistry()
        service = ContextService()
        run = {"runId": "r-res", "mode": "craft", "metrics": {"modelRequests": 1}}
        ledger = ExecutionLedger(run, {})
        rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock())
        ctx = RunContext(run, chat, {"contextWindow": 131072}, "", registry, rt)
        media = RunMediaBuffer()

        step = await service.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=None, media=media,
            system={"role": "system", "content": "sys"}, workflow=None, final_reply=False,
            soft_land_reason=None, total_tool_rounds=1, tool_counts={}, node_prompt="",
            tool_filter=None, pending_feedback=None,
        )
        # Rebuilt versioned userFacts directly from raw messages[:2]
        self.assertEqual(chat["compact"]["userFacts"]["version"], USER_FACTS_VERSION)
        self.assertEqual(chat["compact"]["userFacts"]["records"][0]["text"], "实现 RISE 品牌竞争力模块")
        # Rendered chronologically above old summary, and no duplicate trailing [本轮原始需求摘录]
        joined = "\n".join(str(m.get("content") or "") for m in step.model_messages)
        self.assertIn("实现 RISE 品牌竞争力模块", step.model_messages[1]["content"])
        self.assertNotIn("[本轮原始需求摘录]", joined)

    def test_render_user_facts_marks_omissions_explicitly_under_tight_budget(self):
        messages = [{"id": f"m{i}", "role": "user", "runId": "r1", "content": f"需求{i} " + ("x" * 180)} for i in range(10)]
        facts = extract_user_facts(messages, upto=10)
        rendered, truncated, omitted = render_user_facts(facts, max_chars=700)
        self.assertTrue(truncated)
        self.assertGreater(len(omitted), 0)
        self.assertIn("已按上下文预算省略", rendered)
        self.assertIn("m0", rendered)
        self.assertIn("需求9", rendered)

    # ------------------------------------------------------------------
    # 2. Screenshot history degradation, independent alias index, and reload
    # ------------------------------------------------------------------
    async def test_screenshot_demotes_to_history_with_independent_alias_index_and_gc_and_reload(self):
        media = RunMediaBuffer()
        browser_state = RunBrowserState()
        run = {
            "runId": "r-img",
            "chatId": "c-img",
            "profileId": "p-1",
            "tabId": "tab-1",
            "visualState": {"active": True, "tabId": "tab-1", "pageKey": "k1", "pageRevision": 1, "implRevision": 0, "fullPageVerifiedRevision": 1, "verifiedZones": {"z1": 1}, "zoneRevisions": {"z1": 1}},
            "visualStates": {},
        }
        run["visualStates"]["tab-1"] = run["visualState"]

        shot = {
            "source": "official_playwright_mcp",
            "tool": "browser_take_screenshot",
            "tabId": "tab-1",
            "pageRevision": 1,
            "attachmentId": "att-shot-1",
            "resources": [{"resourceId": "res-uuid-1", "version": 1, "name": "designer.png", "mimeType": "image/png"}],
            "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64("shot-1")}],
        }
        media.ingest_tool_result("browser_take_screenshot", "call_s1", shot, round_idx=1)
        # Alias lives in dedicated image_aliases, NOT slot_to_resource
        self.assertIn("res-uuid-1", media.image_aliases)
        self.assertNotIn("res-uuid-1", media.slot_to_resource)
        self.assertIsNotNone(media.resolve_image_for_read("res-uuid-1"))

        # browser_evaluate invalidates visualState (Fail-Closed) AND demotes screenshot to history reference
        browser_state.on_tool_outcome(
            run, {}, "browser_evaluate", {"function": "() => 1"}, {"ok": True},
            status="succeeded", media=media, round_idx=2,
        )
        self.assertIsNone(run["visualState"]["fullPageVerifiedRevision"])
        self.assertEqual(run["visualState"]["verifiedZones"], {})
        self.assertNotIn("browser_screenshot:tab:tab-1", media.transient_images)
        self.assertIn("browser_screenshot:history:tab-1", media.transient_images)
        # Image store & alias survive demotion; visual context explicitly marks it stale/non-verifiable
        self.assertIsNotNone(media.resolve_image_for_read("res-uuid-1"))
        vmsg = media.build_visual_context_message()
        label_texts = " ".join(p["text"] for p in vmsg["content"] if p.get("type") == "text")
        self.assertIn("历史页面参考截图 - 已过时，不可作为当前视觉验收依据", label_texts)
        self.assertIn("tab-1", label_texts)

        # Navigation clears live and historical slots on that tab (no cross-page screenshot leakage)
        browser_state.on_tool_outcome(
            run, {}, "browser_navigate", {"url": "https://other.test"}, {"url": "https://other.test", "revision": 2},
            status="succeeded", media=media, round_idx=3,
        )
        self.assertNotIn("browser_screenshot:history:tab-1", media.transient_images)

        # Bounded GC evicts old unpinned screenshots AND synchronously clears their aliases
        for i in range(2, 18):
            s = {
                "tabId": "tab-1",
                "pageRevision": i,
                "attachmentId": f"att-shot-{i}",
                "resources": [{"resourceId": f"res-uuid-{i}", "version": 1, "mimeType": "image/png"}],
                "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64(f"shot-{i}")}],
            }
            media.ingest_tool_result("browser_take_screenshot", f"call_s{i}", s, round_idx=i)
        self.assertNotIn("att-shot-1", media.image_store)
        self.assertNotIn("res-uuid-1", media.image_aliases)

        # Cache miss reloads persisted image via unified resource.read, and propagates scope denial
        session = SimpleNamespace(media=media, context=SimpleNamespace(chat={"id": "c-img"}))

        async def host_ok(method, payload):
            self.assertEqual(method, "resource.read")
            self.assertEqual(payload["resourceId"], "res-uuid-1")
            return {
                "ref": {"resourceId": "res-uuid-1", "version": 1, "name": "designer.png", "mimeType": "image/png"},
                "descriptor": {"provider": "playwright_output", "name": "designer.png", "version": 1},
                "dataBase64": _png_b64("rehydrated"),
                "mimeType": "image/png",
            }

        await restore_image_reference(session, run, host_ok, "res-uuid-1")
        self.assertIn("res-uuid-1", media.image_store)

        async def host_forbidden(method, payload):
            raise RuntimeError("无权访问其他身份或会话的资源")

        with self.assertRaises(AppError) as err_ctx:
            await restore_image_reference(session, run, host_forbidden, "res-other-profile")
        self.assertEqual(err_ctx.exception.code, "PERMISSION_DENIED")

    # ------------------------------------------------------------------
    # 3. Batch progress decoupled from mutated_page, denoised fingerprints, post-write stagnation
    # ------------------------------------------------------------------
    async def test_readonly_eval_and_duplicate_screenshots_stagnate_even_after_write(self):
        ledger = ExecutionLedger({"runId": "r-prog", "metrics": {}}, {})

        # Wrapper noise stripped: different Playwright code & nonce, identical ### Result -> same fingerprint
        res_a = {
            "source": "official_playwright_mcp",
            "tool": "browser_evaluate",
            "runId": "r1",
            "pageRevision": 1,
            "contentHash": "hash-diff-1",
            "content": [{"type": "text", "text": '### Result\n{"count": 8}\n### Ran Playwright code\n```js\nawait page.evaluate(() => 1)\n```'}],
        }
        res_b = {
            "source": "official_playwright_mcp",
            "tool": "browser_evaluate",
            "runId": "r1",
            "pageRevision": 2,
            "contentHash": "hash-diff-2",
            "content": [{"type": "text", "text": '### Result\n{"count": 8}\n### Ran Playwright code\n```js\nawait page.evaluate(() => 2)\n```'}],
        }
        self.assertTrue(ledger.evaluate_call_evidence("browser_evaluate", res_a))
        self.assertFalse(ledger.evaluate_call_evidence("browser_evaluate", res_b))

        # Duplicate screenshots with different filenames deduplicate via imageContentHash
        shot_a = {"tool": "browser_take_screenshot", "filename": "a.png", "imageContentHash": "deadbeef12345678", "content": [{"type": "text", "text": "- [Screenshot of viewport](a.png)"}]}
        shot_b = {"tool": "browser_take_screenshot", "filename": "b.png", "imageContentHash": "deadbeef12345678", "content": [{"type": "text", "text": "- [Screenshot of viewport](b.png)"}]}
        self.assertTrue(ledger.evaluate_call_evidence("browser_take_screenshot", shot_a))
        self.assertFalse(ledger.evaluate_call_evidence("browser_take_screenshot", shot_b))

        # Repeated screenshot failures ignore filename in _call_key
        k1 = ledger._call_key("browser_take_screenshot", {"scale": "css", "filename": "chk1.png"})
        k2 = ledger._call_key("browser_take_screenshot", {"scale": "css", "filename": "chk2.png"})
        self.assertEqual(k1, k2)

        # Confirmed write sets has_mutated=True, but subsequent 6 no-progress batches STILL trigger replan (3) & stagnation_blocked (6)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["artifact_write"]))
        self.assertTrue(ledger.has_mutated)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_evaluate"], uncertain_side_effect=True))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_take_screenshot"]))
        self.assertEqual(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_take_screenshot"]), "replan")
        # Waiting batch does not break or increment stagnation
        self.assertIsNone(ledger.record_batch_progress(progress_kind="waiting", tool_names=["ask_user"]))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_evaluate"]))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_evaluate"]))
        self.assertEqual(ledger.record_batch_progress(progress_kind="no_progress", tool_names=["browser_evaluate"]), "stagnation_blocked")
        self.assertTrue(ledger.stagnation_blocked)

    # ------------------------------------------------------------------
    # 4. Invariant config, artifact_list non-deferred, MCP unwrap threshold, attribution fingerprints
    # ------------------------------------------------------------------
    async def test_mcp_unwrap_inline_threshold_and_deferred_policy_and_config_fingerprints(self):
        # artifact_list is non-deferred; heavy tools remain deferred
        self.assertFalse(is_deferred_tool("artifact_list"))
        self.assertTrue(is_deferred_tool("workspace_exec"))
        self.assertTrue(is_deferred_tool("browser_drag"))

        # Request config fingerprint is deterministic and never includes API keys
        cfg = {"model": "m1", "baseURL": "https://ark.example/v3", "reasoningEffort": "medium"}
        fp1 = request_config_fingerprint(cfg)
        fp2 = request_config_fingerprint({**cfg, "reasoningEffort": "low"})
        self.assertNotEqual(fp1, fp2)

        # Pure-text MCP payload of ~10,800 chars (double-escaped > 13,000 chars) stays inline without offloading
        registry = ToolRegistry()
        # JSON string with lots of quotes so json.dumps(envelope) > 12000 while unwrapped text < 12000
        inner_json = json.dumps({"items": [{"k": "val", "t": "x" * 10} for _ in range(310)]}, ensure_ascii=False)
        self.assertLess(len(inner_json), 12000)
        envelope = {"content": [{"type": "text", "text": inner_json}], "isError": False}
        self.assertGreater(len(json.dumps(envelope, ensure_ascii=False)), 12000)

        registry.register(
            {"type": "function", "function": {"name": "mcp_figma_read", "parameters": {"type": "object", "properties": {}}}},
            AsyncMock(return_value=envelope),
            protocol="mcp",
            classification="readonly",
            deferred=False,
        )
        saved_calls = []

        async def host(method, params):
            if method == "toolResult.save":
                saved_calls.append(params)
                return {"ref": "ref-x", "totalChars": len(params["content"])}
            return {}

        rounds = 0

        async def complete(config, key, messages, tools, delta, **kwargs):
            nonlocal rounds
            rounds += 1
            if rounds == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "mcp_figma_read", "arguments": "{}"}}]}
            return {"role": "assistant", "content": "ok"}

        run = {"runId": "r-mcp", "tabId": "t1"}
        chat = {"id": "c-mcp", "messages": [{"role": "user", "content": "read figma"}], "traces": []}
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), model=SimpleNamespace(complete=complete), checkpoint=AsyncMock(), event=AsyncMock(), host=host)
        await AgentExecutor().execute(RunContext(run, chat, cfg, "secret-key-should-not-leak", registry, rt))

        # Stayed inline! No toolResult.save call!
        self.assertEqual(len(saved_calls), 0)
        tool_msg = next(m for m in chat["messages"] if m.get("role") == "tool")
        self.assertEqual(json.loads(tool_msg["content"]), json.loads(inner_json))
        self.assertLessEqual(len(tool_msg["content"]), len(inner_json))
        # Attribution fingerprints present on modelRequests and never leak key
        self.assertGreaterEqual(len(run["modelRequests"]), 2)
        for req in run["modelRequests"]:
            self.assertTrue(req.get("requestConfigFingerprint"))
            self.assertTrue(req.get("toolsFingerprint"))
            self.assertTrue(req.get("projectionFingerprint"))
            self.assertNotIn("secret-key-should-not-leak", json.dumps(req))

    async def test_cleanup_latent_bug_fixes(self):
        from dv_agent.tool_registry import _browser_op_scope_for_tool
        from dv_agent.workspace_tools import register_workspace_tools

        # 1. RunMediaBuffer.clear() clears image_aliases as well
        media = RunMediaBuffer()
        media.image_store["img-1"] = {"id": "img-1", "version": "img-1:v1", "b64": _png_b64("a"), "mimeType": "image/png"}
        media.register_image_alias("res-alias-1", "img-1", "img-1:v1")
        self.assertEqual(media.resolve_alias("res-alias-1"), "img-1")
        media.clear()
        self.assertEqual(media.resolve_alias("res-alias-1"), "res-alias-1")
        self.assertEqual(media.image_aliases, {})

        # 2. _browser_op_scope_for_tool maps side_effect browser tools without capabilities to "interact"
        reg = ToolRegistry()
        reg.register(
            {"type": "function", "function": {"name": "browser_custom_action", "parameters": {"type": "object", "properties": {}}}},
            AsyncMock(return_value={"ok": True}),
            classification="side_effect",
        )
        self.assertEqual(_browser_op_scope_for_tool(reg, "browser_custom_action"), "interact")

        # 3. artifact_submit accepts resourceRef without requiring name
        captured = []

        async def fake_host(method, payload):
            captured.append((method, payload))
            if method == "artifact.submit":
                return {
                    "id": "rec-1",
                    "name": "res-out.png",
                    "sourceName": "res-out.png",
                    "digest": "a" * 64,
                    "previewUrl": "artifact://chat/c1/res-out.png",
                    "sizeBytes": 12,
                }
            if method == "artifact.list":
                return []
            return {}

        run = {"runId": "r-sub", "deliverables": [{"id": "d1", "requirement": "png", "required": True}]}
        session = SimpleNamespace(execution=None, checkpoint=AsyncMock(), context=None)
        ws_reg = ToolRegistry()
        register_workspace_tools(ws_reg, session, run, fake_host, SimpleNamespace(settings={"skills": []}))
        res = await ws_reg.call("artifact_submit", {"id": "d1", "resourceRef": {"resourceId": "res-1", "version": 1}})
        self.assertEqual(res["id"], "rec-1")
        self.assertEqual(captured[0][0], "artifact.submit")
        self.assertEqual(captured[0][1]["resourceRef"], {"resourceId": "res-1", "version": 1})

    # ------------------------------------------------------------------
    # 5. Run 2be65e7c systemic fixes (P0-0 through P2-6)
    # ------------------------------------------------------------------
    def test_phase_stable_reasoning_step_down_with_hysteresis(self):
        from dv_agent.model import resolve_step_model_config

        cfg = {"model": "m1", "baseURL": "https://ark.example/v3", "reasoningEffort": "medium"}
        # Initial turn & plan_node preserve configured effort
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="craft_node", node_rounds=0)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="plan_node", node_rounds=2)["reasoningEffort"],
            "medium",
        )
        # Routine craft turns step down to low even after a single recoverable failure (hysteresis)
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="craft_node", node_rounds=1, last_failed=False)["reasoningEffort"],
            "low",
        )
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="craft_node", node_rounds=2, last_failed=True)["reasoningEffort"],
            "low",
        )
        # Escalate back only on repeat failure warning or stagnation replan
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="craft_node", node_rounds=2, has_repeat_warning=True)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            resolve_step_model_config(cfg, graph_node="craft_node", node_rounds=2, needs_replan=True)["reasoningEffort"],
            "medium",
        )
        # Respect explicit adaptiveReasoning=False
        opt_out = {**cfg, "adaptiveReasoning": False}
        self.assertEqual(
            resolve_step_model_config(opt_out, graph_node="craft_node", node_rounds=3)["reasoningEffort"],
            "medium",
        )

    def test_resource_read_and_list_are_readonly(self):
        from dv_agent.tool_policy import builtin_classification

        self.assertEqual(builtin_classification("resource_read"), "readonly")
        self.assertEqual(builtin_classification("resource_list"), "readonly")

    async def test_embedded_mcp_reference_not_evicted_by_asset_and_file_read_dedup(self):
        import tempfile
        from pathlib import Path
        from dv_agent.browser_tools import register_browser_tools

        media = RunMediaBuffer()
        # 1. figma_render_preview embeds purpose="reference" inside content[0].text JSON
        preview_res = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({
                        "fileKey": "FK1",
                        "nodeId": "1:2",
                        "purpose": "reference",
                        "isReference": True,
                        "origin": {"provider": "figma", "fileKey": "FK1", "nodeId": "1:2", "scale": 0.5},
                    }),
                },
                {"type": "image", "mimeType": "image/png", "data": _png_b64("design-ref")},
            ]
        }
        media.ingest_tool_result("mcp_figma_preview", "call_ref", preview_res, round_idx=1)
        self.assertIn("active_reference:call_ref", media.transient_images)
        self.assertEqual(media.effective_purpose("call_ref"), "reference")

        # 2. figma_download_image registers asset (purpose="asset", isReference=False) and does NOT evict reference
        with tempfile.TemporaryDirectory() as tmpdir:
            icon_path = Path(tmpdir) / "icon.png"
            icon_path.write_bytes(base64.b64decode(_png_b64("icon-1")))
            media.ingest_tool_result(
                "mcp_figma_export",
                "call_exp",
                {
                    "filename": "icon.png",
                    "path": str(icon_path),
                    "purpose": "asset",
                    "isReference": False,
                    "origin": {"provider": "figma", "fileKey": "FK1", "nodeId": "20:10", "scale": 2},
                },
                round_idx=2,
            )
            host_calls = []

            async def fake_host(method, payload, **kwargs):
                host_calls.append((method, payload))
                return {
                    "tabId": "t1",
                    "result": {
                        "meta": {"id": "host-uuid-1", "name": "icon.png", "mimeType": "image/png", "width": 20, "height": 20},
                        "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64("icon-1")}],
                    },
                }

            session = SimpleNamespace(media=media, context=SimpleNamespace(chat={"id": "c1"}, tab_context=None))
            run = {"runId": "r1", "chatId": "c1", "tabId": "t1"}
            reg = ToolRegistry()
            register_browser_tools(
                reg,
                session,
                run,
                fake_host,
                [{"type": "function", "function": {"name": "readImage", "parameters": {"type": "object", "properties": {}}}}],
            )
            # First file read calls host, attaches path, registers asset without evicting active_reference
            first = await reg.call("readImage", {"source": {"type": "file", "path": str(icon_path)}})
            media.ingest_tool_result("readImage", "call_ri_1", first, round_idx=3)
            self.assertEqual(len(host_calls), 1)
            self.assertEqual(first["path"], str(icon_path))
            self.assertEqual(first["purpose"], "asset")
            self.assertFalse(first["isReference"])
            self.assertIn("active_reference:call_ref", media.transient_images)

            # Second file read on unchanged file hits resolve_file_for_read with zero extra host calls!
            second = await reg.call("readImage", {"source": {"type": "file", "path": str(icon_path)}})
            self.assertEqual(len(host_calls), 1)
            self.assertEqual(second["imageId"], "host-uuid-1")
            self.assertTrue(second["deduplicatedInContext"])

        # 3. Screenshot loaded under browser_screenshot:tab:t1 reports deduplicatedInContext=True
        media.ingest_tool_result(
            "browser_take_screenshot",
            "call_shot",
            {
                "tabId": "t1",
                "attachmentId": "att-shot-dedup",
                "content": [{"type": "image", "mimeType": "image/png", "data": _png_b64("shot")}],
            },
            round_idx=4,
        )
        resolved_shot = media.resolve_image_for_read("att-shot-dedup")
        self.assertIsNotNone(resolved_shot)
        self.assertTrue(resolved_shot["deduplicatedInContext"])

    async def test_summary_excerpt_6000_neutral_and_checkpoint_payload_forwarding(self):
        from dv_agent.compact import _prepare_messages_for_summary
        from dv_agent.runtime import RunSession

        # 5500-char tool result stays completely intact under 6000-char default
        mid_body = "x" * 5500
        msgs_mid = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "mcp_figma_frame", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": mid_body},
        ]
        prep_mid = _prepare_messages_for_summary(msgs_mid)
        self.assertEqual(prep_mid[1]["content"], mid_body)

        # 9000-char tool result keeps head+tail with neutral marker and omits resultRef hint when absent
        long_body = ("HEAD_" * 1000) + ("MID_" * 800) + ("TAIL_END" * 200)
        msgs_long = [
            {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "mcp_figma_frame", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": long_body},
        ]
        prep_long = _prepare_messages_for_summary(msgs_long)
        out = prep_long[1]["content"]
        self.assertTrue(out.startswith("HEAD_"))
        self.assertTrue(out.endswith("TAIL_END"))
        self.assertIn("主对话此前已完整读取", out)
        self.assertNotIn("resultRef=", out)

        # RunSession.checkpoint() pops _checkpointPayload & _expectedHistoryDigest and forwards at top level
        sent = []

        async def fake_host(method, payload):
            sent.append((method, payload))
            return {"sequence": payload["sequence"]}

        runtime_stub = SimpleNamespace(
            host=fake_host,
            config=SimpleNamespace(settings={}, secret=AsyncMock(return_value="")),
            model=None,
            mcp=None,
            changed=AsyncMock(),
            builtin_skills=[],
        )
        run = {"runId": "r-cp", "chatId": "chat-cp", "status": "running", "messageStartIndex": 0}
        sess = RunSession(runtime_stub, run)
        chat = {
            "id": "chat-cp",
            "messages": [{"role": "user", "content": "hi"}],
            "traces": [],
            "_checkpointPayload": {"summarySegments": [{"startMsg": 0, "endMsg": 1, "text": "ok"}]},
            "_expectedHistoryDigest": "abc123",
        }
        sess.context = SimpleNamespace(chat=chat)
        await sess.checkpoint()
        self.assertEqual(len(sent), 1)
        method, payload = sent[0]
        self.assertEqual(method, "run.checkpoint")
        self.assertEqual(payload["expectedHistoryDigest"], "abc123")
        self.assertIn("summarySegments", payload["checkpointPayload"])
        self.assertNotIn("_checkpointPayload", payload["chat"])
        self.assertNotIn("_expectedHistoryDigest", payload["chat"])
        self.assertNotIn("_checkpointPayload", chat)
        self.assertNotIn("_expectedHistoryDigest", chat)

    async def test_ask_user_barrier_skips_trailing_calls_in_same_batch(self):
        from dv_agent.browser_state import RunBrowserState
        from dv_agent.tool_executor import ToolExecutionService

        called = []

        async def ask_handler(args):
            called.append("ask_user")
            return {"answered": True, "answers": [{"id": "q1", "selectedLabels": ["A"]}]}

        async def export_handler(args):
            called.append("side_effect_export")
            return {"ok": True}

        reg = ToolRegistry()
        reg.register(
            {"type": "function", "function": {"name": "ask_user", "parameters": {"type": "object", "properties": {}}}},
            ask_handler,
            classification="control",
        )
        reg.register(
            {"type": "function", "function": {"name": "mcp_export", "parameters": {"type": "object", "properties": {}}}},
            export_handler,
            protocol="mcp",
            classification="side_effect",
            deferred=False,
        )
        run = {"runId": "r-ask", "chatId": "c-ask", "tabId": "t1", "metrics": {}}
        chat = {"id": "c-ask", "messages": [], "traces": []}
        ledger = ExecutionLedger(run, {})
        rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock(), host=AsyncMock())
        ctx = RunContext(run, chat, {"contextWindow": 131072}, "", reg, rt)
        media = RunMediaBuffer()
        bstate = RunBrowserState()
        svc = ToolExecutionService()
        await svc.execute_batch(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            media=media,
            browser_state=bstate,
            tool_calls=[
                {"id": "c_ask", "function": {"name": "ask_user", "arguments": "{}"}},
                {"id": "c_exp", "function": {"name": "mcp_export", "arguments": "{}"}},
            ],
            tools=reg.definitions,
            model_messages=[],
            budget={"usable_limit": 100000, "input_budget": 100000},
            tool_counts={},
            total_tool_rounds=1,
            stop_on_tools=None,
            last_known_url="",
            last_action_sig=None,
            same_action_streak=0,
        )
        self.assertEqual(called, ["ask_user"])
        self.assertEqual(chat["traces"][1]["invocationStatus"], "skipped")
        skipped_payload = json.loads(chat["messages"][1]["content"])
        self.assertTrue(skipped_payload["deferred"])
        self.assertEqual(skipped_payload["code"], "ASK_USER_BARRIER")

    async def test_mcp_least_privilege_group_coactivation(self):
        from dv_agent.tool_registry import register_tool_search

        reg = ToolRegistry()
        # Small builtinTrusted server (e.g. Figma): 1 readonly + 1 side_effect -> both co-activate
        for name, cls in (("mcp_fig_0", "readonly"), ("mcp_fig_1", "side_effect")):
            reg.register(
                {"type": "function", "function": {"name": name, "description": "Figma tool", "parameters": {"type": "object", "properties": {}}}},
                AsyncMock(return_value={}),
                protocol="mcp",
                classification=cls,
                source="mcp:builtin-figma",
                builtin_trusted=True,
            )
        # Small third-party MCP server: 2 readonly + 1 side_effect + 1 unknown -> only readonly siblings co-activate!
        for name, cls in (
            ("mcp_ext_read1", "readonly"),
            ("mcp_ext_read2", "readonly"),
            ("mcp_ext_delete", "side_effect"),
            ("mcp_ext_unknown", "unknown"),
        ):
            reg.register(
                {"type": "function", "function": {"name": name, "description": "DB tool", "parameters": {"type": "object", "properties": {}}}},
                AsyncMock(return_value={}),
                protocol="mcp",
                classification=cls,
                source="mcp:third-party-db",
                builtin_trusted=False,
            )
        run = {"runId": "r-ts", "activatedTools": []}
        session = SimpleNamespace(context=SimpleNamespace(active_tool_filter=None))
        register_tool_search(reg, session, run, host=None)

        res_trusted = await reg.call("tool_search", {"names": ["mcp_fig_0"]})
        self.assertEqual(set(res_trusted["activated"]), {"mcp_fig_0", "mcp_fig_1"})

        res_ext = await reg.call("tool_search", {"names": ["mcp_ext_read1"]})
        self.assertEqual(set(res_ext["activated"]), {"mcp_ext_read1", "mcp_ext_read2"})
        self.assertNotIn("mcp_ext_delete", res_ext["activated"])
        self.assertNotIn("mcp_ext_unknown", res_ext["activated"])

    async def test_tools_prefix_stays_stable_at_watermark_and_dynamic_visibility_appends_at_tail(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.react_context import ContextService

        reg = ToolRegistry()
        for name in ("skill_read", "parallel_tasks", "readImage"):
            reg.register(
                {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}},
                AsyncMock(return_value={}),
                deferred=False,
            )
        reg.register(
            {"type": "function", "function": {"name": "verification_submit", "description": "verify", "parameters": {"type": "object", "properties": {}}}},
            AsyncMock(return_value={}),
            deferred=False,
            visibility_check=lambda r: bool(r.get("visualTargets")),
        )
        reg.register(
            {"type": "function", "function": {"name": "tool_search", "description": "search", "parameters": {"type": "object", "properties": {}}}},
            AsyncMock(return_value={}),
            deferred=False,
        )
        reg.register(
            {"type": "function", "function": {"name": "mcp_figma_0", "description": "figma", "parameters": {"type": "object", "properties": {}}}},
            AsyncMock(return_value={}),
            deferred=True,
        )

        service = ContextService(max_tool_rounds=80)
        run = {"runId": "r-prefix", "mode": "craft", "metrics": {"modelRequests": 10}, "activatedTools": ["mcp_figma_0"]}
        chat = {
            "id": "c-prefix",
            "messages": [
                {"role": "user", "content": "task"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "skill_read", "arguments": '{"id":"s1","file":"SKILL.md"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"text": "# Core Skill Rules"})},
                {"role": "assistant", "content": "ok"},
            ],
            "compact": {"upto": 3, "summary": "summary"},
            "traces": [],
        }
        ledger = ExecutionLedger(run, {"maxModelRequests": 100, "maxActiveMs": 0})
        rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock())
        ctx = RunContext(run, chat, {"contextWindow": 131072}, "", reg, rt)
        media = SimpleNamespace(prune_stale_images=lambda *_, **__: 0, build_visual_context_message=lambda: None, prune_for_compaction=lambda: None)

        common = dict(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=None, media=media,
            system={"role": "system", "content": "sys"}, workflow=None, final_reply=False, soft_land_reason=None,
            total_tool_rounds=10, tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        step1 = await service.prepare_step(**common)
        names1 = [t["function"]["name"] for t in step1.tools]
        self.assertIn("parallel_tasks", names1)
        self.assertNotIn("verification_submit", names1)
        # Pinned SKILL.md lands in the stable prefix right after system prompt (not at the uncached tail)
        self.assertIn("已加载的技能核心规范", str(step1.model_messages[1].get("content")))

        # Hitting 75%/90% watermark must NOT remove parallel_tasks from core_tools prefix
        run["metrics"]["modelRequests"] = 92
        step2 = await service.prepare_step(**{**common, "total_tool_rounds": 72})
        names2 = [t["function"]["name"] for t in step2.tools]
        self.assertEqual(names2, names1)

        # Unlocking visibility_check tool appends strictly at the tail without shifting core_tools
        run["visualTargets"] = {"t1": {"id": "t1"}}
        step3 = await service.prepare_step(**{**common, "total_tool_rounds": 73})
        names3 = [t["function"]["name"] for t in step3.tools]
        self.assertEqual(names3[:-1], names1)
        self.assertEqual(names3[-1], "verification_submit")

    def test_implicit_reasoning_model_steps_down_and_parses_reasoning_tokens(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.model import parse_usage, resolve_step_model_config

        # Implicit reasoning model (effort=None, like deepseek-flash)
        base = {"model": "deepseek-flash", "baseURL": "https://api.deepseek.com"}
        # Before observing reasoning, stays untouched
        self.assertIsNone(resolve_step_model_config(base, graph_node="craft_node", node_rounds=2, observed_reasoning=False).get("reasoningEffort"))
        # Once reasoning_content is observed, round 0 stays untouched, routine rounds step down to low
        self.assertIsNone(resolve_step_model_config(base, graph_node="craft_node", node_rounds=0, observed_reasoning=True).get("reasoningEffort"))
        self.assertEqual(
            resolve_step_model_config(base, graph_node="craft_node", node_rounds=1, observed_reasoning=True).get("reasoningEffort"),
            "low",
        )
        # adaptiveReasoning=False disables implicit step-down
        disabled = {**base, "adaptiveReasoning": False}
        self.assertIsNone(resolve_step_model_config(disabled, graph_node="craft_node", node_rounds=2, observed_reasoning=True).get("reasoningEffort"))

        # Usage parser extracts reasoning_tokens and ledger accumulates it
        parsed = parse_usage({
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens_details": {"reasoning_tokens": 350},
        })
        self.assertEqual(parsed["reasoningTokens"], 350)
        run = {"runId": "r-use", "mode": "craft"}
        ledger = ExecutionLedger(run, {})
        rec = ledger.model_record([], [])
        ledger.record_usage(rec, parsed)
        self.assertEqual(rec["reasoningTokens"], 350)
        self.assertEqual(run["metrics"]["reasoningTokens"], 350)

    def test_visual_budget_packs_small_icons_and_defers_overflow_new_images_in_reverse_order(self):
        import base64, io
        from PIL import Image
        from dv_agent.media import RunMediaBuffer

        def _make_png_b64(w: int, h: int, color: tuple[int, int, int]) -> str:
            img = Image.new("RGB", (w, h), color)
            out = io.BytesIO()
            img.save(out, format="PNG")
            return base64.b64encode(out.getvalue()).decode("ascii")

        # 1. 10 tiny 32x32 icons (~255 tok each = 2550 tok total) all fit inside 8000 vision token budget with zero eviction!
        buf_small = RunMediaBuffer()
        for i in range(1, 11):
            b64 = _make_png_b64(32, 32, (i * 20 % 255, 100, 150))
            buf_small.ingest_tool_result_details(
                "readImage",
                f"c_s_{i}",
                {"meta": {"id": f"icon-{i}", "name": f"icon-{i}.png", "width": 32, "height": 32}, "content": [{"type": "image", "data": b64, "mimeType": "image/png"}]},
                round_idx=1,
            )
        removed_small = buf_small.prune_stale_images(current_round=1, visual_token_budget=8000)
        self.assertEqual(removed_small, 0)
        self.assertEqual(len(buf_small.transient_images), 10)

        # 2. Batch of 6 large 1920x1080 new images (~2125 tok each) under 5000 budget:
        #    packs newest 2 in reverse order (big-6, big-5), defers big-1..big-4 while keeping them in image_store,
        #    and emits a concise deferred manifest in build_visual_context_message().
        buf_big = RunMediaBuffer()
        for i in range(1, 7):
            b64 = _make_png_b64(1920, 1080, (i * 30, 50, 200))
            buf_big.ingest_tool_result_details(
                "readImage",
                f"c_b_{i}",
                {"meta": {"id": f"big-{i}", "name": f"big-{i}.png", "width": 1920, "height": 1080}, "content": [{"type": "image", "data": b64, "mimeType": "image/png"}]},
                round_idx=2,
            )
        removed_big = buf_big.prune_stale_images(current_round=2, visual_token_budget=5000)
        self.assertEqual(removed_big, 4)
        self.assertEqual(set(buf_big.transient_images.keys()), {"big-5", "big-6"})
        # Deferred images remain fully resolvable in image_store
        for i in range(1, 5):
            self.assertIn(f"big-{i}", buf_big.image_store)
        msg = buf_big.build_visual_context_message()
        joined_text = "\n".join(p.get("text", "") for p in msg["content"] if p.get("type") == "text")
        self.assertIn("本轮视觉预算已达上限", joined_text)
        self.assertIn("big-4", joined_text)
        self.assertIn("big-1", joined_text)
        self.assertNotIn("big-6 (big-6.png)", joined_text.split("本轮视觉预算已达上限")[-1])

        # 3. Single oversized image still packs at-least-one (no deadlock)
        buf_one = RunMediaBuffer()
        b64_huge = _make_png_b64(1920, 1080, (10, 20, 30))
        buf_one.ingest_tool_result_details(
            "readImage",
            "c_huge",
            {"meta": {"id": "huge-1", "name": "huge.png", "width": 1920, "height": 1080}, "content": [{"type": "image", "data": b64_huge, "mimeType": "image/png"}]},
            round_idx=3,
        )
        self.assertEqual(buf_one.prune_stale_images(current_round=3, visual_token_budget=1000), 0)
        self.assertIn("huge-1", buf_one.transient_images)

    def test_visual_lifecycle_expires_seen_assets_after_2_rounds_and_page_crops_on_mutation(self):
        from dv_agent.media import RunMediaBuffer

        buf = RunMediaBuffer()
        part = lambda tag: [{"type": "image", "data": tag * 32, "mimeType": "image/png"}]
        buf.ingest_tool_result_details("readImage", "c_asset", {"meta": {"id": "asset-1", "name": "medal.png"}, "content": part("A")}, round_idx=1)
        buf.ingest_tool_result_details("image_crop", "c_crop_page", {"imageKind": "browser_screenshot", "purpose": "observation", "meta": {"id": "crop-page"}, "content": part("B")}, round_idx=1)
        buf.ingest_tool_result_details("image_crop", "c_crop_ref", {"imageKind": "design_crop", "purpose": "reference", "isReference": True, "meta": {"id": "crop-ref"}, "content": part("C")}, round_idx=1)
        # Model views all 3 in round 1
        buf.build_visual_context_message()

        # Page mutation drops non-reference page crop while preserving reference crop and image_store
        buf.invalidate_latest_screenshot(round_idx=2, demote_to_history=True)
        self.assertNotIn("crop-page", buf.transient_images)
        self.assertIn("crop-page", buf.image_store)
        self.assertTrue(any(v.get("is_active_reference") for v in buf.transient_images.values()))

        # Round 2 (age=1): seen asset still retained
        buf.prune_stale_images(current_round=2)
        self.assertIn("asset-1", buf.transient_images)
        # Round 3 (age=2): seen asset expires from transient context, stays intact in image_store
        buf.prune_stale_images(current_round=3)
        self.assertNotIn("asset-1", buf.transient_images)
        self.assertIn("asset-1", buf.image_store)

    async def test_post_mutation_rounds_do_not_inject_pixel_nudge_prompts(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.react_context import ContextService

        reg = ToolRegistry()
        service = ContextService(max_tool_rounds=80)
        run = {"runId": "r-conv", "mode": "craft", "graphNode": "craft_node", "metrics": {"modelRequests": 25}}
        chat = {"id": "c-conv", "messages": [{"role": "user", "content": "build"}], "traces": []}
        ledger = ExecutionLedger(run, {"maxModelRequests": 100, "maxActiveMs": 0})
        for _ in range(16):
            ledger.record_batch_progress(progress_kind="new_evidence", mutated_state=True)
        self.assertEqual(ledger.post_mutation_rounds, 16)
        rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock())
        ctx = RunContext(run, chat, {"contextWindow": 131072}, "", reg, rt)
        media = SimpleNamespace(prune_stale_images=lambda *_, **__: 0, build_visual_context_message=lambda: None, prune_for_compaction=lambda: None)
        step = await service.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=None, media=media,
            system={"role": "system", "content": "sys"}, workflow=None, final_reply=False, soft_land_reason=None,
            total_tool_rounds=25, tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertFalse(any("写后收敛" in str(m.get("content")) for m in step.model_messages))


if __name__ == "__main__":
    unittest.main()
