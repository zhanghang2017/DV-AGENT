import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.browser_state import RunBrowserState
from dv_agent.compact import resolve_context_budget
from dv_agent.context_projection import replay_evicted_tool_bodies
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.media import RunMediaBuffer
from dv_agent.react_context import ContextService
from dv_agent.tool_executor import ToolExecutionService, _extract_offload_text
from dv_agent.tool_registry import ToolRegistry


class RuntimeStallAndOffloadTests(unittest.IsolatedAsyncioTestCase):
    def test_mcp_text_envelope_unwraps_cleanly_for_offload(self):
        inner = json.dumps({"file": "demo", "outline": "[1:2] FRAME \"Home\""}, ensure_ascii=False)
        envelope = {"content": [{"type": "text", "text": inner}], "isError": False}
        serialized = json.dumps(envelope, ensure_ascii=False)
        offload_text, parsed = _extract_offload_text(envelope, serialized)
        self.assertEqual(offload_text, inner)
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed["file"], "demo")
        self.assertNotIn("\\\\\\\"", offload_text)

        plain = {"value": {"a": 1, "b": 2}}
        plain_ser = json.dumps(plain, ensure_ascii=False)
        offload_plain, parsed_plain = _extract_offload_text(plain, plain_ser)
        self.assertEqual(offload_plain, plain_ser)
        self.assertIs(parsed_plain, plain)

    def test_same_round_eval_exception_preserves_newly_captured_screenshot(self):
        media = RunMediaBuffer()
        browser_state = RunBrowserState()
        run = {"runId": "r-exc", "tabId": "t1", "metrics": {"toolCalls": 0}}
        ledger = ExecutionLedger(run, {})
        svc = ToolExecutionService()

        shot = {
            "attachmentId": "att-1",
            "path": "/tmp/shot1.png",
            "content": [{"type": "image", "mimeType": "image/png", "data": "QUJD"}],
        }
        media.ingest_tool_result("browser_screenshot", "c1", shot, round_idx=5)

        desc = SimpleNamespace(
            domain_update=lambda **kw: kw["browser_state"].on_tool_outcome(
                kw["run"],
                kw["trace"],
                kw["tool_name"],
                kw["args"],
                kw["result"],
                status=kw["status"],
                media=kw["media"],
                round_idx=kw.get("round_idx"),
            ),
        )
        trace = {"id": "c2", "runId": "r-exc", "name": "browser_evaluate", "status": "执行中"}
        ledger.begin(trace, "tool")
        svc._handle_tool_exception(
            error=AppError("script failed", "EVAL_SCRIPT_ERROR"),
            tool_name="browser_evaluate",
            args={"function": "() => { throw 1; }"},
            dispatched=True,
            tracks_uncertain=True,
            desc=desc,
            browser_state=browser_state,
            run=run,
            trace=trace,
            media=media,
            ledger=ledger,
            round_idx=5,
        )
        self.assertIn("browser_screenshot:latest", media.transient_images)
        self.assertTrue(media.transient_images["browser_screenshot:latest"].get("stale_after_capture"))

    def test_ledger_post_mutation_read_only_rounds_and_reset(self):
        run = {"runId": "r-stall", "metrics": {"modelRequests": 10, "toolCalls": 10}}
        ledger = ExecutionLedger(run, {})
        ledger.record_batch_progress(progress_kind="confirmed_write")
        self.assertTrue(ledger.has_mutated)
        self.assertEqual(ledger.read_only_rounds, 0)
        for _ in range(8):
            ledger.record_batch_progress(progress_kind="new_evidence")
        self.assertEqual(ledger.read_only_rounds, 8)
        ledger.post_mutation_stall_notified = True
        ledger.record_batch_progress(progress_kind="confirmed_write")
        self.assertEqual(ledger.read_only_rounds, 0)
        self.assertFalse(ledger.post_mutation_stall_notified)

    async def test_context_service_emits_post_mutation_stall_notice_once_per_stall(self):
        run = {
            "runId": "r-ctx-stall",
            "tabId": "t1",
            "graphNode": "craft_node",
            "metrics": {"modelRequests": 15, "toolCalls": 15},
        }
        chat = {
            "id": "c-stall",
            "messages": [{"role": "user", "content": "do task", "runId": "r-ctx-stall"}],
            "traces": [],
            "context": {"tokens": 0, "limit": 131072},
        }
        ledger = ExecutionLedger(run, {})
        ledger.record_batch_progress(progress_kind="confirmed_write")
        for _ in range(8):
            ledger.record_batch_progress(progress_kind="new_evidence")

        registry = ToolRegistry()
        context = SimpleNamespace(
            model={"id": "m1", "contextWindow": 131072},
            key="",
            tools=registry,
            tab_context=None,
        )

        async def noop(*_a, **_kw):
            return None

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={}),
            checkpoint=noop,
            host=None,
            browser_state=RunBrowserState(),
        )
        ctx_svc = ContextService(max_tool_rounds=80)
        step1 = await ctx_svc.prepare_step(
            context=context,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            total_tool_rounds=15,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
        )
        self.assertTrue(
            any("[执行进度状态]" in str(m.get("content") or "") for m in step1.model_messages)
        )
        self.assertTrue(ledger.post_mutation_stall_notified)

        # Does not repeat on the very next read-only round until another mutation resets it
        ledger.record_batch_progress(progress_kind="new_evidence")
        step2 = await ctx_svc.prepare_step(
            context=context,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            total_tool_rounds=16,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
        )
        self.assertFalse(
            any("[执行进度状态]" in str(m.get("content") or "") for m in step2.model_messages)
        )

    def test_append_only_budget_and_legacy_replay_preserves_skill_read(self):
        budget = resolve_context_budget({"contextWindow": 131072})
        self.assertEqual(budget["auto_compact_trigger"], int(budget["input_budget"] * 0.80))
        self.assertEqual(budget["hard_fallback_trigger"], int(budget["input_budget"] * 0.95))

        msgs = [{"role": "user", "content": "task"}]
        msgs.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "sr_1",
                "type": "function",
                "function": {"name": "skill_read", "arguments": json.dumps({"id": "s1", "file": "references/doc.md"})},
            }],
        })
        msgs.append({"role": "tool", "tool_call_id": "sr_1", "content": json.dumps({"resultRef": "ref-sr", "text": "# Ref\n" + ("A" * 6000)})})
        msgs.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "t_0",
                "type": "function",
                "function": {"name": "browser_read", "arguments": "{}"},
            }],
        })
        msgs.append({"role": "tool", "tool_call_id": "t_0", "content": json.dumps({"resultRef": "ref_0", "text": "B" * 4000})})

        replayed, indices = replay_evicted_tool_bodies([dict(m) for m in msgs], [{"callId": "t_0"}])
        self.assertEqual(indices, {4})
        sr_msg = next(m for m in replayed if m.get("tool_call_id") == "sr_1")
        self.assertFalse(sr_msg["content"].startswith("[工具结果已清除]"))

    async def test_mcp_wait_ready_waits_for_inflight_and_skips_failed_or_disabled(self):
        from dv_agent.mcp_client import MCPManager

        cfg = SimpleNamespace(
            settings={
                "mcp": [
                    {"id": "s-inflight", "enabled": True},
                    {"id": "s-failed", "enabled": True},
                    {"id": "s-disabled", "enabled": False},
                ]
            }
        )
        mgr = MCPManager(cfg, lambda: asyncio.sleep(0))
        loop = asyncio.get_running_loop()
        fut_inflight = loop.create_future()
        fut_failed = loop.create_future()
        fut_failed.set_exception(RuntimeError("already failed"))
        mgr.connections["s-inflight"] = {"ready": fut_inflight, "tools": [], "session": None}
        mgr.connections["s-failed"] = {"ready": fut_failed, "tools": [], "session": None}

        async def _finish():
            await asyncio.sleep(0.03)
            if not fut_inflight.done():
                fut_inflight.set_result(True)

        asyncio.create_task(_finish())
        await mgr.wait_ready(timeout=1.0)
        self.assertTrue(fut_inflight.done())

    def test_browser_tabs_select_does_not_count_as_mutating_progress(self):
        from dv_agent.tool_executor import derive_tool_effect

        tabs_eff = derive_tool_effect("browser_tabs", {"action": "select", "index": 1}, "side_effect", False)
        self.assertNotEqual(tabs_eff["type"], "mutation")
        click_eff = derive_tool_effect("browser_click", {"ref": "r1"}, "side_effect", True)
        self.assertEqual(click_eff["type"], "mutation")
        self.assertEqual(click_eff["status"], "applied")


if __name__ == "__main__":
    unittest.main()
