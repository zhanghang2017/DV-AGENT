import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.browser_tools import register_browser_tools
from dv_agent.execution import ExecutionLedger
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.runtime import RunContext, RunSession, TaskRuntime, ToolRegistry
from dv_agent.workspace_tools import register_workspace_tools


def _make_env(complete_fn, *, browser_defs=None):
    async def host(method, args=None, timeout=None):
        if method == "run.checkpoint":
            return {"sequence": args["sequence"]}
        if method == "browser.run":
            return {"tabId": "tab-1", "result": {"url": "https://example.com", "text": "ok"}}
        return {}

    async def event(*_a, **_kw):
        pass

    async def changed():
        pass

    config = SimpleNamespace(
        settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
        secret=lambda _k: "",
    )
    runtime = TaskRuntime(config, SimpleNamespace(complete=complete_fn), SimpleNamespace(tools=lambda: []), host, event, changed, browser_defs or [])
    run = {
        "runId": "run-e",
        "chatId": "chat-e",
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
        "visualState": {
            "active": True,
            "pageKey": "https://example.com",
            "pageRevision": 0,
            "implRevision": 1,
            "zoneRevisions": {"z1": 1},
            "verifiedZones": {"z1": {"implRevision": 1}},
        },
    }
    chat = {"id": "chat-e", "messages": [{"role": "user", "content": "go"}], "traces": [], "context": {"tokens": 0, "limit": 128000}}
    session = RunSession(runtime, run)
    registry = ToolRegistry()
    register_workspace_tools(registry, session, run, host, config)
    register_browser_tools(registry, session, run, host, browser_defs or [])
    context = RunContext(run, chat, {"id": "m1"}, "", registry, session, None, "go", "")
    session.context = context
    runtime.runs["run-e"] = session
    ledger = ExecutionLedger(run, config.settings, session.response_clock)
    runner = ReactLoopRunner(context, ledger, system={"role": "system", "content": "sys"}, max_tool_rounds=10)
    return runner, context, run, chat, registry


class TestToolContractBatchE(unittest.IsolatedAsyncioTestCase):
    async def test_descriptors_and_workspace_timeout_normalization(self):
        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            return {"content": "ok", "tool_calls": [], "reasoning": ""}

        browser_defs = [
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {}}}},
        ]
        runner, context, run, _chat, registry = _make_env(complete, browser_defs=browser_defs)

        read_desc = registry.descriptor("browser_snapshot")
        self.assertTrue(read_desc.untrusted_output)
        self.assertTrue(read_desc.evidence_eligible)
        self.assertTrue(read_desc.streak_scoped)

        ws_desc = registry.descriptor("workspace_exec")
        self.assertIsNotNone(ws_desc.pre_dispatch)
        self.assertIsNotNone(ws_desc.normalize_result)
        norm = ws_desc.normalize_result("workspace_exec", {"timedOut": True, "effectState": "none"})
        self.assertEqual(norm.status, "failed")
        self.assertEqual(norm.diagnostic_status, "timeout")
        self.assertEqual(norm.effect_certainty, "not_applied")
        self.assertEqual(norm.result["errorCode"], "TOOL_TIMEOUT")

        # visibility_check on browser_task_resolve and artifact_submit
        self.assertFalse(registry.descriptor("browser_task_resolve").visibility_check(run))
        run["browserBlock"] = {"state": "blocked"}
        self.assertTrue(registry.descriptor("browser_task_resolve").visibility_check(run))
        self.assertFalse(registry.descriptor("artifact_submit").visibility_check(run))

    async def test_pre_dispatch_rejection_and_domain_invalidation_via_hooks(self):
        step = 0

        async def complete(_cfg, _key, _msgs, _tools, _delta, **_kw):
            nonlocal step
            step += 1
            if step == 1:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}], "reasoning": ""}
            return {"content": "done", "tool_calls": [], "reasoning": ""}

        browser_defs = [
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {}}}},
        ]
        runner, context, run, chat, _reg = _make_env(complete, browser_defs=browser_defs)
        run["browserBlock"] = {"state": "blocked", "tabId": "tab-1", "targetUrl": "https://example.com", "reason": "login"}
        await runner.run(context)
        self.assertEqual(chat["traces"][0]["invocationStatus"], "failed")
        self.assertIn("BROWSER_RECHECK_REQUIRED", chat["traces"][0]["errorCode"])
        # Pre-dispatch rejection must preserve visual verification
        self.assertIn("z1", run["visualState"]["verifiedZones"])

        # Now clear browserBlock and run browser_click -> domain_update invalidates visual verification
        run.pop("browserBlock", None)
        step = 0
        await runner.run(context)
        self.assertEqual(run["visualState"]["verifiedZones"], {})


if __name__ == "__main__":
    unittest.main()
