import asyncio
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from dv_agent.artifact_receipts import artifact_host
from dv_agent.dsml import fill_missing_tool_responses
from dv_agent.errors import AppError
from dv_agent.local_compute import invocation
from dv_agent.tool_registry import ExecutionPolicy, ToolRegistry


class TestToolExecutionBoundary(unittest.IsolatedAsyncioTestCase):
    def operation(self, timeout, prepare=None, commit=None):
        async def identity(args):
            return args
        registry = ToolRegistry()
        registry.register({"function": {"name": "sample"}}, prepare or identity,
                          execution=ExecutionPolicy("isolated", timeout, "sample"), commit=commit)
        return registry

    async def test_worker_deadlines_crash_cancel_and_reuse(self):
        children = []
        launched = asyncio.Event()
        script = "import time; time.sleep(120)"
        spawn = asyncio.create_subprocess_exec

        async def launch(*command, **options):
            child = await spawn(sys.executable, "-c", script, **options)
            children.append(child)
            launched.set()
            return child

        with patch("dv_agent.local_compute.asyncio.create_subprocess_exec", side_effect=launch):
            for _ in range(2):
                with self.assertRaises(AppError) as error:
                    await self.operation(.2).call("sample", {})
                self.assertEqual(error.exception.code, "TOOL_TIMEOUT")
                self.assertIsNotNone(children[-1].returncode)
            launched.clear()
            task = asyncio.create_task(self.operation(20).call("sample", {}))
            await asyncio.wait_for(launched.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNotNone(children[-1].returncode)
            script = "import sys; sys.exit(4)"
            with self.assertRaises(AppError) as error:
                await self.operation(5).call("sample", {})
            self.assertEqual(error.exception.code, "WORKER_FAILED")
            script = 'import sys,json; print(json.dumps({"result":json.load(sys.stdin)["arguments"]}))'
            self.assertEqual(await self.operation(5).call("sample", {"answer": 42}), {"answer": 42})
            self.assertTrue(all(p.returncode is not None for p in children))

    async def test_budget_checked_before_prepare(self):
        ledger = SimpleNamespace(limits={"maxActiveMs": 1000}, active_ms=lambda: 900)
        with invocation({}, ledger), self.assertRaises(AppError) as error:
            await self.operation(5).call("sample", {})
        self.assertEqual(error.exception.code, "TOOL_BUDGET")

    async def test_cancel_during_host_commit_reconciles_receipt(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        async def remote(method, args):
            started.set()
            await finish.wait()
            return {"id": "verified", "name": "result.xlsx"}

        trace = {}
        call_host = artifact_host(remote, SimpleNamespace())
        with invocation(trace, None):
            task = asyncio.create_task(call_host("artifact.write", {}))
            await started.wait()
            self.assertEqual(trace["executionPhase"], "submitting")
            task.cancel()
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(trace["executionPhase"], "committed")
        self.assertEqual(trace["artifactReceipts"][0]["id"], "verified")

    async def test_scoped_image_receipts_overwrite_and_crop(self):
        from test_uncertain_actions import _make_runtime

        runtime, session, run, _ = _make_runtime()
        run["deliverables"] = []
        runtime.browser_tools = [{"type": "function", "function": {"name": "readImage", "parameters": {}}}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "chart.png"
            key = "0123456789abcdef"
            receipt = {"id": key, "name": path.name, "path": str(path), "mimeType": "image/png"}

            async def remote(method, args, **options):
                self.assertEqual(args["runId"], run["runId"])
                self.assertTrue(args["scoped"])
                if method == "artifact.list":
                    return [dict(receipt)]
                if method == "workspace.exec":
                    return {"artifacts": [dict(receipt)]}
                self.assertEqual(method, "artifact.write")
                return dict(receipt)

            runtime.host = remote
            registry = runtime.make_tools(run, session)
            media = session.media
            for version, tool, color in [("v1", "workspace_exec", "red"), ("v2", "artifact_write", "blue")]:
                Image.new("RGB", (5, 5), color).save(path)
                receipt["version"] = version
                args = {"code": "pass", "outputs": [path.name]} if tool == "workspace_exec" else {
                    "name": path.name, "encoding": "base64", "content": base64.b64encode(path.read_bytes()).decode()
                }
                await registry.call(tool, args)
                self.assertNotIn("b64", media.image_store[key])
                result = await registry.call("readImage", {"source": {"type": "imageRef", "id": key}})
                self.assertEqual(result["version"], version)
                self.assertEqual(result["meta"]["name"], "chart.png")
                media.ingest_tool_result_details("readImage", "read", result, 1)
                crop = await registry.call("image_crop", {"imageId": key, "x": 0, "y": 0, "width": 4, "height": 4})
                raw = base64.b64decode(media.image_store[crop["imageId"]]["b64"])
                pixel = Image.open(io.BytesIO(raw)).convert("RGB").getpixel((0, 0))
                self.assertEqual(pixel, (255, 0, 0) if color == "red" else (0, 0, 255))
            media.clear()
            result = await registry.call("readImage", {"source": {"type": "imageRef", "id": key}})
            self.assertEqual(result["version"], "v2")

    async def test_batch_timeout_continues_but_user_cancel_skips_followup(self):
        from test_uncertain_actions import _make_runtime

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                runtime, session, run, chat = _make_runtime()
                ready = asyncio.Event()
                followups = []

                async def prepare(_args):
                    ready.set()
                    await asyncio.Future()

                async def followup(_args):
                    followups.append(True)
                    return {"ok": True}

                def register(name, handler, **kwargs):
                    session.context.tools.register({"type": "function", "function": {
                        "name": name, "description": "fixture", "parameters": {"type": "object"}
                    }}, handler, classification="readonly", **kwargs)

                register("doc_read", prepare, execution=ExecutionPolicy("isolated", 10 if cancel else .1, "sample"))
                register("web_fetch", followup)
                turn = 0

                async def complete(*_args, **_kwargs):
                    nonlocal turn
                    turn += 1
                    if turn > 1:
                        return {"content": "完成。", "tool_calls": [], "reasoning": ""}
                    calls = [{"id": n, "type": "function", "function": {"name": n, "arguments": "{}"}}
                             for n in ("doc_read", "web_fetch")]
                    return {"content": "", "tool_calls": calls, "reasoning": ""}

                runtime.model = SimpleNamespace(complete=complete)
                session.task = asyncio.create_task(runtime._execute(session))
                await asyncio.wait_for(ready.wait(), 5)
                if cancel:
                    await runtime.stop(run_id=run["runId"])
                await asyncio.wait_for(session.task, 5)
                trace = next(t for t in chat["traces"] if t["name"] == "doc_read")
                self.assertEqual(trace["invocationStatus"], "cancelled" if cancel else "timeout")
                self.assertEqual(trace["resultState"], "none")
                self.assertEqual(bool(followups), not cancel)
                if cancel:
                    msg = next(m for m in chat["messages"] if m.get("tool_call_id") == "web_fetch")
                    self.assertIn("未执行", msg["content"])
                    self.assertEqual(chat["messages"][-1]["content"], "已停止。")
                    self.assertFalse(run.get("unresolvedUncertainActions"))

    def test_repair_preserves_legacy_uncertainty_and_marks_queued_calls(self):
        chat = {"messages": [{"role": "assistant", "tool_calls": [{"id": "old"}, {"id": "queued"}]}]}
        fill_missing_tool_responses(chat, {"status": "cancelled", "undispatchedCallIds": ["queued"]})
        self.assertIn("结果未知", json.loads(chat["messages"][1]["content"])["error"])
        self.assertIn("未执行", json.loads(chat["messages"][2]["content"])["error"])
