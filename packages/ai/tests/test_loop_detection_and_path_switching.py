"""Batch 3 tests: 24-batch ordered-window loop detection, waiting rules, and path switching."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.browser_state import RunBrowserState, project_browser_result_for_loop
from dv_agent.execution import ExecutionLedger
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.tool_registry import ToolRegistry


def _make_item(tool_id: str, args: dict, payload: object, *, waiting: bool = False, passive: bool = False) -> dict:
    call_fp, param_fp = ExecutionLedger.compute_call_fingerprint(tool_id, args)
    res_fp = ExecutionLedger.compute_result_fingerprint(payload)
    return {
        "toolIdentity": tool_id,
        "callFp": call_fp,
        "paramFp": param_fp,
        "resultFp": res_fp,
        "waiting": waiting,
        "passive": passive,
    }


class LoopDetectionAndPathSwitchingTests(unittest.TestCase):
    def test_cycle_dispatch_guard(self):
        for period in range(1, 5):
            ledger = ExecutionLedger({"runId": "r"}, {})
            batches = [[_make_item("read", {"i": i}, i), _make_item("write", {"i": i}, i)] for i in range(period)]
            for batch in batches * 6:
                ledger.record_tool_batch(batch)
            restored = ExecutionLedger({"runId": "s", "loopCheckpoint": ledger.export_loop_checkpoint()}, {})
            self.assertTrue(restored.is_blocked_replay(batches[0]))
            self.assertFalse(restored.is_blocked_replay(batches[0][::-1]))
            other = [_make_item("read", {"i": 42}, 42)]
            self.assertFalse(restored.is_blocked_replay(other))
            restored.record_tool_batch(other)
            for batch in batches[:-1]:
                self.assertFalse(restored.is_blocked_replay(batch))
                restored.record_tool_batch(batch)
            self.assertTrue(restored.is_blocked_replay(batches[-1]))

    def test_periods_1_to_4_replan_and_loop_blocked_thresholds(self):
        for period in (1, 2, 3, 4):
            with self.subTest(period=period):
                ledger = ExecutionLedger({"runId": f"r_p{period}"}, {})
                seq = [_make_item(f"tool_{i}", {"step": i}, {"data": f"val_{i}"}) for i in range(period)]
                signals = []
                for step in range(6 * period):
                    out = ledger.record_tool_batch([seq[step % period]])
                    signals.append((step + 1, out["signal"]))
                replan_at = [b for b, s in signals if s == "replan"]
                blocked_at = [b for b, s in signals if s == "loop_blocked"]
                self.assertEqual(replan_at, [3 * period])
                self.assertEqual(blocked_at, [6 * period])

    def test_aba_does_not_false_trigger_same_result_nudge_and_distinct_params_same_result_nudges_once(self):
        # A -> B -> A with same result must NOT trigger same_result_nudge at batch 3 (only 2 distinct param fps).
        ledger = ExecutionLedger({"runId": "r_aba"}, {})
        s1 = ledger.record_tool_batch([_make_item("fetch_page", {"page": 1}, {"rows": ["same"]})])
        s2 = ledger.record_tool_batch([_make_item("fetch_page", {"page": 2}, {"rows": ["same"]})])
        s3 = ledger.record_tool_batch([_make_item("fetch_page", {"page": 1}, {"rows": ["same"]})])
        self.assertIsNone(s1["signal"])
        self.assertIsNone(s2["signal"])
        self.assertIsNone(s3["signal"])

        # 3 pairwise distinct params with identical result -> one-shot soft nudge, never blocks even after 10 batches.
        ledger2 = ExecutionLedger({"runId": "r_distinct"}, {})
        signals = []
        for page in range(1, 10):
            res = ledger2.record_tool_batch([_make_item("fetch_page", {"page": page}, {"rows": ["identical"]})])
            signals.append(res["signal"])
        self.assertEqual(signals[2], "same_result_nudge")
        self.assertNotIn("loop_blocked", signals)
        self.assertEqual(signals.count("same_result_nudge"), 1)

    def test_same_params_returning_new_data_never_triggers_loop(self):
        ledger = ExecutionLedger({"runId": "r_newdata"}, {})
        for i in range(12):
            res = ledger.record_tool_batch([_make_item("poll_queue", {"cursor": "latest"}, {"item": i})])
            self.assertIsNone(res["signal"])

    def test_trusted_waiting_pauses_loop_while_spoofed_external_polling_cannot(self):
        ledger = ExecutionLedger({"runId": "r_wait"}, {})
        item_a = _make_item("read_x", {"k": 1}, {"v": 1})
        self.assertIsNone(ledger.record_tool_batch([item_a])["signal"])
        self.assertIsNone(ledger.record_tool_batch([item_a])["signal"])
        # Trusted background waiting pauses without breaking or advancing the sequence.
        wait_res = ledger.record_tool_batch([_make_item("browser_wait", {"ms": 500}, {"ok": True}, waiting=True)])
        self.assertEqual(wait_res["status"], "waiting")
        self.assertEqual(len(ledger.loop_window), 2)
        # 3rd A hits replan cleanly.
        self.assertEqual(ledger.record_tool_batch([item_a])["signal"], "replan")

        # External tool returning polling.waiting (waiting=False) is NOT trusted waiting and still gets detected.
        ledger_ext = ExecutionLedger({"runId": "r_ext"}, {})
        ext_item = _make_item("mcp_ext_poll", {"id": "1"}, {"polling": {"waiting": True}}, waiting=False)
        sigs = [ledger_ext.record_tool_batch([ext_item])["signal"] for _ in range(6)]
        self.assertEqual(sigs[2], "replan")
        self.assertEqual(sigs[5], "loop_blocked")

    def test_page_animation_pixels_do_not_break_ordinary_screenshot_repetition(self):
        ledger = ExecutionLedger({"runId": "r_anim"}, {})
        sigs = []
        for frame in range(6):
            # Different imageContentHash each frame (animated background), same capture scope.
            projected = project_browser_result_for_loop(
                "browser_take_screenshot",
                {"fullPage": False},
                {"tabId": "t1", "imageContentHash": f"frame_hash_{frame}", "pageRevision": 1},
                explicit_tab_id="t1",
            )
            sigs.append(ledger.record_tool_batch([_make_item("browser_take_screenshot", {"fullPage": False}, projected)])["signal"])
        self.assertEqual(sigs[2], "replan")
        self.assertEqual(sigs[5], "loop_blocked")

    def test_checkpoint_persists_digests_only_and_restores_across_resume_and_translates_legacy(self):
        ledger1 = ExecutionLedger({"runId": "r_ckpt"}, {})
        item = _make_item("read_doc", {"secretArg": "do_not_persist"}, {"secretBody": "raw_text"})
        for _ in range(4):
            ledger1.record_tool_batch([item])
        ckpt = ledger1.export_loop_checkpoint()
        raw_json = json.dumps(ckpt)
        self.assertNotIn("do_not_persist", raw_json)
        self.assertNotIn("raw_text", raw_json)

        # Resume on a fresh ledger preserves the 4 entries -> 2 more hits loop_blocked at total 6.
        ledger2 = ExecutionLedger({"runId": "r_ckpt_2", "loopCheckpoint": ckpt}, {})
        self.assertIsNone(ledger2.record_tool_batch([item])["signal"])
        self.assertEqual(ledger2.record_tool_batch([item])["signal"], "loop_blocked")

        # Legacy stagnation_blocked translates on load.
        legacy_ledger = ExecutionLedger({"runId": "r_leg", "loopCheckpoint": {"stopReason": "stagnation_blocked"}}, {})
        self.assertTrue(legacy_ledger.loop_blocked)

    def test_two_differently_named_tools_with_identical_contract_get_identical_loop_judgment(self):
        res_a = []
        res_b = []
        la = ExecutionLedger({"runId": "ra"}, {})
        lb = ExecutionLedger({"runId": "rb"}, {})
        for _ in range(6):
            res_a.append(la.record_tool_batch([_make_item("tool_alpha", {"id": "1"}, {"v": 42})])["signal"])
            res_b.append(lb.record_tool_batch([_make_item("tool_beta", {"id": "1"}, {"v": 42})])["signal"])
        self.assertEqual(res_a, res_b)
        self.assertEqual(res_a[2], "replan")
        self.assertEqual(res_a[5], "loop_blocked")

    def test_path_a_blocked_switches_to_path_b_and_completes_in_same_task(self):
        reg = ToolRegistry()
        calls_log = []

        async def path_a(args):
            calls_log.append(("path_a", args))
            return {"status": "empty"}

        async def path_b(args):
            calls_log.append(("path_b", args))
            return {"status": "done", "answer": "from_path_b"}

        reg.register(
            {"type": "function", "function": {"name": "path_a", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}},
            path_a,
            classification="readonly",
        )
        reg.register(
            {"type": "function", "function": {"name": "path_b", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}},
            path_b,
            classification="readonly",
        )

        # Model requests path_a 7 times (triggers loop_blocked on path_a), then switches to path_b and finishes!
        step_idx = 0

        class FakeModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step_idx
                step_idx += 1
                if step_idx <= 7:
                    return {
                        "content": "",
                        "tool_calls": [{"id": f"c_{step_idx}", "type": "function", "function": {"name": "path_a", "arguments": '{"q":"same"}'}}],
                    }
                if step_idx == 8:
                    return {
                        "content": "",
                        "tool_calls": [{"id": "alt_param", "type": "function", "function": {"name": "path_a", "arguments": '{"q":"changed"}'}}],
                    }
                if step_idx == 9:
                    return {
                        "content": "",
                        "tool_calls": [{"id": "c_8", "type": "function", "function": {"name": "path_b", "arguments": '{"q":"alt"}'}}],
                    }
                return {"content": "Completed via path_b!", "tool_calls": []}

        run = {"runId": "r_switch", "tabId": "t1", "status": "running", "metrics": {}}
        chat = {"messages": [{"role": "user", "content": "complete task"}], "traces": []}
        ledger = ExecutionLedger(run, {})
        rt = SimpleNamespace(
            model=FakeModel(),
            # Exercise the six-cycle ledger fallback in isolation from earlier no-gain stops.
            config=SimpleNamespace(settings={"v3Flags": {"taskConvergence": False}}),
            checkpoint=AsyncMock(),
            emit=AsyncMock(),
            delta=AsyncMock(),
            active_tool_call_id="",
            browser_state=RunBrowserState(),
        )
        ctx = SimpleNamespace(
            runtime=rt,
            run=run,
            chat=chat,
            tools=reg,
            model={"id": "m1", "model": "m1", "contextWindow": 128000},
            key="k",
            tab_url="",
            deferred_tool_names=(),
        )
        runner = ReactLoopRunner(ctx, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=20)

        async def _run():
            outcome = await runner.run()
            self.assertFalse(outcome.get("failed"))
            self.assertEqual(calls_log.count(("path_a", {"q": "same"})), 6)
            self.assertIn(("path_a", {"q": "changed"}), calls_log)
            self.assertIn(("path_b", {"q": "alt"}), calls_log)
            self.assertFalse(run.get("settled"))
            self.assertEqual(chat["messages"][-1]["content"], "Completed via path_b!")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
