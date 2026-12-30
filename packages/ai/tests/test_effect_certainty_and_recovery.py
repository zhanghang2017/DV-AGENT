"""Regression tests for Phase 2 (P0-03): Independent invocationStatus vs effectCertainty & partial-write recovery."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.runtime import AgentExecutor
from dv_agent.tool_registry import default_normalize_outcome
from test_uncertain_actions import _make_runtime


class EffectCertaintyMatrixTests(unittest.IsolatedAsyncioTestCase):
    def test_mcp_is_error_distinguishes_writable_vs_readonly_and_rollback(self) -> None:
        # Writable MCP tool failing mid-flight -> invocation failed, effect unknown
        out_write = default_normalize_outcome("mcp_write", {"isError": True, "content": [{"type": "text", "text": "step 2 failed"}]}, protocol="mcp", tracks_uncertain=True)
        self.assertEqual(out_write.status, "failed")
        self.assertEqual(out_write.effect_certainty, "unknown")

        # Readonly MCP tool failing -> not_applied
        out_ro = default_normalize_outcome("mcp_read", {"isError": True, "content": [{"type": "text", "text": "404"}]}, protocol="mcp", tracks_uncertain=False)
        self.assertEqual(out_ro.status, "failed")
        self.assertEqual(out_ro.effect_certainty, "not_applied")

        # Atomic rollback confirmed -> not_applied
        out_rb = default_normalize_outcome("mcp_write", {"isError": True, "rolledBack": True}, protocol="mcp", tracks_uncertain=True)
        self.assertEqual(out_rb.status, "failed")
        self.assertEqual(out_rb.effect_certainty, "not_applied")

    async def test_partial_write_failure_records_unknown_effect_and_prevents_duplicate_component(self) -> None:
        """Component creation succeeds then prop assignment throws -> must not replay creation; reuse after readback."""
        runtime, session, run, chat = _make_runtime()
        created_components: list[str] = []

        async def evaluate(args):
            fn = args.get("function", "")
            if "addComponent" in fn:
                created_components.append("comp_1")
                raise AppError(
                    "TypeError: Cannot set property style of undefined",
                    "PLAYWRIGHT_MCP_TOOL_ERROR",
                    {
                        "executionStarted": True,
                        "executionState": "failed",
                        "invocationStatus": "failed",
                        "effectCertainty": "unknown",
                    },
                )
            return {"ok": True}

        async def snapshot(_args):
            return {"components": list(created_components)}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {"function": {"type": "string"}}}}},
            evaluate,
            classification="side_effect",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            snapshot,
            classification="readonly",
        )

        round_no = 0

        async def complete(*_args):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_evaluate", "arguments": json.dumps({"function": "() => { sdk.addComponent(); sdk.setProps(bad); }"})}}], "reasoning": ""}
            if round_no == 2:
                # Model tries to blindly replay the exact same creation script -> must be blocked!
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "browser_evaluate", "arguments": json.dumps({"function": "() => { sdk.addComponent(); sdk.setProps(bad); }"})}}], "reasoning": ""}
            if round_no == 3:
                # Model inspects state with readonly browser_snapshot
                return {"content": "", "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            return {"content": "已发现组件已创建，停止重复写入。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        # Exactly one component created; second blind replay blocked by uncertain action guard.
        self.assertEqual(created_components, ["comp_1"])
        c1_trace = next(t for t in chat["traces"] if t.get("id") == "c1")
        self.assertEqual(c1_trace.get("invocationStatus"), "failed")
        self.assertEqual(c1_trace.get("effectCertainty"), "unknown")
        self.assertEqual(len(run.get("unresolvedUncertainActions", [])), 1)

    async def test_rolled_back_or_trusted_readonly_failure_does_not_lock_uncertain_actions(self) -> None:
        runtime, session, run, _chat = _make_runtime()
        calls = 0

        async def evaluate(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError(
                    "rolled back",
                    "PLAYWRIGHT_MCP_TOOL_ERROR",
                    {"executionStarted": True, "executionState": "failed", "rolledBack": True},
                )
            if calls == 2:
                raise AppError(
                    "readonly probe confirmed",
                    "PLAYWRIGHT_MCP_TOOL_ERROR",
                    {"executionStarted": True, "executionState": "failed", "trustedReadOnly": True},
                )
            return {"ok": True}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {"function": {"type": "string"}}}}},
            evaluate,
            classification="side_effect",
        )
        round_no = 0

        async def complete(*_args):
            nonlocal round_no
            round_no += 1
            if round_no <= 3:
                return {"content": "", "tool_calls": [{"id": f"e{round_no}", "type": "function", "function": {"name": "browser_evaluate", "arguments": json.dumps({"function": f"() => {round_no}"})}}], "reasoning": ""}
            return {"content": "ok", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)
        self.assertEqual(calls, 3)
        self.assertEqual(run.get("unresolvedUncertainActions", []), [])


if __name__ == "__main__":
    unittest.main()
