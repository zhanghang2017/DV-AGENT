import asyncio
import unittest
from types import SimpleNamespace

from dv_agent.dsml import fill_missing_tool_responses
from dv_agent.errors import AppError
from dv_agent.runtime import RunContext, RunSession, TaskRuntime, ToolRegistry


def _make_runtime(host_fn):
    changed_calls = 0

    async def event(*_args, **_kwargs):
        pass

    async def changed():
        nonlocal changed_calls
        changed_calls += 1

    config = SimpleNamespace(
        settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
        secret=lambda _k: "",
    )
    runtime = TaskRuntime(config, SimpleNamespace(), SimpleNamespace(tools=lambda: []), host_fn, event, changed, [])
    return runtime, lambda: changed_calls


def _attach_session(runtime, run_id, *, tab_id="tab-1", chat_id="chat-1"):
    run = {
        "runId": run_id,
        "chatId": chat_id,
        "modelId": "m1",
        "tabId": tab_id,
        "kind": "agent",
        "mode": "craft",
        "status": "running",
        "timing": {"elapsedMs": 0},
        "todos": [],
        "artifacts": [],
        "metrics": {"modelRequests": 0, "toolCalls": 0, "toolErrors": 0, "systemPreloads": 0, "compactions": 0},
        "taskState": {},
    }
    chat = {"id": chat_id, "messages": [], "traces": []}
    session = RunSession(runtime, run)
    session.context = RunContext(run, chat, {"id": "m1"}, "", ToolRegistry(), session, None, "test", "")
    runtime.runs[run_id] = session
    return session, run, chat


class TestRunFinalizationBatchB(unittest.IsolatedAsyncioTestCase):
    async def test_run_end_non_app_error_app_error_and_timeout_still_clean_up(self):
        for mode in ("app_error", "runtime_error", "timeout"):
            end_calls = 0

            async def host(method, args=None, timeout=None):
                nonlocal end_calls
                if method == "run.checkpoint":
                    return {"sequence": args["sequence"]}
                if method == "run.end":
                    end_calls += 1
                    if mode == "app_error":
                        raise AppError("host app error", "HOST_ERR")
                    if mode == "runtime_error":
                        raise RuntimeError("unexpected transport crash")
                    if mode == "timeout":
                        await asyncio.sleep(1.0)
                return {}

            runtime, get_changed = _make_runtime(host)
            session, run, _chat = _attach_session(runtime, f"run-{mode}")
            session.media.transient_images["k"] = {"is_new": True}
            run["status"] = "succeeded"
            run["executionOutcome"] = "completed"

            await runtime._finalize_session(session, end_timeout=0.05)

            self.assertEqual(end_calls, 1)
            self.assertNotIn(run["runId"], runtime.runs)
            self.assertEqual(session.media.transient_images, {})
            self.assertGreaterEqual(get_changed(), 1)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["executionOutcome"], "completed")
            self.assertTrue(any("run.end:" in err for err in session.finalize_errors))

    async def test_checkpoint_failure_does_not_skip_cleanup_or_run_end(self):
        end_calls = []

        async def host(method, args=None, timeout=None):
            if method == "run.checkpoint":
                raise RuntimeError("sqlite busy")
            if method == "run.end":
                end_calls.append(args["runId"])
            return {}

        runtime, get_changed = _make_runtime(host)
        session, run, _chat = _attach_session(runtime, "run-cp-fail")
        session.media.transient_images["img"] = {"is_new": True}

        await runtime._finalize_session(session)

        self.assertEqual(end_calls, ["run-cp-fail"])
        self.assertNotIn("run-cp-fail", runtime.runs)
        self.assertEqual(session.media.transient_images, {})
        self.assertEqual(get_changed(), 1)
        self.assertTrue(any("checkpoint:" in err for err in session.finalize_errors))

    async def test_startup_failure_and_repeated_stop_are_idempotent(self):
        end_calls = []

        async def host(method, args=None, timeout=None):
            if method == "run.register":
                raise RuntimeError("register failed")
            if method == "run.end":
                end_calls.append(args["runId"])
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            return {}

        runtime, _ = _make_runtime(host)
        with self.assertRaises(RuntimeError):
            await runtime.start({
                "run": {"runId": "run-start-fail", "chatId": "c1", "tabId": "t1", "kind": "agent", "modelId": "m1"},
                "chat": {"id": "c1", "messages": [{"role": "user", "content": "hi"}], "traces": []},
                "model": {"id": "m1"},
                "config": {"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
            })
        self.assertEqual(end_calls, ["run-start-fail"])
        self.assertNotIn("run-start-fail", runtime.runs)

        # Repeated concurrent stop() on an active session without task
        end_calls.clear()
        session, run, _ = _attach_session(runtime, "run-stop-twice")
        await asyncio.gather(runtime.stop(run_id="run-stop-twice"), runtime.stop(run_id="run-stop-twice"))
        self.assertEqual(end_calls, ["run-stop-twice"])
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertNotIn("run-stop-twice", runtime.runs)

    async def test_parallel_subtasks_cancelled_and_other_session_isolated(self):
        async def host(method, args=None, timeout=None):
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            if method == "run.end" and args["runId"] == "run-1":
                raise RuntimeError("boom on run-1")
            return {}

        runtime, _ = _make_runtime(host)
        s1, _r1, _c1 = _attach_session(runtime, "run-1", tab_id="t1", chat_id="c1")
        s2, _r2, _c2 = _attach_session(runtime, "run-2", tab_id="t2", chat_id="c2")

        cancelled_flag = False

        async def worker():
            nonlocal cancelled_flag
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_flag = True
                raise

        s1.parallel_tracker.register(asyncio.create_task(worker()))
        await asyncio.sleep(0)
        await runtime._finalize_session(s1)

        self.assertTrue(cancelled_flag)
        self.assertNotIn("run-1", runtime.runs)
        self.assertIn("run-2", runtime.runs)

    def test_fill_missing_tool_responses_scopes_to_current_run_start_index(self):
        chat = {
            "messages": [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "old_call", "type": "function", "function": {"name": "a", "arguments": "{}"}}]},
                {"role": "user", "content": "new"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                    {"id": "c2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "{}"},
            ]
        }
        run = {"messageStartIndex": 2, "stopReason": "budget_exhausted"}
        added = fill_missing_tool_responses(chat, run)
        self.assertEqual(added, 1)
        # Old missing tool_call before messageStartIndex=2 is untouched; c2 is filled.
        self.assertEqual(len(chat["messages"]), 6)
        self.assertEqual(chat["messages"][-1]["tool_call_id"], "c2")
        self.assertIn("执行预算已用尽", chat["messages"][-1]["content"])


if __name__ == "__main__":
    unittest.main()
