import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.execution import exception_status
from dv_agent.protocol import Peer, VERSION
from dv_agent.runtime import AgentExecutor
from test_uncertain_actions import _make_runtime


class BrowserEvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_preserves_execution_metadata(self):
        peer = Peer()
        future = asyncio.get_running_loop().create_future()
        peer.pending["test"] = future
        data = {"executionStarted": False, "executionId": "eval-1", "scriptStack": "fixture"}
        await peer.dispatch({"v": VERSION, "type": "response", "id": "test", "error": {"message": "invalid script", "code": "EVAL_SYNTAX", "data": data}})
        with self.assertRaises(AppError) as raised:
            await future
        self.assertEqual(raised.exception.data, data)
        self.assertEqual(raised.exception.code, "EVAL_SYNTAX")

    async def test_pre_execution_error_does_not_block_corrected_eval(self):
        await self._exercise_execution_state(False, 2)

    async def test_started_error_requires_verification_before_another_eval(self):
        await self._exercise_execution_state(True, 1)

    async def _exercise_execution_state(self, started, expected_calls):
        runtime, session, run, chat = _make_runtime()
        calls = 0

        async def evaluate(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError("fixture execution error", "EVAL_TIMEOUT" if started else "EVAL_SYNTAX", {"executionStarted": started, "executionId": "eval-1"})
            return {"value": 2}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {"function": {"type": "string"}}}}},
            evaluate,
            classification="side_effect",
        )
        round_no = 0

        async def complete(*_args):
            nonlocal round_no
            round_no += 1
            if round_no <= 2:
                return {"content": "", "tool_calls": [{"id": f"eval-{round_no}", "type": "function", "function": {"name": "browser_evaluate", "arguments": json.dumps({"function": f"() => {round_no}+1"})}}], "reasoning": ""}
            return {"content": "finished", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)
        self.assertEqual(calls, expected_calls)
        first = next(m for m in chat["messages"] if m.get("tool_call_id") == "eval-1")
        self.assertTrue(first["content"].startswith("<untrusted_page_content"))
        self.assertIn('"executionStarted": ' + str(started).lower(), first["content"])
        if started:
            self.assertEqual(len(run["unresolvedUncertainActions"]), 1)
        else:
            self.assertEqual(run.get("unresolvedUncertainActions", []), [])

    def test_eval_timeout_is_a_timeout_status(self):
        self.assertEqual(exception_status(AppError("fixture", "EVAL_TIMEOUT")), "timeout")

    async def test_script_error_locks_uncertain_actions_unless_readonly_or_rolled_back(self):
        runtime, session, run, chat = _make_runtime()
        calls = 0

        async def evaluate(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError(
                    "TypeError: Failed to set props after addComponent",
                    "EVAL_SCRIPT_ERROR",
                    {"executionStarted": True, "executionState": "failed", "executionId": "eval-err"},
                )
            return {"value": "ok"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {"function": {"type": "string"}}}}},
            evaluate,
            classification="side_effect",
        )
        round_no = 0

        async def complete(*_args):
            nonlocal round_no
            round_no += 1
            if round_no <= 2:
                return {"content": "", "tool_calls": [{"id": f"eval-{round_no}", "type": "function", "function": {"name": "browser_evaluate", "arguments": json.dumps({"function": "() => 1+1"})}}], "reasoning": ""}
            return {"content": "done", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)
        # Runtime script error on a writable eval must lock uncertain actions and block blind duplicate replay.
        self.assertEqual(calls, 1)
        self.assertEqual(len(run.get("unresolvedUncertainActions", [])), 1)
        self.assertEqual(run["unresolvedUncertainActions"][0]["effectCertainty"], "unknown")
