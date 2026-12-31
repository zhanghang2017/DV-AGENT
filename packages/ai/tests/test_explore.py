import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from dv_agent.errors import AppError, BudgetExceeded
from dv_agent.execution import ExecutionLedger
from dv_agent.explore import configure, guard_reads, prepare, register_explore
from dv_agent.model import ModelClient
from dv_agent.runtime import RunContext, ToolRegistry
from dv_agent.parallel import run_parallel_tasks
from dv_agent.tool_registry import register_tool_result_read
from dv_agent.workspace_tools import register_workspace_tools


class ExploreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.model = {"baseURL": "https://example.invalid", "model": "test", "reasoningEffort": "high"}
        env = patch.dict(os.environ, DV_AGENT_EXPLORE_MODE="disabled",
                         DV_AGENT_EXPLORE_VERIFIED=json.dumps([[self.model["baseURL"], "test"]]))
        env.start()
        self.addCleanup(env.stop)

    def test_server_policy(self):
        for field in ("role", "modelId", "_disableThinking", "allowedTools"):
            with self.assertRaises(AppError):
                prepare({"tasks": [{"id": "a", "prompt": "read", field: "explore"}]})
        cfg = dict(self.model, model="unknown")
        configure(cfg, "disabled", {})
        self.assertEqual(cfg["reasoningEffort"], "low")
        self.assertNotIn("_disableThinking", cfg)
        cfg["_disableThinking"] = True
        configure(cfg, None, {})
        self.assertNotIn("_disableThinking", cfg)

    async def test_http_isolation(self):
        seen = []

        async def reply(request):
            body = json.loads(request.content)
            seen.append(body)
            if body.get("thinking") and len(seen) == 1:
                return httpx.Response(400, text="thinking rejected")
            if len(seen) == 4:
                return httpx.Response(422, text="stream_options")
            if len(seen) == 6:
                return httpx.Response(200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 2, "reasoning_tokens": 1},
                                                 "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

        client = ModelClient.__new__(ModelClient)
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        self.addAsyncCleanup(client.client.aclose)
        cfg = self.model.copy()
        configure(cfg, "disabled", {})

        async def delta(*args):
            pass

        async def send(config):
            await client.complete(config, "", [], [], delta)

        with self.assertRaises(AppError):
            await send(cfg)
        self.assertEqual(len(seen), 1)
        await asyncio.gather(send(cfg), send(self.model))
        self.assertEqual(seen[1]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", seen[1])
        self.assertNotIn("thinking", seen[2])
        self.assertEqual(seen[2]["reasoning_effort"], "high")
        await client.complete(cfg, "", [], [], delta, on_usage=lambda _: None)
        self.assertEqual(len(seen), 5)
        self.assertTrue(all(p["thinking"] == {"type": "disabled"} for p in seen[3:]))
        with self.assertRaises(AppError) as unexpected:
            await send(cfg)
        self.assertEqual(unexpected.exception.code, "EXPLORE_REASONING")

    def test_off_is_not_registered(self):
        with patch.dict(os.environ, DV_AGENT_EXPLORE_MODE="off"):
            registry = ToolRegistry()
            register_explore(registry, None, None)
            self.assertNotIn("explore", registry.entries)

    async def test_timeout_and_parent_cancel(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def read(_args):
            return {"value": "a"}

        class Worker:
            async def execute(self, child):
                try:
                    await child.tools.call("read", {"ref": "x"})
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

        registry = ToolRegistry()
        registry.register({"type": "function", "function": {"name": "read"}}, read,
                          classification="readonly", capabilities={"exploreEligible": True})
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxActiveMs": 100}}),
                             model=None, checkpoint=None)
        parent = RunContext({"runId": "parent"}, {"id": "c", "messages": []}, self.model, "", registry, rt)
        async def launch():
            return await run_parallel_tasks(parent, prepare({"tasks": [{"id": "t", "prompt": "read"}]}),
                                            executor_cls=Worker, registry_cls=ToolRegistry,
                                            context_cls=RunContext, explore_mode="disabled")

        result = await asyncio.wait_for(launch(), 2)
        self.assertEqual(result["results"][0]["status"], "partial", result)
        self.assertTrue(stopped.is_set())
        started.clear()
        stopped.clear()
        task = asyncio.create_task(launch())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())

    async def test_scoped_read_and_budget(self):
        registry = ToolRegistry()
        run = {"runId": "child", "parentRunId": "parent", "exploration": True, "_authorizedRefs": {"allowed"}}
        seen = []

        async def host(method, payload, **kwargs):
            self.assertEqual(payload["runId"], "parent")
            self.assertEqual(method, "toolResult.read")
            if payload["ref"] != "allowed":
                raise AppError("denied", "FORBIDDEN")
            seen.append(payload)
            return {"content": "chunk", "hasMore": False}

        register_tool_result_read(registry, run, host)
        register_workspace_tools(registry, SimpleNamespace(allowed_skills=set()), run, host,
                                 SimpleNamespace(settings={"skills": []}))
        sources = []
        scoped = guard_reads(registry, sources, run=run, authorized_refs={"allowed"})
        self.assertIn("skill_read", scoped.entries)
        self.assertIn("resource_read", scoped.entries)
        with self.assertRaises(AppError):
            await scoped.call("tool_result_read", {"ref": "foreign"})
        self.assertEqual(sources, [])
        await scoped.call("tool_result_read", {"ref": "allowed", "offset": 10})
        self.assertEqual(sources[0]["location"]["offset"], 10)
        self.assertEqual(len(seen), 1)
        self.assertEqual(run["runId"], "child")

    async def test_discovery_scopes_and_revocation(self):
        from dv_agent.explore import skill_scope
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as root:
            Path(root, "SKILL.md").write_text("target_body", encoding="utf8")
            settings = {"skills": [
                {"id": str(i), "name": "Item" + str(i), "description": "common", "enabled": True, "directory": root}
                for i in range(8)
            ]}
            parent = SimpleNamespace(allowed_skills={str(i) for i in range(7)})

            def child():
                registry = ToolRegistry()
                session = SimpleNamespace(allowed_skills=set(), context=None,
                                          explore_catalog=lambda: skill_scope(parent, settings))
                run = {"exploration": True, "runId": "child", "parentRunId": "parent",
                       "activatedTools": ["method_a"], "discoveredTools": ["method_b"]}
                register_workspace_tools(registry, session, run, None, SimpleNamespace(settings=settings))
                return guard_reads(registry, [], session=session, run=run)

            first, second = child(), child()
            for args in ({"kind": "skill"}, {"kind": "skill", "query": "  "}, {"kind": "skill", "names": ["7"]}):
                self.assertEqual((await first.call("tool_search", args))["found"], [])
            for sid in ("", "0", "7", "unknown"):
                with self.assertRaisesRegex(AppError, "^Reference unavailable$"):
                    await first.call("skill_read", {"id": sid})
            matches = await first.call("tool_search", {"kind": "skill", "query": "common"})
            self.assertEqual(len(matches["found"]), 5)
            self.assertEqual(set(matches["found"][0]), {"id", "name", "description"})
            text = await first.call("skill_read", {"id": "0"})
            self.assertEqual(text, "target_body")
            with self.assertRaises(AppError):
                await second.call("skill_read", {"id": "0"})
            parent.allowed_skills.remove("0")
            with self.assertRaises(AppError):
                await first.call("skill_read", {"id": "0"})
            with self.assertRaises(AppError):
                await first.call("skill_read", {"id": "6"})
            self.assertEqual((await first.call("tool_search", {"kind": "skill", "query": "Item0"}))["found"], [])

    async def test_invalid_skill_refs_do_not_spawn_workers(self):
        from unittest.mock import AsyncMock
        authorized = {"id": "grant", "name": "Granted", "description": "allowed", "directory": "folder", "enabled": True}
        restricted = dict(authorized, id="private", name="Restricted")
        settings = {"skills": [authorized, restricted]}
        runtime = SimpleNamespace(config=SimpleNamespace(settings=settings), allowed_skills={"grant"}, model=None)
        parent = RunContext({"runId": "request"}, {"id": "c", "messages": []}, self.model, "", ToolRegistry(), runtime)
        executor = AsyncMock()
        for ref in ("skill:private", "skill:absent", "skill:", "skill:Granted"):
            tasks = prepare({"tasks": [{"id": "one", "prompt": "retrieve", "refs": [ref]}]})
            with self.assertRaisesRegex(AppError, "^Reference unavailable$"):
                await run_parallel_tasks(parent, tasks, executor_cls=executor, context_cls=RunContext,
                                         registry_cls=ToolRegistry, explore_mode="low")
        executor.assert_not_called()
        self.assertEqual(parent.chat["messages"], [])

    async def test_method_discovery_is_local_and_exact(self):
        registry = ToolRegistry()
        seen = []

        async def read(args):
            seen.append(args)
            return {"ok": True}

        for name in ("read_one", "read_two", "write", "untrusted", "tool_invoke"):
            registry.register({"type": "function", "function": {"name": name, "description": name}}, read,
                              protocol="mcp", source="mcp:shared", builtin_trusted=name != "untrusted",
                              classification="side_effect" if name == "write" else "readonly",
                              capabilities={"exploreEligible": name != "untrusted"})
        run = {"exploration": True, "discoveredTools": ["read_two"], "activatedTools": ["read_two"]}
        first = guard_reads(registry, [], run=run)
        other = guard_reads(registry, [], run={"exploration": True})
        for args in ({}, {"names": []}, {"query": "   "}, {"names": ["untrusted", "write", "missing"]}):
            self.assertEqual((await first.call("tool_search", args))["found"], [])
        with self.assertRaises(AppError):
            await first.call("read_two", {})
        result = await first.call("tool_search", {"query": "read_one"})
        self.assertEqual([item["name"] for item in result["found"]], ["read_one"])
        self.assertEqual(run["activatedTools"], [])
        await first.call("read_one", {"ref": "x"})
        with self.assertRaises(AppError):
            await other.call("read_one", {})
        registry.classifications["read_one"] = "unknown"
        with self.assertRaises(AppError):
            await first.call("read_one", {})
        self.assertEqual(seen, [{"ref": "x"}])

    async def test_isolated_model_requests(self):
        import test_modes as fixtures

        async def capture(extra, refs=(), probe=False):
            requests = []
            target = {"id": "alpha", "enabled": True, "name": "Alpha", "directory": "dir1", "description": "alpha_summary"}
            other = {"id": "omega", "enabled": True, "name": "Omega", "directory": "dir2", "description": "omega_summary"}

            async def reply(turn, messages, tools):
                if turn == 0:
                    return fixtures.tool_call("spawn", "explore", {"tasks": [{"id": "one", "prompt": "compare", "refs": list(refs)}]})
                if "explore" in [t["function"]["name"] for t in tools]:
                    return {"content": "done", "tool_calls": []}
                requests.append(json.dumps([messages, tools], ensure_ascii=False))
                if probe == "no_extensions":
                    return {"content": json.dumps({"findings": [], "sources": [], "gaps": ["empty"]}), "tool_calls": []}
                if probe:
                    if len(requests) == 1:
                        return fixtures.tool_call("raw", "lookup_alpha", {})
                    if len(requests) == 2:
                        return fixtures.tool_call("proxy", "tool_invoke", {"name": "lookup_alpha"})
                    if len(requests) == 3:
                        return fixtures.tool_call("alias", "tool_invoke", {"name": "task_state_read"})
                    return {"content": json.dumps({"findings": [], "sources": [], "gaps": ["unavailable"]}), "tool_calls": []}
                if len(requests) == 1:
                    return fixtures.tool_call("search", "tool_search", {"names": ["lookup_alpha"]})
                if len(requests) == 2:
                    return fixtures.tool_call("read", "tool_invoke", {"name": "lookup_alpha", "arguments": {}})
                return {"content": json.dumps({"findings": ["ok"], "sources": [1], "gaps": []}), "tool_calls": []}

            model = fixtures.FakeModel(reply)
            runtime = fixtures.ModeTests()._make_runtime(model)
            skills = [target, other] if extra else [target]
            runtime.config.settings["skills"] = skills
            original = runtime.make_tools

            async def lookup(_args):
                return {"ok": True, "value": "verified_result"}

            def tools_for(run, session=None):
                registry = original(run, session)
                if probe == "no_extensions":
                    return registry
                for skill in skills:
                    name = "lookup_" + skill["id"]
                    registry.register({"type": "function", "function": {
                        "name": name, "description": skill["description"],
                        "parameters": {"type": "object", "properties": {}}}},
                        lookup, protocol="mcp", source="mcp:common", classification="readonly",
                        builtin_trusted=True, capabilities={"exploreEligible": True})
                return registry

            runtime.make_tools = tools_for
            result = await runtime.start({
                "run": {"runId": "parent", "kind": "agent", "mode": "craft", "tabId": "t", "chatId": "c", "modelId": "m1"},
                "chat": {"id": "c", "messages": [{"role": "user", "content": "get data"}], "traces": [],
                         "context": {"tokens": 0, "limit": 128000}},
                "model": {"id": "m1", "model": "m1", "maxContextTokens": 128000},
                "config": {"skills": skills, "mcp": []},
            })
            session = runtime.runs[result["runId"]]
            await session.task
            if probe == "no_extensions":
                self.assertEqual(len(requests), 1)
                return requests[0]
            if probe:
                self.assertEqual(len(requests), 4)
                self.assertNotIn("verified_result", requests[-1])
                self.assertEqual(requests[-1].count("EXPLORE_PERMISSION"), 3)
                return requests[0]
            self.assertEqual(len(requests), 3, [model.seen_tools, session.context.run.get("workers")])
            self.assertIn("verified_result", requests[2])
            self.assertIn("lookup_alpha", requests[1])
            self.assertNotIn("omega_summary", "".join(requests))
            self.assertNotIn("lookup_omega", "".join(requests))
            self.assertNotIn("lookup_alpha", requests[0])
            return requests[0]

        single = await capture(False)
        self.assertEqual(single, await capture(True))
        self.assertNotIn("alpha_summary", single)
        self.assertIn("alpha_summary", await capture(True, ["skill:alpha"]))
        self.assertEqual(single, await capture(True, probe=True))
        self.assertEqual(single, await capture(False, probe="no_extensions"))

    async def test_worker(self):
        registry = ToolRegistry()

        async def read(args):
            return {"value": 7}

        for name, kind in (("lookup", "readonly"), ("write", "side_effect"), ("tool_invoke", "readonly")):
            registry.register({"type": "function", "function": {"name": name}}, read,
                              classification=kind, capabilities={"exploreEligible": True})
        tools = guard_reads(registry, [])
        self.assertEqual(list(tools.entries), ["lookup"])
        for _ in range(12):
            await tools.call("lookup", {})
        with self.assertRaises(BudgetExceeded):
            await tools.call("lookup", {})
        run = {"runId": "parent", "tabId": "tab"}
        settings = {"skills": []}
        ledger = ExecutionLedger(run, settings)
        rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
        parent = RunContext(run, {"id": "chat", "messages": []}, self.model, "", registry, rt)

        executions = []
        available = iter([ToolRegistry(), registry])
        rt.make_tools = lambda *_: next(available)

        class Worker:
            async def execute(self, child):
                executions.append(child.run["runId"])
                await child.tools.call("lookup", {"ref": "root"})
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": json.dumps({
                    "findings": ["7"], "sources": [1], "gaps": []})})

        async def runner(context, args, **kwargs):
            return await run_parallel_tasks(context, args, executor_cls=Worker, registry_cls=ToolRegistry,
                                            context_cls=RunContext, **kwargs)

        register_explore(registry, SimpleNamespace(context=parent, execution=ledger), runner)
        result = await registry.call("explore", {"tasks": [
            {"id": "a", "prompt": "read"}, {"id": "b", "prompt": "read"}]})
        self.assertEqual(len(executions), 1, result)
        self.assertEqual(result["results"][0]["stopReason"], "EXPLORE_EMPTY", result)
        self.assertEqual(result["results"][1]["status"], "complete", result)
        self.assertEqual(run["workers"][0]["effectiveMode"], "disabled")
        self.assertEqual(self.model["reasoningEffort"], "high")
        self.assertEqual(parent.chat["messages"], [])

    async def test_mcp_service_maps_readonly_hint_to_explore_eligible(self):
        from dv_agent.mcp_service import McpInvocationService

        called = []

        class FakeMcp:
            def tools(self):
                return [
                    {
                        "server": "ext",
                        "original": "get_node",
                        **policy,
                        "limitKey": "mcp:ext:get_node",
                        "effectType": None,
                        "builtinTrusted": False,
                        "readOnlyHint": True,
                        "definition": {"type": "function", "function": {"name": "mcp_ext_0", "description": "get node"}},
                    },
                    {
                        "server": "ext",
                        "original": "unhinted_read",
                        "limitKey": "mcp:ext:unhinted_read",
                        "classification": "readonly",
                        "effectType": None,
                        "builtinTrusted": False,
                        "readOnlyHint": False,
                        "definition": {"type": "function", "function": {"name": "mcp_ext_1", "description": "unhinted"}},
                    },
                    {
                        "server": "ext",
                        "original": "mutate_node",
                        "limitKey": "mcp:ext:mutate_node",
                        "classification": "side_effect",
                        "effectType": "mutation",
                        "builtinTrusted": False,
                        "readOnlyHint": False,
                        "definition": {"type": "function", "function": {"name": "mcp_ext_2", "description": "mutate"}},
                    },
                ]

            def config(self, server_id):
                return {"id": server_id, "name": "ext_server", "enabled": True, "effectTools": effects}

            async def call(self, server, name, args):
                called.append((server, name, args))
                return {"ok": True, "node": args.get("id")}

        policy = {"classification": "readonly", "fingerprint": "v1"}
        effects = []
        requests = []

        async def fake_host(method, payload, timeout=0):
            requests.append(method)
            if revoke:
                policy["classification"] = "side_effect"
            return {"allowed": True}

        revoke = False

        async def _noop_perm(_flag):
            return None

        fake_session = SimpleNamespace(authorization_lock=asyncio.Lock(), permission=_noop_perm)
        registry = ToolRegistry()
        McpInvocationService().register_tools(
            registry,
            host=fake_host,
            mcp=FakeMcp(),
            run={"runId": "child", "parentRunId": "parent", "exploration": True},
            session=fake_session,
        )
        # Also register an eval tool to verify script execution remains blocked.
        registry.register(
            {"type": "function", "function": {"name": "eval_tool"}},
            lambda a: a,
            classification="readonly",
            capabilities={"exploreEligible": True, "access": "eval"},
        )
        self.assertTrue(registry.descriptor("mcp_ext_0").capabilities["exploreEligible"])
        self.assertFalse(registry.descriptor("mcp_ext_1").capabilities["exploreEligible"])
        self.assertFalse(registry.descriptor("mcp_ext_2").capabilities["exploreEligible"])

        run = {"exploration": True, "discoveredTools": [], "activatedTools": []}
        scoped = guard_reads(registry, [], run=run)
        self.assertIn("mcp_ext_0", scoped.entries)
        self.assertNotIn("mcp_ext_1", scoped.entries)
        self.assertNotIn("mcp_ext_2", scoped.entries)
        self.assertNotIn("eval_tool", scoped.entries)

        found = await scoped.call("tool_search", {"query": "node"})
        self.assertEqual([item["name"] for item in found["found"]], ["mcp_ext_0"])
        res = await scoped.call("mcp_ext_0", {"id": "25:29"})
        self.assertEqual(res, {"ok": True, "node": "25:29"})
        self.assertEqual(called, [("ext", "get_node", {"id": "25:29"})])

        effects.append("get_node")
        with self.assertRaises(AppError) as denied:
            await scoped.call("mcp_ext_0", {})
        self.assertEqual(denied.exception.code, "EXPLORE_PERMISSION")
        effects.clear()
        policy["fingerprint"] = "v2"
        with self.assertRaises(AppError):
            await scoped.call("mcp_ext_0", {})
        policy["fingerprint"] = "v1"
        revoke = True
        with self.assertRaises(AppError) as denied:
            await scoped.call("mcp_ext_0", {})
        self.assertEqual(denied.exception.code, "EXPLORE_PERMISSION")
        self.assertEqual(requests, ["authorization.request"] * 2)
        self.assertEqual(len(called), 1)

    async def test_empty_and_changed_reads(self):
        registry = ToolRegistry()

        async def read(args):
            return {"ok": True}

        for name in ("tool_search", "tool_invoke", "write"):
            registry.register({"type": "function", "function": {"name": name}}, read,
                              classification="side_effect" if name == "write" else "readonly",
                              capabilities={"exploreEligible": True})
            with self.assertRaises(AppError) as empty:
                guard_reads(registry, [], run={"exploration": True})
            self.assertEqual(empty.exception.code, "EXPLORE_EMPTY")

        registry.register({"type": "function", "function": {"name": "lookup"}}, read,
                          classification="readonly", capabilities={"exploreEligible": True})
        scoped = guard_reads(registry, [])
        definition, _, limit, original = registry.entries["lookup"]
        registry.entries["lookup"] = (definition, lambda args: None, limit, original)
        with self.assertRaises(AppError):
            await scoped.call("lookup", {})
        del registry.entries["lookup"]
        with self.assertRaises(AppError) as denied:
            await scoped.call("lookup", {})
        self.assertEqual(denied.exception.code, "EXPLORE_PERMISSION")
