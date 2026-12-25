import json
import unittest
from types import SimpleNamespace

from dv_agent.browser_state import StateIntegrityError
from dv_agent.execution import ExecutionLedger
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.runtime import RunContext, RunSession, TaskRuntime, ToolRegistry


def _make_runner_env(model_complete, *, host_fn=None):
    events = []

    async def host(method, args=None, timeout=None):
        if host_fn:
            return await host_fn(method, args, timeout)
        if method == "run.checkpoint":
            return {"sequence": args["sequence"]}
        if method == "toolResult.save":
            return {"ref": "ref_1", "totalChars": len(args["content"])}
        return {}

    async def event(name, **payload):
        events.append((name, payload))

    async def changed():
        pass

    config = SimpleNamespace(
        settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
        secret=lambda _k: "",
    )
    runtime = TaskRuntime(config, SimpleNamespace(complete=model_complete), SimpleNamespace(tools=lambda: []), host, event, changed, [])
    run = {
        "runId": "run-d",
        "chatId": "chat-d",
        "modelId": "m1",
        "tabId": "tab-1",
        "kind": "agent",
        "mode": "craft",
        "status": "running",
        "timing": {"elapsedMs": 0},
        "todos": [],
        "artifacts": [],
        "metrics": {"modelRequests": 0, "toolCalls": 0, "toolErrors": 0, "systemPreloads": 0, "compactions": 0},
        "taskState": {},
    }
    chat = {"id": "chat-d", "messages": [{"role": "user", "content": "go"}], "traces": [], "context": {"tokens": 0, "limit": 128000}}
    session = RunSession(runtime, run)
    context = RunContext(run, chat, {"id": "m1"}, "", ToolRegistry(), session, None, "go", "")
    session.context = context
    runtime.runs["run-d"] = session
    ledger = ExecutionLedger(run, config.settings, session.response_clock)
    runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=10)
    return runner, context, run, chat, events


class TestReactLoopBatchD(unittest.IsolatedAsyncioTestCase):
    async def test_cross_node_counters_and_media_persist_while_node_rounds_reset(self):
        calls_seen = []

        async def do_read(args):
            calls_seen.append(args)
            return {"ok": True}

        step = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal step
            step += 1
            if step == 1:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if step == 2:
                return {"content": "node1 done", "tool_calls": [], "reasoning": ""}
            if step == 3:
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            return {"content": "node2 done", "tool_calls": [], "reasoning": ""}

        runner, context, _run, _chat, _events = _make_runner_env(complete)
        context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )
        runner.media.image_store["ref1"] = {"url": "data:image/png;base64,AA=="}

        await runner.run(context)
        self.assertEqual(runner.total_tool_rounds, 1)
        self.assertEqual(runner.tool_counts["browser_snapshot"], 1)
        self.assertIn("ref1", runner.media.image_store)

        await runner.run(context)
        self.assertEqual(runner.total_tool_rounds, 2)
        self.assertEqual(runner.tool_counts["browser_snapshot"], 2)
        self.assertIn("ref1", runner.media.image_store)

    async def test_offloading_and_untrusted_wrapping_and_state_integrity_propagation(self):
        huge_text = "x" * 30000

        async def do_read(_args):
            return {"text": huge_text}

        async def do_bad(_args):
            raise RuntimeError("boom")

        step = 0

        async def complete(_cfg, _key, _msgs, _tools, delta, **kw):
            nonlocal step
            step += 1
            if step == 1:
                await delta("thinking...")
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            return {"content": "done", "tool_calls": [], "reasoning": ""}

        runner, context, _run, chat, events = _make_runner_env(complete)
        context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )
        await runner.run(context)
        tool_msg = next(m for m in chat["messages"] if m.get("role") == "tool")
        self.assertIn("resultRef", tool_msg["content"])
        self.assertIn("<untrusted_page_content ", tool_msg["content"])
        self.assertTrue(any(name == "delta" for name, _ in events))

        # StateIntegrityError propagates out of runner.run
        def boom_outcome(*_a, **_kw):
            raise StateIntegrityError()

        runner.browser_state.on_tool_outcome = boom_outcome
        step = 0
        with self.assertRaises(StateIntegrityError):
            await runner.run(context)

    async def test_consecutive_circuit_broken_rounds_force_soft_land(self):
        step = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **kw):
            nonlocal step
            step += 1
            if step <= 2:
                return {
                    "content": "",
                    "tool_calls": [{"id": f"c_{step}", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}],
                    "reasoning": "",
                }
            return {"content": "已因工具熔断停止。", "tool_calls": [], "reasoning": ""}

        runner, context, run, chat, _events = _make_runner_env(complete)

        async def dummy_eval(_args):
            return {"ok": True}

        context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {}}}},
            dummy_eval,
            classification="side_effect",
        )
        context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {}}}},
            dummy_eval,
            classification="side_effect",
        )
        runner.ledger.disabled_tools.add("browser_evaluate")
        res = await runner.run(context)
        self.assertTrue(res["circuit_broken"])
        self.assertEqual(step, 3)
        self.assertEqual(run.get("settleReasonCode"), "blocker_unrecoverable")
        blockers = (run.get("executionFacts") or {}).get("blockers") or []
        self.assertTrue(any(b.get("code") == "TOOL_DISABLED" and b.get("active") for b in blockers))
        self.assertEqual(chat["messages"][-1]["content"], "已因工具熔断停止。")


if __name__ == "__main__":
    unittest.main()
