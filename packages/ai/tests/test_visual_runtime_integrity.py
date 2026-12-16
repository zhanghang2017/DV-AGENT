import asyncio
import copy
import unittest
from unittest.mock import patch

import test_modes as fixtures
from test_browser_state import _active_visual_state
from dv_agent.errors import AppError


class TestVisualRuntimeIntegrity(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, action, *, break_invalidation=False, cancel=False, invalid_args=False):
        checkpoints = []
        calls = []
        rt = None

        async def host(method, args):
            if method == "run.checkpoint":
                checkpoints.append(copy.deepcopy(args))
            if method == "browser.run":
                calls.append(args)
                if cancel:
                    raise asyncio.CancelledError()
                if isinstance(action, Exception):
                    raise action
                return {"tabId": "t1", "result": action}
            return None

        async def handler(turn, _messages, _tools):
            if turn == 0:
                run = rt.runs["r"].running
                run["visualState"] = _active_visual_state()
                run["todos"] = [{"id": "1", "title": "页面修正", "status": "in_progress"}]
                media = rt.runs["r"].media
                media.transient_images["browser_screenshot:latest"] = {"parts": [], "round": 0, "is_new": False, "tool": "browser_screenshot"}
                call = fixtures.tool_call("click", "browser_click", {"zoneId": "z1"})
                if invalid_args:
                    call["tool_calls"][0]["function"]["arguments"] = "[1]"
                return call
            return {"content": "已结束", "tool_calls": []}

        model = fixtures.FakeModel(handler)
        rt = fixtures.ModeTests._make_runtime(self, model, host_override=host)
        original = __import__("dv_agent.browser_state", fromlist=["invalidate_visual_state"]).invalidate_visual_state
        with patch("dv_agent.browser_state.invalidate_visual_state", side_effect=RuntimeError("broken")) if break_invalidation else patch("dv_agent.browser_state.invalidate_visual_state", wraps=original):
            await rt.start({
                "run": {"runId": "r", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c", "modelId": "m1"},
                "chat": {"id": "c", "messages": [{"role": "user", "content": "修正页面"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
                "model": {"id": "m1", "model": "gpt-4o", "baseURL": "https://example.com/v1"},
                "config": {"skills": [], "mcp": []},
            })
            session = rt.runs["r"]
            await session.task
        return session, calls, checkpoints, model

    async def test_dispatched_timeout_and_failure_invalidate_all(self):
        for error in (TimeoutError("late"), AppError("late", "TOOL_TIMEOUT"), RuntimeError("possibly applied")):
            session, calls, _, _ = await self.exercise(error)
            self.assertEqual(len(calls), 1)
            self.assertEqual(session.running["visualState"]["verifiedZones"], {})
            self.assertIsNone(session.running["visualState"]["fullPageVerifiedRevision"])
            trace = next(t for t in session.context.chat["traces"] if t.get("id") == "click")
            self.assertEqual(trace["invocationStatus"], "timeout" if not isinstance(error, RuntimeError) else "failed")

    async def test_pre_dispatch_rejection_preserves_verification(self):
        session, calls, _, _ = await self.exercise({}, invalid_args=True)
        self.assertFalse(calls)
        self.assertEqual(len(session.running["visualState"]["verifiedZones"]), 2)

    async def test_success_with_existing_image_count_still_invalidates_zone(self):
        session, _, _, _ = await self.exercise({"_attachedImages": 1, "content": [{"type": "image", "data": "YQ==", "mimeType": "image/png"}]})
        self.assertNotIn("z1", session.running["visualState"]["verifiedZones"])
        self.assertIn("z2", session.running["visualState"]["verifiedZones"])

    async def test_critical_failure_stops_and_persists_incomplete_state(self):
        session, calls, checkpoints, model = await self.exercise({"ok": True}, break_invalidation=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(model.seen_tools), 1)
        self.assertEqual(session.running["status"], "failed")
        self.assertEqual(session.running["stopReason"], "state_integrity_error")
        self.assertEqual(session.running["executionOutcome"], "incomplete")
        self.assertEqual(session.running["todos"][0]["status"], "in_progress")
        self.assertEqual(session.running["visualState"]["verifiedZones"], {})
        self.assertGreater(session.running["visualState"]["implRevision"], 1)
        self.assertTrue(checkpoints)
        persisted = checkpoints[-1]["run"]
        self.assertEqual(persisted["status"], "failed")
        self.assertEqual(persisted["stopReason"], "state_integrity_error")
        self.assertEqual(persisted["executionOutcome"], "incomplete")
        self.assertEqual(persisted["visualState"]["verifiedZones"], {})
        self.assertEqual(persisted["todos"][0]["status"], "in_progress")
        self.assertFalse(session.media.transient_images)

    async def test_cancellation_kept_when_invalidation_fails(self):
        session, calls, checkpoints, _ = await self.exercise({}, break_invalidation=True, cancel=True)
        self.assertEqual(session.running["status"], "cancelled")
        self.assertEqual(session.running["executionOutcome"], "incomplete")
        self.assertEqual(session.running["stopReason"], "state_integrity_error")
        self.assertEqual(session.running["visualState"]["verifiedZones"], {})
        self.assertEqual(checkpoints[-1]["run"]["stopReason"], "state_integrity_error")
        self.assertEqual(checkpoints[-1]["run"]["status"], "cancelled")
        self.assertFalse(session.media.transient_images)
