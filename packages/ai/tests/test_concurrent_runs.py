import asyncio
import unittest

from dv_agent.context import ExecutionConfig
from dv_agent.errors import AppError
from dv_agent.runtime import TaskRuntime


class FakeModel:
    async def complete(self, model, key, messages, tools, delta, **kwargs):
        tab_tag = messages[0]["content"]
        await asyncio.sleep(0.05)
        await delta(f"done:{len(tab_tag)}")
        return {"role": "assistant", "content": f"done:{len(tab_tag)}"}


class FakeMCP:
    def tools(self):
        return []


class ConcurrentRunsTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_tabs_run_concurrently_and_stop_independently(self):
        checkpoints = []
        registered = []
        ended = []

        async def host(method, args, timeout=0):
            if method == "run.register":
                registered.append(args["runId"])
                return True
            if method == "run.checkpoint":
                checkpoints.append((args["runId"], args["sequence"]))
                return {"sequence": args["sequence"]}
            if method == "run.end":
                ended.append(args["runId"])
                return True
            if method == "run.cancel":
                return True
            return True

        async def event(name, **payload):
            return None

        async def changed():
            return None

        config = ExecutionConfig({"models": [{"id": "m1"}], "skills": [], "mcp": []}, lambda *a: "")
        config.secret = lambda _k: asyncio.sleep(0, result="sk-test")
        rt = TaskRuntime(config, FakeModel(), FakeMCP(), host, event, changed, [])

        base_args = lambda rid, cid, tid: {
            "run": {"runId": rid, "kind": "agent", "chatId": cid, "modelId": "m1", "tabId": tid, "status": "pending", "metrics": {}},
            "chat": {"id": cid, "modelId": "m1", "messages": [{"role": "user", "content": f"hi {tid}"}], "traces": [], "context": {"tokens": 0, "limit": 128000}},
            "model": {"id": "m1", "model": "gpt-test", "baseURL": "https://api.test/v1", "contextWindow": 128000},
            "config": {"skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}},
            "tabUrl": f"https://{tid}.test",
        }

        await asyncio.wait_for(rt.start(base_args("r1", "c1", "t1")), timeout=5)
        await asyncio.wait_for(rt.start(base_args("r2", "c2", "t2")), timeout=5)
        self.assertEqual(set(rt.runs.keys()), {"r1", "r2"})

        with self.assertRaises(AppError):
            await asyncio.wait_for(rt.start(base_args("r3", "c3", "t1")), timeout=5)

        await asyncio.wait_for(rt.stop(tab_id="t1"), timeout=5)
        self.assertNotIn("r1", rt.runs)
        if "r2" in rt.runs and rt.runs["r2"].task:
            await asyncio.wait_for(rt.runs["r2"].task, timeout=5)

        self.assertIn("r1", registered)
        self.assertIn("r2", registered)
        self.assertIn("r1", ended)
        self.assertIn("r2", ended)
        self.assertTrue(any(rid == "r2" for rid, _ in checkpoints))

    async def test_parallel_worker_model_routing_keeps_credentials_scoped(self):
        from dv_agent.parallel import run_parallel_tasks
        from dv_agent.runtime import AgentExecutor, RunContext
        from dv_agent.tool_registry import ToolRegistry

        created_tabs = []
        closed_tabs = []
        used_models = []
        used_keys = []

        class _Model:
            async def complete(self, model, key, messages, tools, on_delta):
                used_models.append(model.get("id"))
                used_keys.append(key)
                tool_names = [t["function"]["name"] for t in tools]
                if "browser_navigate" in tool_names and len(messages) == 1:
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "nav1", "type": "function", "function": {"name": "browser_navigate", "arguments": '{"url":"https://a.example"}'}}
                        ],
                    }
                return {"content": "调研完成", "tool_calls": []}

        async def host(method, params=None, timeout=None):
            if method == "credential.model":
                self.assertIs(params.get("allowSharedModelKey"), False)
                if params["id"] == "m-lite":
                    return "sk-lite"
                raise RuntimeError("credential unavailable")
            if method == "tab.createIsolated":
                created_tabs.append(params["runId"])
                return {"tabId": f"iso-{len(created_tabs)}"}
            if method == "tab.closeIsolated":
                closed_tabs.append(params["runId"])
                return True
            if method == "browser.run":
                return {"ok": True, "url": params["args"]["url"], "tabId": "iso-1"}
            return {"ok": True}

        cfg = ExecutionConfig(
            {
                "models": [
                    {"id": "m-main", "model": "gpt-main", "contextWindow": 128000},
                    {"id": "m-lite", "model": "gpt-lite", "contextWindow": 32000},
                    {"id": "m-unavailable", "model": "unavailable", "contextWindow": 32000},
                ],
                "skills": [],
                "mcp": [],
            },
            host,
        )
        rt = TaskRuntime(cfg, _Model(), FakeMCP(), host, lambda *a, **k: asyncio.sleep(0), lambda: asyncio.sleep(0), [])

        registry = ToolRegistry()
        registry.register(
            {
                "type": "function",
                "function": {
                    "name": "browser_navigate",
                    "description": "navigate",
                    "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
                },
            },
            lambda args: host("browser.run", {"name": "browser_navigate", "args": args}),
            classification="navigation",
        )
        parent_run = {"runId": "r-parent", "tabId": "t-main", "metrics": {}}
        parent_chat = {"id": "c-parent", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 128000}}
        parent_ctx = RunContext(parent_run, parent_chat, {"id": "m-main", "model": "gpt-main"}, "sk-main", registry, rt)

        res = await run_parallel_tasks(
            parent_ctx,
            {
                "tasks": [
                    {"id": "w1", "prompt": "汇总公开信息", "role": "researcher", "modelId": "m-lite"},
                    {"id": "w2", "prompt": "凭据不可用", "modelId": "m-unavailable"},
                ]
            },
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(created_tabs, [])
        self.assertEqual(closed_tabs, [])
        self.assertIn("m-lite", used_models)
        self.assertIn("sk-lite", used_keys)
        self.assertNotIn("sk-main", used_keys)
        self.assertFalse(res["results"][1]["ok"])


if __name__ == "__main__":
    unittest.main()
