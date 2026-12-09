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


if __name__ == "__main__":
    unittest.main()
