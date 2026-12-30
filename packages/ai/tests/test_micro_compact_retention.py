"""Regression tests for Phase 4 (P1-02): Micro-Compact value-based retention, recency protection & adaptive targets."""

from __future__ import annotations

import json
import unittest

from dv_agent.compact import _micro_compact_slice


class MicroCompactRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_recent_4_rounds_and_reread_and_uncertain_actions_are_protected(self) -> None:
        messages = [{"role": "user", "content": "goal"}]
        # Create 8 rounds of large tool results
        for i in range(1, 9):
            messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"c{i}", "function": {"name": "mcp_query", "arguments": json.dumps({"page": i})}}],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": f"c{i}",
                "name": "mcp_query",
                "content": json.dumps({"resultRef": f"ref-{i}", "payload": "X" * 3000}),
            })

        # c2 was re-read at round 7 (within 4 rounds of current_round=8), c1 is an unresolved uncertain action.
        compacted, evicted = await _micro_compact_slice(
            messages,
            target_tokens_to_save=5000,
            recent_protect_rounds=4,
            recent_protect_token_cap=20000,
            last_accessed_rounds={"ref-2": 7},
            protected_call_ids={"c1"},
            current_round=8,
        )
        evicted_ids = {item["callId"] for item in evicted}
        # Protected: c1 (uncertain), c2 (re-read at round 7), c5..c8 (within last 4 rounds: 8-5=3 < 4)
        self.assertNotIn("c1", evicted_ids)
        self.assertNotIn("c2", evicted_ids)
        for recent_id in ("c5", "c6", "c7", "c8"):
            self.assertNotIn(recent_id, evicted_ids)
        # Old unaccessed c3 and c4 should be evicted first
        self.assertIn("c3", evicted_ids)
        self.assertIn("c4", evicted_ids)

    async def test_eviction_orders_duplicates_and_snapshots_before_general_and_reference(self) -> None:
        messages = [
            {"role": "user", "content": "goal"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "snap1", "function": {"name": "browser_snapshot", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "snap1", "name": "browser_snapshot", "content": json.dumps({"resultRef": "r-snap", "dom": "D" * 3000})},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "ref1", "function": {"name": "skill_read", "arguments": json.dumps({"id": "s", "file": "guide.md"})}}]},
            {"role": "tool", "tool_call_id": "ref1", "name": "skill_read", "content": json.dumps({"text": "G" * 3000})},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "obs1", "function": {"name": "mcp_fetch", "arguments": json.dumps({"id": 1})}}]},
            {"role": "tool", "tool_call_id": "obs1", "name": "mcp_fetch", "content": json.dumps({"resultRef": "r-obs", "data": "O" * 3000})},
        ]
        # Target small enough to only evict 1 item -> old snapshot (tier 2) must be folded before obs (tier 4) and ref (tier 5).
        _compacted, evicted = await _micro_compact_slice(
            messages,
            target_tokens_to_save=400,
            recent_protect_rounds=0,
            current_round=10,
        )
        self.assertTrue(len(evicted) >= 1)
        self.assertEqual(evicted[0]["callId"], "snap1")
        self.assertNotIn("ref1", {e["callId"] for e in evicted})


if __name__ == "__main__":
    unittest.main()
