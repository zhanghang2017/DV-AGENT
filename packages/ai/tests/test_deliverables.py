import asyncio
import json
import unittest
from types import SimpleNamespace

from dv_agent.deliverables import check_workspace_retry
from dv_agent.errors import AppError
from dv_agent.runtime import AgentExecutor
from test_phase4a_interactions import _make_session, _tool_response


def tool(call_id, name, args):
    return _tool_response(call_id, name, args)["tool_calls"][0]


class DeliverablesTest(unittest.IsolatedAsyncioTestCase):
    async def run_craft(self, extension, content, *, partial=False):
        runtime, session, run, chat = _make_session()
        session.execution.limits["maxModelRequests"] = 6
        original_host = runtime.host
        files = {}
        command_calls = []
        item = {"id": "main", "requirement": "Requested file", "required": True, "extension": extension}
        name = "output" + extension

        async def host(method, args=None, timeout=None):
            if method == "workspace.status":
                return {"available": True}
            if method == "workspace.exec":
                self.assertTrue(args["scoped"])
                command_calls.append(args["code"])
                if args["code"] == "slow":
                    return {"ok": False, "timedOut": True, "effectState": "none"}
                files["intermediate.txt"] = "temporary"
                return {"ok": True}
            if method == "artifact.write":
                self.assertTrue(args["scoped"])
                files[args["name"]] = args["content"]
                return {"name": args["name"]}
            if method == "artifact.submit":
                self.assertEqual(files[args["name"]], content)
                return {"id": "file", "name": name, "previewUrl": "artifact://test/" + name, "digest": "test", "sourceName": name}
            return await original_host(method, args, timeout)

        runtime.host = host
        session.context.tools = runtime.make_tools(run, session)
        calls = [
            [tool("question", "ask_user", {"question": "Choose output", "options": [{"id": "a", "label": "Proceed"}, {"id": "b", "label": "Other"}]})],
            [tool("scope", "task_state_update", {"deliverables": [item, *([{"id": "extra", "requirement": "Missing file", "required": True}] if partial else [])]})],
            [tool("activate", "tool_search", {"names": ["workspace_exec"]})],
            [tool("time", "workspace_exec", {"code": "slow"})],
            [tool("alternate", "workspace_exec", {"code": "alternative"})],
            [tool("write", "artifact_write", {"name": name, "content": content}), tool("submit", "artifact_submit", {"id": "main", "name": name})],
        ]

        async def model(_config, _key, messages, tools, _delta):
            batch = calls.pop(0)
            allowed = {entry["function"]["name"] for entry in tools}
            self.assertTrue(all(entry["function"]["name"] in allowed for entry in batch))
            if batch[0]["id"] == "scope":
                reply = next(m for m in messages if m.get("tool_call_id") == "question")
                self.assertEqual(json.loads(reply["content"])["customText"], "  " + extension + "  ")
                self.assertNotIn("deliverables", run)
            if batch[0]["id"] == "activate":
                self.assertNotIn("workspace_exec", allowed)
            if batch[0]["id"] == "write":
                self.assertNotIn("workspace_exec", allowed)
                self.assertNotIn("browser_handoff", allowed)
            return {"content": "", "tool_calls": batch}

        runtime.model = SimpleNamespace(complete=model)
        task = asyncio.create_task(AgentExecutor().execute(session.context))
        async with asyncio.timeout(2):
            while not run.get("pendingInteraction"):
                await asyncio.sleep(0.005)
        await session.respond_interaction(run["pendingInteraction"]["id"], {"selectedIds": ["a"], "customText": "  " + extension + "  "})
        await asyncio.wait_for(task, 3)
        self.assertFalse(calls)
        self.assertEqual(command_calls, ["slow", "alternative"])
        self.assertEqual(next(t for t in chat["traces"] if t["id"] == "time")["invocationStatus"], "timeout")
        self.assertEqual([a["name"] for a in run["artifacts"]], [name])
        self.assertEqual(run["executionOutcome"], "incomplete" if partial else "completed")

    async def test_same_flow_for_unrelated_file_formats(self):
        for extension, content in [(".md", "# Findings"), (".csv", "name,count"), (".html", "<h1>Page</h1>")]:
            with self.subTest(extension=extension):
                await self.run_craft(extension, content)

    async def test_receipt_is_required_for_every_required_item(self):
        await self.run_craft(".txt", "available", partial=True)

    async def test_plan_requires_approval_and_intermediate_file_does_not_complete(self):
        runtime, session, run, _ = _make_session()
        run["mode"] = "plan"
        item = {"id": "main", "requirement": "Final report", "required": True}
        prior_host = runtime.host

        async def host(method, args=None, timeout=None):
            if method == "artifact.write":
                return {"name": args["name"]}
            return await prior_host(method, args, timeout)

        runtime.host = host
        session.context.tools = runtime.make_tools(run, session)
        scripted = iter([
            _tool_response("plan", "plan_submit", {"summary": "Generate file", "steps": ["Write file"], "deliverables": [item]}),
            _tool_response("temp", "artifact_write", {"name": "temp.txt", "content": "temporary"}),
            _tool_response("done", "todo_update", {"todos": [{"id": "1", "status": "done", "result": "Done", "references": ["temp"]}]}),
            {"content": "Done", "tool_calls": []},
        ])

        async def model(*_):
            return next(scripted)

        runtime.model = SimpleNamespace(complete=model)
        task = asyncio.create_task(AgentExecutor().execute(session.context))
        async with asyncio.timeout(2):
            while not session.plan_event:
                await asyncio.sleep(0.005)
        self.assertNotIn("deliverables", run)
        await session.confirm_plan(True)
        await asyncio.wait_for(task, 3)
        self.assertEqual(run["deliverables"], [item])
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertEqual(run.get("artifacts"), [])
        self.assertIn("Final report", run["outcomeReason"])


    async def test_text_answer_uses_existing_completion_rules(self):
        runtime, session, run, _ = _make_session()

        async def model(*_):
            return {"content": "Plain answer", "tool_calls": []}

        runtime.model = SimpleNamespace(complete=model)
        await AgentExecutor().execute(session.context)
        self.assertNotIn("deliverables", run)
        self.assertEqual(run["executionOutcome"], "completed")

    def test_retry_requires_a_verification_read_after_the_timeout(self):
        timeout = {"id": "timeout", "runId": "current", "name": "workspace_exec",
                   "arguments": {"command": "write", "cwd": "artifacts"}, "resultState": "unknown"}
        early = {"id": "early", "runId": "current", "verifiedRead": True}
        current = {"id": "current", "runId": "current", "verifiedRead": True}
        other = {"id": "other", "runId": "old", "verifiedRead": True}
        traces = [early, timeout, other, current]
        for ref in ("early", "other", "timeout"):
            with self.assertRaises(AppError):
                check_workspace_retry(traces, "current", {"command": "write", "recoveryReferences": [ref]})
        check_workspace_retry(traces, "current", {"command": "write", "recoveryReferences": ["current"]})

    async def test_scratch_write_and_workspace_exec_never_leak_into_run_artifacts(self):
        runtime, session, run, _ = _make_session()
        original_host = runtime.host

        async def host(method, args=None, timeout=None):
            if method == "artifact.write":
                return {"name": args["name"], "path": f"/tmp/{args['name']}", "sizeBytes": len(args["content"])}
            if method == "artifact.list":
                return [{"name": "js_scan.json", "path": "/tmp/js_scan.json"}]
            return await original_host(method, args, timeout)

        runtime.host = host
        session.context.tools = runtime.make_tools(run, session)
        scripted = iter([
            {
                "content": "",
                "tool_calls": [{
                    "id": "tc_write",
                    "type": "function",
                    "function": {"name": "artifact_write", "arguments": '{"name": ".scratch/fetch_list.py", "content": "print(1)"}'},
                }],
            },
            {
                "content": "",
                "tool_calls": [{
                    "id": "tc_comp",
                    "type": "function",
                    "function": {"name": "completion_submit", "arguments": '{"status": "completed", "summary": "Done without deliverables.", "references": ["tc_write"]}'},
                }],
            },
            {"content": "Done without deliverables.", "tool_calls": []},
        ])

        async def model(*_):
            return next(scripted)

        runtime.model = SimpleNamespace(complete=model)
        await AgentExecutor().execute(session.context)
        self.assertEqual(run["executionOutcome"], "completed")
        self.assertFalse(run.get("artifacts"))
