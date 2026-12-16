import unittest
from types import SimpleNamespace

from dv_agent.app import Application
from dv_agent.errors import AppError
from dv_agent.runtime import RunSession, TaskRuntime


def _make_app_with_runs(*run_ids):
    async def host(_method, _args=None, timeout=None):
        return {}

    async def event(*_args, **_kwargs):
        pass

    async def changed():
        pass

    config = SimpleNamespace(
        settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
        secret=lambda _k: "",
    )
    runtime = TaskRuntime(config, SimpleNamespace(), SimpleNamespace(tools=lambda: []), host, event, changed, [])
    for idx, rid in enumerate(run_ids):
        run = {"runId": rid, "chatId": f"chat-{idx}", "tabId": f"tab-{idx}", "status": "running", "timing": {"elapsedMs": 0}}
        runtime.runs[rid] = RunSession(runtime, run)
    app = Application(SimpleNamespace(event=event, request=host, closed=False))
    app.config = config
    app.mcp = SimpleNamespace(state=lambda: [])
    app.runtime = runtime
    return app, runtime


class TestSessionRoutingBatchC(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_runs_require_explicit_run_id_except_single_or_stop_all(self):
        _app, runtime = _make_app_with_runs("run-1", "run-2")

        with self.assertRaises(AppError) as ctx:
            await runtime.permission(True)
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_RUN")

        with self.assertRaises(AppError) as ctx2:
            await runtime.start_handoff("takeover")
        self.assertEqual(ctx2.exception.code, "AMBIGUOUS_RUN")

        # Explicit run_id only affects that session
        await runtime.permission(True, run_id="run-1")
        self.assertEqual(runtime.runs["run-1"].running["status"], "waiting_permission")
        self.assertEqual(runtime.runs["run-2"].running["status"], "running")

        # Single run allows omitting run_id
        _app1, runtime1 = _make_app_with_runs("run-solo")
        await runtime1.permission(True)
        self.assertEqual(runtime1.runs["run-solo"].running["status"], "waiting_permission")

    async def test_app_idle_and_snapshot_project_running_from_runs(self):
        app, runtime = _make_app_with_runs("run-1", "run-2")
        self.assertFalse(hasattr(runtime, "running"))
        self.assertFalse(hasattr(runtime, "checkpoint"))

        with self.assertRaises(AppError) as ctx:
            app.idle()
        self.assertEqual(ctx.exception.code, "BUSY")

        snap = app.snapshot()
        self.assertEqual(len(snap["runs"]), 2)
        self.assertEqual(snap["running"]["runId"], "run-1")


if __name__ == "__main__":
    unittest.main()
