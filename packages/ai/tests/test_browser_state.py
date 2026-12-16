import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dv_agent.browser_state import RunBrowserState, StateIntegrityError, ensure_browser_state
from dv_agent.media import RunMediaBuffer


def _active_visual_state():
    return {
        "active": True,
        "profileId": "p1",
        "pageKey": "https://example.test/app",
        "pageRevision": 1,
        "implRevision": 1,
        "zoneRevisions": {"z1": 1, "z2": 1},
        "verifiedZones": {
            "z1": {"implRevision": 1, "zoneRevision": 1},
            "z2": {"implRevision": 1, "zoneRevision": 1},
        },
        "fullPageVerifiedRevision": 1,
    }


class TestBrowserState(unittest.TestCase):
    def test_four_state_visual_invalidation_rules(self):
        bs = RunBrowserState()
        media = RunMediaBuffer()
        media.transient_images["browser_screenshot:latest"] = {"parts": [], "tool": "browser_screenshot", "round": 1, "is_new": True}

        # 1. succeeded with zoneId -> invalidates only z1
        run1 = {"runId": "r1", "tabId": "t1", "visualState": _active_visual_state()}
        bs.on_tool_outcome(run1, {}, "browser_click", {"zoneId": "z1"}, {"ok": True}, status="succeeded", has_new_images=True, media=media)
        self.assertNotIn("z1", run1["visualState"]["verifiedZones"])
        self.assertIn("z2", run1["visualState"]["verifiedZones"])
        self.assertNotIn("browser_screenshot:latest", media.transient_images)

        # 2. unknown with zoneId -> conservatively invalidates ALL zones
        run2 = {"runId": "r2", "tabId": "t1", "visualState": _active_visual_state()}
        media.transient_images["browser_screenshot:latest"] = {"parts": [], "tool": "browser_screenshot", "round": 1, "is_new": True}
        bs.on_tool_outcome(run2, {}, "browser_click", {"zoneId": "z1"}, None, status="unknown", media=media)
        self.assertEqual(run2["visualState"]["verifiedZones"], {})
        self.assertIsNone(run2["visualState"]["fullPageVerifiedRevision"])
        self.assertNotIn("browser_screenshot:latest", media.transient_images)

        # 3. cancelled with zoneId -> conservatively invalidates ALL zones
        run3 = {"runId": "r3", "tabId": "t1", "visualState": _active_visual_state()}
        bs.on_tool_outcome(run3, {}, "browser_input", {"zoneId": "z1"}, None, status="cancelled", media=media)
        self.assertEqual(run3["visualState"]["verifiedZones"], {})

        # 4. failed (without unknown side effect) -> preserves existing verifiedZones
        run4 = {"runId": "r4", "tabId": "t1", "visualState": _active_visual_state()}
        bs.on_tool_outcome(run4, {}, "browser_click", {"zoneId": "z1"}, None, status="failed", media=media)
        self.assertIn("z1", run4["visualState"]["verifiedZones"])
        self.assertIn("z2", run4["visualState"]["verifiedZones"])

    def test_navigation_updates_state_and_invalidation_error_is_not_swallowed(self):
        stub = SimpleNamespace()
        bs = ensure_browser_state(stub)
        self.assertIs(ensure_browser_state(stub), bs)

        run = {"runId": "r1", "tabId": "t1", "visualState": _active_visual_state()}
        bs.on_tool_outcome(
            run,
            {},
            "browser_navigate",
            {"url": "https://example.test/next"},
            {"requestedUrl": "https://example.test/next", "url": "https://example.test/login", "redirected": True},
            status="succeeded",
        )
        self.assertEqual(bs.browser_navigation["t1"]["requestedUrl"], "https://example.test/next")
        self.assertEqual(run["pendingNavigationTarget"]["landedUrl"], "https://example.test/login")
        self.assertEqual(run["visualState"]["verifiedZones"], {})

        unaffected = {"runId": "other", "visualState": _active_visual_state()}
        run_err = {"runId": "r2", "tabId": "t1", "visualState": _active_visual_state()}
        with patch("dv_agent.browser_state.invalidate_visual_state", side_effect=RuntimeError("invalidation failed")):
            with self.assertRaises(StateIntegrityError):
                bs.on_tool_outcome(run_err, {}, "browser_click", {}, {"ok": True}, status="succeeded")

        self.assertEqual(run_err["visualState"]["verifiedZones"], {})
        self.assertIsNone(run_err["visualState"]["fullPageVerifiedRevision"])
        self.assertGreater(run_err["visualState"]["implRevision"], 1)
        self.assertEqual(run_err["executionOutcome"], "incomplete")
        self.assertEqual(run_err["stopReason"], "state_integrity_error")
        self.assertEqual(len(unaffected["visualState"]["verifiedZones"]), 2)


if __name__ == "__main__":
    unittest.main()
