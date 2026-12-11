import copy
import json
import unittest
from types import SimpleNamespace

from dv_agent.compact import clear_tool_results, resolve_context_budget
from dv_agent.runtime import (
    AgentExecutor,
    RunContext,
    ToolRegistry,
    _resolve_step_model_config,
    _run_parallel_tasks,
)


class RuntimeOptimizationsTest(unittest.IsolatedAsyncioTestCase):
    async def test_transient_images_retains_up_to_six_and_preserves_same_round(self):
        registry = ToolRegistry()

        async def img_tool(args):
            idx = args["idx"]
            return {
                "content": [{"type": "image", "data": "AAAA", "mimeType": "image/png"}],
                "meta": {"id": f"img-{idx}"},
            }

        registry.register(
            {
                "type": "function",
                "function": {
                    "name": "readImage",
                    "parameters": {"type": "object", "properties": {"idx": {"type": "integer"}}},
                },
            },
            img_tool,
            classification="readonly",
        )

        rounds, seen_images = 0, []

        async def complete(config, key, messages, tools, delta):
            nonlocal rounds
            rounds += 1
            if rounds == 1:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": f"c{i}", "function": {"name": "readImage", "arguments": json.dumps({"idx": i})}}
                        for i in range(1, 6)
                    ],
                }
            if rounds == 2:
                last = messages[-1]["content"]
                seen_images.extend([p["text"] for p in last if p.get("type") == "text" and "图片 ID:" in p["text"]])
                return {"role": "assistant", "content": "done"}
            return {"role": "assistant", "content": "done"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        chat = {"id": "c-img", "messages": [{"role": "user", "content": "go"}], "traces": []}
        await AgentExecutor().execute(RunContext({"runId": "r-img", "tabId": "t"}, chat, {}, "", registry, rt))

        self.assertEqual(len(seen_images), 5)
        for i in range(1, 6):
            self.assertTrue(any(f"img-{i}" in txt for txt in seen_images))

    def test_clear_tool_results_excludes_skill_read_and_budget_thresholds(self):
        budget = resolve_context_budget({"contextWindow": 131072})
        usable = 131072 - min(16384, max(4096, int(131072 * 0.12)))
        self.assertEqual(budget["trigger"], int(usable * 0.78))
        self.assertEqual(budget["auto_compact_trigger"], int(usable * 0.88))

        skill_text = "S" * 4000
        big_eval = "E" * 16000
        messages = [
            {"role": "user", "content": "start"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "tc_skill", "function": {"name": "skill_read", "arguments": "{}"}},
                    {"id": "tc_eval", "function": {"name": "browser_eval", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "tc_skill", "content": skill_text},
            {"role": "tool", "tool_call_id": "tc_eval", "content": big_eval},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_recent", "function": {"name": "browser_eval", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc_recent", "content": "recent"},
        ]
        chat = {"messages": copy.deepcopy(messages)}
        out, cleared = clear_tool_results(
            chat,
            copy.deepcopy(messages),
            trigger=100,
            keep=1,
            clear_at_least=1000,
            exclude=("skill_read",),
        )
        self.assertTrue(cleared)
        self.assertEqual(out[2]["content"], skill_text)
        self.assertIn("[工具结果已清除]", out[3]["content"])

    async def test_parallel_tasks_worker_uses_low_reasoning_effort(self):
        registry = ToolRegistry()

        async def ro_tool(_):
            return {"ok": True}

        registry.register({"type": "function", "function": {"name": "ro_tool"}}, ro_tool, classification="readonly")

        seen_efforts = []

        async def complete(config, key, messages, tools, delta):
            seen_efforts.append(config.get("reasoningEffort"))
            return {"role": "assistant", "content": "summary"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        parent_ctx = RunContext(
            {"runId": "r-p", "tabId": "t"},
            {"id": "c-p", "messages": [{"role": "user", "content": "go"}], "traces": []},
            {"model": "m1", "reasoningEffort": "medium"},
            "",
            registry,
            rt,
        )
        res = await _run_parallel_tasks(parent_ctx, {"tasks": [{"id": "w1", "prompt": "inspect"}]})
        self.assertEqual(len(res["results"]), 1)
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(parent_ctx.run["workers"][0]["status"], "succeeded")
        self.assertEqual(seen_efforts, ["low"])
        self.assertEqual(parent_ctx.model["reasoningEffort"], "medium")

    def test_resolve_step_model_config_routes_reasoning_effort(self):
        base = {"model": "m1", "reasoningEffort": "medium"}
        self.assertEqual(
            _resolve_step_model_config(base, graph_node="planner_node", node_rounds=2, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            _resolve_step_model_config(base, graph_node="craft_node", node_rounds=0, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            _resolve_step_model_config(base, graph_node="craft_node", node_rounds=1, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "low",
        )
        self.assertEqual(
            _resolve_step_model_config(base, graph_node="craft_node", node_rounds=3, last_failed=True, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            _resolve_step_model_config(base, graph_node="executor_node", node_rounds=2, last_failed=False, has_repeat_warning=True)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(base["reasoningEffort"], "medium")

    async def test_workspace_exec_failure_marks_trace_failed(self):
        async def workspace_exec(_args):
            return {"ok": False, "exitCode": 1, "timedOut": False, "cwd": "/tmp", "stdout": "", "stderr": "boom"}

        registry = ToolRegistry()
        registry.register(
            {"type": "function", "function": {"name": "workspace_exec", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}},
            workspace_exec,
            classification="side_effect",
        )
        calls = 0

        async def complete(config, key, messages, tools, delta):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "workspace_exec", "arguments": '{"command":"exit 1"}'}}]}
            return {"role": "assistant", "content": "failed"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        chat = {"id": "c-exec", "messages": [{"role": "user", "content": "run"}], "traces": []}
        run = {"runId": "r-exec", "tabId": "t", "mode": "craft"}
        ctx = RunContext(run, chat, {"model": "m1", "reasoningEffort": "medium"}, "", registry, rt)
        await AgentExecutor().execute(ctx)
        exec_trace = next(t for t in chat["traces"] if t.get("name") == "workspace_exec")
        self.assertEqual(exec_trace["status"], "调用失败")
        self.assertTrue(exec_trace.get("reportedError"))

    async def test_craft_direct_answer_triggers_artifact_sync_via_rt_host(self):
        registry = ToolRegistry()

        async def complete(config, key, messages, tools, delta):
            return {"role": "assistant", "content": "done"}

        async def noop(*_, **__):
            pass

        async def host(method, payload=None, **_kwargs):
            if method == "artifact.list":
                return [{"name": "out.txt", "path": "/tmp/out.txt"}]
            return None

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
            host=host,
        )
        chat = {"id": "c-art", "messages": [{"role": "user", "content": "hi"}], "traces": []}
        run = {"runId": "r-art", "tabId": "t", "mode": "craft"}
        ctx = RunContext(run, chat, {"model": "m1", "reasoningEffort": "medium"}, "", registry, rt)
        await AgentExecutor().execute(ctx)
        self.assertEqual(run.get("artifacts"), [{"name": "out.txt", "path": "/tmp/out.txt"}])


if __name__ == "__main__":
    unittest.main()
