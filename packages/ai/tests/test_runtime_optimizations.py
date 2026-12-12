import asyncio
import copy
import json
import tempfile
import unittest
from types import SimpleNamespace

from dv_agent.compact import clear_tool_results, resolve_context_budget
from dv_agent.errors import AppError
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

    async def test_recovery_after_tool_failure_marks_completed(self):
        registry = ToolRegistry()

        async def flaky_read(args):
            if args.get("ok"):
                return {"data": "ok"}
            raise AppError("temporary failure", "TEMP_FAIL")

        registry.register(
            {"type": "function", "function": {"name": "flaky_read", "parameters": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}},
            flaky_read,
            classification="readonly",
        )
        calls = 0

        async def complete(config, key, messages, tools, delta):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "flaky_read", "arguments": "{}"}}]}
            if calls == 2:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "flaky_read", "arguments": '{"ok":true}'}}]}
            return {"role": "assistant", "content": "已通过重试读取成功并给出完整结论。"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        chat = {"id": "c-rec", "messages": [{"role": "user", "content": "read"}], "traces": []}
        run = {"runId": "r-rec", "tabId": "t", "mode": "ask"}
        ctx = RunContext(run, chat, {"model": "m1"}, "", registry, rt)
        await AgentExecutor().execute(ctx)
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertIsNone(run.get("outcomeReason"))

    async def test_plan_rejection_allows_revision_with_feedback(self):
        from dv_agent.runtime import TaskRuntime

        class PlanModel:
            def __init__(self):
                self.turn = 0

            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                self.turn += 1
                if self.turn == 1:
                    return {"content": "", "tool_calls": [{"id": "p1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "初版", "steps": ["步骤1"]})}}]}
                if self.turn == 2:
                    joined = "\n".join(str(m.get("content") or "") for m in messages)
                    assert "补充验证步骤" in joined
                    return {"content": "", "tool_calls": [{"id": "p2", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "修订版", "steps": ["步骤1", "验证"]})}}]}
                if self.turn == 3:
                    return {"content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "todo_update", "arguments": json.dumps({"todos": [{"id": "1", "title": "步骤1", "status": "done", "result": "ok", "references": []}, {"id": "2", "title": "验证", "status": "pending"}]})}}]}
                if self.turn == 4:
                    return {"content": "", "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "todo_update", "arguments": json.dumps({"todos": [{"id": "1", "title": "步骤1", "status": "done", "result": "ok", "references": []}, {"id": "2", "title": "验证", "status": "done", "result": "ok", "references": []}]})}}]}
                return {"content": "全部执行完成", "tool_calls": []}

        checkpoints = 0

        async def host(method, args, timeout=0):
            nonlocal checkpoints
            if method == "run.checkpoint":
                checkpoints += 1
                return {"sequence": args["sequence"]}
            return None

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}}, secret=lambda _k: asyncio.sleep(0, result=""))
        mcp = SimpleNamespace(tools=lambda: [])
        plan_model = PlanModel()
        rt = TaskRuntime(cfg, plan_model, mcp, host, noop, noop, [], {})
        await rt.start({
            "run": {"runId": "plan-rev-1", "kind": "agent", "mode": "plan", "tabId": "t1", "chatId": "c1", "modelId": "m1"},
            "chat": {"id": "c1", "messages": [{"role": "user", "content": "帮我执行"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["plan-rev-1"]
        for _ in range(50):
            if session.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        await rt.confirm_plan(False, "请补充验证步骤", run_id="plan-rev-1")
        for _ in range(50):
            if plan_model.turn >= 2 and session.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        await rt.confirm_plan(True, "", run_id="plan-rev-1")
        await session.task
        self.assertEqual(session.running["status"], "succeeded", session.running)
        self.assertEqual(session.running["plan"]["summary"], "修订版")

    async def test_system_prompt_prefix_cache_stable_across_nodes(self):
        seen_system_prompts = []

        async def complete(config, key, messages, tools, delta):
            seen_system_prompts.append(messages[0]["content"])
            joined = "\n".join(str(m.get("content") or "") for m in messages)
            if "[当前节点：Craft" in joined:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "p1", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "计划", "steps": ["s1"]})}}]}
            if "[当前节点：Executor" in joined:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "d1", "type": "function", "function": {"name": "todo_update", "arguments": json.dumps({"todos": [{"id": "1", "title": "s1", "status": "done"}]})}}]}
            return {"role": "assistant", "content": "ok"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        registry = ToolRegistry()
        async def plan_submit(args):
            ctx.run["plan"] = {"status": "approved", "summary": args["summary"], "steps": args["steps"]}
            ctx.run["todos"] = [{"id": "1", "title": "s1", "status": "pending"}]
            return {"approved": True}
        async def todo_update(args):
            ctx.run["todos"] = args["todos"]
            return {"todos": args["todos"]}
        registry.register({"type": "function", "function": {"name": "plan_submit", "parameters": {"type": "object"}}}, plan_submit, classification="readonly")
        registry.register({"type": "function", "function": {"name": "todo_update", "parameters": {"type": "object"}}}, todo_update, classification="readonly")
        chat = {"id": "c-cache", "messages": [{"role": "user", "content": "hi"}], "traces": []}
        run = {"runId": "r-cache", "tabId": "t", "mode": "craft"}
        ctx = RunContext(run, chat, {"model": "m1"}, "", registry, rt)
        await AgentExecutor().execute(ctx)
        self.assertGreaterEqual(len(seen_system_prompts), 2)
        self.assertEqual(len(set(seen_system_prompts)), 1)

    def test_clear_tool_results_fast_path_and_mcp_doc_hardening(self):
        from dv_agent.compact import clear_tool_results
        from dv_agent.mcp_client import _stdio_env
        from dv_agent.doc_tools import read_document

        history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "x"}}]}, {"role": "tool", "tool_call_id": "1", "content": "short"}]
        chat = {"messages": list(history)}
        out, cleared = clear_tool_results(chat, history, trigger=0)
        self.assertIs(out, history)
        self.assertFalse(cleared)

        out2, cleared2 = clear_tool_results(chat, history, trigger=1, keep=0)
        self.assertFalse(cleared2)
        self.assertNotIn("toolClear", chat)

        env = _stdio_env({"PYTHONPATH": "/evil", "LD_PRELOAD": "/evil.so", "API_KEY": "bad", "CUSTOM": "1"}, {"API_KEY": "real"})
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("LD_PRELOAD", env)
        self.assertEqual(env["API_KEY"], "real")
        self.assertEqual(env["CUSTOM"], "1")

        with tempfile.NamedTemporaryFile(suffix=".pdf") as tf:
            with self.assertRaises(AppError):
                read_document(tf.name, page_start="bad")  # type: ignore[arg-type]

    async def test_live_tab_context_updates_across_turns(self):
        from dv_agent.runtime import TaskRuntime

        observed_tab_contexts = []

        class LiveTabModel:
            def __init__(self):
                self.turn = 0

            async def complete(self, model, key, messages, tools, on_delta, **kwargs):
                self.turn += 1
                ctx_msgs = [m["content"] for m in messages if "[当前浏览器标签页状态" in str(m.get("content") or "")]
                observed_tab_contexts.append(ctx_msgs[-1] if ctx_msgs else "")
                if self.turn == 1:
                    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_open", "arguments": '{"url":"https://www.baidu.com"}'}}]}
                return {"content": "已为您打开百度。", "tool_calls": []}

        async def host(method, args, timeout=0):
            if method == "browser.run":
                return {
                    "tabId": "t1",
                    "result": {"tabId": "t1", "url": "https://www.baidu.com/", "title": "百度一下，你就知道", "active": True},
                    "tabContext": [{"id": "t1", "url": "https://www.baidu.com/", "title": "百度一下，你就知道", "active": True}],
                }
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            return None

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}}, secret=lambda _k: asyncio.sleep(0, result=""))
        mcp = SimpleNamespace(tools=lambda: [])
        browser_tools = [{"type": "function", "function": {"name": "browser_open", "description": "open", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}}]
        rt = TaskRuntime(cfg, LiveTabModel(), mcp, host, noop, noop, browser_tools, {})
        await rt.start({
            "run": {"runId": "live-tab-1", "kind": "agent", "mode": "ask", "tabId": "t1", "chatId": "c-live", "modelId": "m1"},
            "chat": {"id": "c-live", "messages": [{"role": "user", "content": "打开百度"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "tabContext": [{"id": "t1", "url": "", "title": "新标签页", "active": True}],
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["live-tab-1"]
        await session.task
        self.assertEqual(session.running["status"], "succeeded")
        self.assertEqual(len(observed_tab_contexts), 2)
        self.assertIn("新标签页", observed_tab_contexts[0])
        self.assertIn("https://www.baidu.com/", observed_tab_contexts[1])
        self.assertNotIn("新标签页", observed_tab_contexts[1])

    async def test_last_error_clears_after_subsequent_tool_success_in_craft_mode(self):
        registry = ToolRegistry()
        calls = 0

        async def ws_exec(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"ok": False, "exitCode": 1, "timedOut": True, "stdout": "", "stderr": ""}
            return {"ok": True, "exitCode": 0, "timedOut": False, "stdout": "ok", "stderr": ""}

        registry.register(
            {"type": "function", "function": {"name": "workspace_exec", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}},
            ws_exec,
            classification="side_effect",
        )
        registry.register(
            {"type": "function", "function": {"name": "todo_update", "parameters": {"type": "object", "properties": {"todos": {"type": "array"}}}}},
            lambda args: asyncio.sleep(0, result={"ok": True, "count": len(args.get("todos") or [])}),
            classification="control",
        )

        rounds = 0

        async def complete(model, key, messages, tools, delta, **kwargs):
            nonlocal rounds
            rounds += 1
            if rounds == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "workspace_exec", "arguments": '{"command": "sleep 120"}'}}]}
            if rounds == 2:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "workspace_exec", "arguments": '{"command": "echo ok"}'}}]}
            return {"role": "assistant", "content": "已完成核验并输出汇总。"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 8}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {"runId": "r-clear-err", "tabId": "t1", "mode": "craft", "todos": [{"id": "t1", "title": "未完成步骤", "status": "pending"}]}
        chat = {"id": "c-clear-err", "messages": [{"role": "user", "content": "开始"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, rt))
        self.assertNotEqual(run.get("outcomeReason"), "workspace_exec 执行超时")
        self.assertIn("仍有未完成的任务步骤", run.get("outcomeReason", ""))

    def test_workspace_exec_different_commands_do_not_trigger_tool_streak_soft_land(self):
        from dv_agent.execution import ExecutionLedger

        ledger = ExecutionLedger({"runId": "r-streak", "metrics": {}}, {})
        for i in range(16):
            ledger.record_tool_streak("workspace_exec", {"command": f"echo step-{i}"})
        self.assertIsNone(ledger.should_soft_land())

        for _ in range(14):
            ledger.record_tool_streak("workspace_exec", {"command": "echo same"})
        self.assertIsNotNone(ledger.should_soft_land())

    async def test_final_reply_skips_node_prompt_and_retries_stripped_dsml_stub(self):
        registry = ToolRegistry()

        async def ro_tool(_args):
            return {"ok": True}

        registry.register(
            {"type": "function", "function": {"name": "ro_tool", "parameters": {"type": "object", "properties": {}}}},
            ro_tool,
            classification="readonly",
        )

        seen_prompts = []
        rounds = 0

        async def complete(model, key, messages, tools, delta, **kwargs):
            nonlocal rounds
            rounds += 1
            seen_prompts.append((tools, [m.get("content", "") for m in messages if m.get("role") == "user"]))
            if rounds <= 14:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{rounds}", "function": {"name": "ro_tool", "arguments": "{}"}}]}
            if rounds == 15:
                return {"role": "assistant", "content": "先写报告主体。<｜DSML｜function_calls><｜DSML｜invoke name=\"workspace_exec\"></｜DSML｜invoke></｜DSML｜function_calls>", "tool_calls": []}
            return {"role": "assistant", "content": "## 完整分析报告\n\n这里是直接输出的正文内容，包含所有已验证的数据与结论。", "tool_calls": []}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 20}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {"runId": "r-soft-land", "tabId": "t1", "mode": "craft"}
        chat = {"id": "c-soft-land", "messages": [{"role": "user", "content": "请调研并写报告"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, rt))

        self.assertEqual(rounds, 16)
        self.assertEqual(seen_prompts[14][0], [])
        self.assertFalse(any("[当前节点：Craft 自主执行]" in str(c) for c in seen_prompts[14][1]))
        self.assertIn("## 完整分析报告", chat["messages"][-1]["content"])

    async def test_system_prompt_includes_host_shell(self):
        import platform
        registry = ToolRegistry()
        seen_system = []

        async def complete(model, key, messages, tools, delta, **kwargs):
            seen_system.append(messages[0]["content"])
            return {"role": "assistant", "content": "ok"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        chat = {"id": "c-env", "messages": [{"role": "user", "content": "hi"}], "traces": []}
        await AgentExecutor().execute(RunContext({"runId": "r-env", "tabId": "t1", "mode": "ask"}, chat, {}, "", registry, rt))
        expected_shell = "Windows PowerShell" if platform.system() == "Windows" else "POSIX sh/bash"
        self.assertIn(expected_shell, seen_system[0])


if __name__ == "__main__":
    unittest.main()
