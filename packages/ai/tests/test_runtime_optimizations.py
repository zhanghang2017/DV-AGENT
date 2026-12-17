import asyncio
import copy
import json
import tempfile
import unittest
from types import SimpleNamespace

from dv_agent.compact import clear_tool_results, resolve_context_budget
from dv_agent.errors import AppError
from dv_agent.model import resolve_step_model_config
from dv_agent.runtime import (
    AgentExecutor,
    RunContext,
    ToolRegistry,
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

    async def test_parallel_tasks_publish_bounded_activity_from_each_worker(self):
        registry = ToolRegistry()

        async def read(_):
            return {"ok": True}

        registry.register({"type": "function", "function": {"name": "read_example"}}, read, classification="readonly")

        async def complete(config, key, messages, tools, delta, *, on_phase):
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            calls = sum(message["role"] == "tool" for message in messages)
            if prompt == "long" and calls < 3:
                await on_phase("tool_calls")
                return {"tool_calls": [{"id": f"read-{calls}", "type": "function",
                                        "function": {"name": "read_example", "arguments": "{}"}}]}
            await delta("summary")
            return {"content": "summary"}

        snapshots = []
        parent_run = {"runId": "parent", "tabId": "t"}

        async def checkpoint():
            snapshots.extend(item["recentActivity"] for item in parent_run["workers"])

        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), model=SimpleNamespace(complete=complete), checkpoint=checkpoint)
        ctx = RunContext(parent_run, {"id": "chat", "messages": [], "traces": []}, {"model": "example"}, "", registry, rt)
        await _run_parallel_tasks(ctx, {"tasks": [{"id": "one", "prompt": "long"}, {"id": "two", "prompt": "short"}]})
        first, second = parent_run["workers"]
        activity = first["recentActivity"]
        self.assertEqual(len(activity), 5, first)
        self.assertEqual(activity[-1]["kind"], "model")
        self.assertTrue(all(row["status"] == "succeeded" for row in activity))
        self.assertTrue(all(row["kind"] == "model" for row in second["recentActivity"]))
        self.assertTrue(any(row["status"] == "running" and row["id"] == "read-2"
                            for snapshot in snapshots for row in snapshot))
        self.assertTrue(all(set(row) == {"id", "kind", "label", "status", "durationMs"}
                            for snapshot in snapshots for row in snapshot))

    def test_resolve_step_model_config_routes_reasoning_effort(self):
        base = {"model": "m1", "reasoningEffort": "medium"}
        self.assertEqual(
            resolve_step_model_config(base, graph_node="planner_node", node_rounds=2, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            resolve_step_model_config(base, graph_node="craft_node", node_rounds=0, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            resolve_step_model_config(base, graph_node="craft_node", node_rounds=1, last_failed=False, has_repeat_warning=False)["reasoningEffort"],
            "low",
        )
        self.assertEqual(
            resolve_step_model_config(base, graph_node="craft_node", node_rounds=3, last_failed=True, has_repeat_warning=False)["reasoningEffort"],
            "medium",
        )
        self.assertEqual(
            resolve_step_model_config(base, graph_node="executor_node", node_rounds=2, last_failed=False, has_repeat_warning=True)["reasoningEffort"],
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
            classification="side_effect", deferred=False,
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

    async def test_craft_direct_answer_does_not_blindly_scan_workspace_artifacts(self):
        registry = ToolRegistry()

        async def complete(config, key, messages, tools, delta):
            return {"role": "assistant", "content": "done"}

        async def noop(*_, **__):
            pass

        async def host(method, payload=None, **_kwargs):
            if method == "artifact.list":
                return [{"name": "js_scan.json", "path": "/tmp/js_scan.json"}]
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
        self.assertFalse(run.get("artifacts"))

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
                    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_navigate", "arguments": '{"url":"https://www.baidu.com"}'}}]}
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
        browser_tools = [{"type": "function", "function": {"name": "browser_navigate", "description": "navigate", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}}]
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
        self.assertEqual(session.running["status"], "succeeded", json.dumps({k: session.running.get(k) for k in ("status", "outcomeReason", "error", "plan", "graphNode")}, ensure_ascii=False))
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
            classification="side_effect", deferred=False,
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

    async def test_system_prompt_identifies_host_without_promoting_shell(self):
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
        self.assertIn(platform.system(), seen_system[0])
        self.assertNotIn("workspace_exec", seen_system[0])

    async def test_open_task_clarification_gate_and_notes_normalization(self):
        from dv_agent.runtime import TaskRuntime
        from dv_agent.tool_policy import builtin_classification

        self.assertEqual(builtin_classification("artifact_edit"), "side_effect")

        class GateModel:
            def __init__(self):
                self.turns = 0
                self.tool_results = []
                self.turn_tool_names = []
                self.saw_todo_since = False

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.turn_tool_names.append({t["function"]["name"] for t in tools})
                if any("toolCallsSinceLastUpdate" in str(m.get("content") or "") for m in messages):
                    self.saw_todo_since = True
                if self.turns > 0:
                    for msg in reversed(messages):
                        if msg.get("role") == "tool":
                            self.tool_results.append(msg.get("content"))
                            break
                idx = self.turns
                self.turns += 1
                if idx == 0:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_todo_ok",
                                "type": "function",
                                "function": {
                                    "name": "todo_update",
                                    "arguments": json.dumps({
                                        "todos": [
                                            {"id": "1", "title": "确认需求", "status": "in_progress"},
                                            {"id": "2", "title": "收集资料", "status": "pending"},
                                            {"id": "3", "title": "输出报告", "status": "pending"},
                                        ]
                                    }, ensure_ascii=False),
                                },
                            },
                            {
                                "id": "call_deliverable_ok",
                                "type": "function",
                                "function": {
                                    "name": "task_state_update",
                                    "arguments": json.dumps({
                                        "deliverables": [{"id": "d1", "requirement": "报告", "extension": ".md", "required": False}],
                                    }, ensure_ascii=False),
                                },
                            },
                        ],
                    }
                if idx == 1:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_ask",
                            "type": "function",
                            "function": {
                                "name": "ask_user",
                                "arguments": json.dumps({
                                    "question": "希望以什么形式交付分析结果？",
                                    "options": [
                                        {"id": "chat", "label": "对话内直接总结"},
                                        {"id": "md", "label": "Markdown 报告"},
                                    ],
                                }, ensure_ascii=False),
                            },
                        }],
                    }
                if idx == 2:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_todo_done",
                                "type": "function",
                                "function": {
                                    "name": "todo_update",
                                    "arguments": json.dumps({
                                        "todos": [
                                            {"id": "1", "title": "确认需求", "status": "done", "result": "用户选择对话总结"},
                                            {"id": "2", "title": "收集资料", "status": "done", "result": "已完成"},
                                            {"id": "3", "title": "输出报告", "status": "done", "result": "已完成"},
                                        ]
                                    }, ensure_ascii=False),
                                },
                            },
                            {
                                "id": "call_notes_flat",
                                "type": "function",
                                "function": {
                                    "name": "task_state_update",
                                    "arguments": json.dumps({
                                        "goal": "调研趋势",
                                        "currentStep": "已完成",
                                        "completed": ["已确认交付形式"],
                                        "pending": [],
                                        "blockers": [],
                                        "references": [],
                                    }, ensure_ascii=False),
                                },
                            },
                        ],
                    }
                return {"role": "assistant", "content": "已完成确认与记录", "tool_calls": []}

        async def host(method, args, timeout=0):
            if method == "interaction.wait":
                return {"selected": ["chat"], "cancelled": False}
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            return None

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}}, secret=lambda _k: asyncio.sleep(0, result=""))
        mcp = SimpleNamespace(tools=lambda: [])
        model = GateModel()
        rt = TaskRuntime(cfg, model, mcp, host, noop, noop, [], {})
        await rt.start({
            "run": {"runId": "r-gate-1", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-gate", "modelId": "m1"},
            "chat": {"id": "c-gate", "messages": [{"role": "user", "content": "帮我调研一下近期主流前端框架的趋势并整理成分析结果"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["r-gate-1"]
        for _ in range(40):
            if session.interaction_event is not None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(session.interaction_event)
        pending = session.running.get("pendingInteraction") or {}
        await rt.respond_interaction(pending.get("id", ""), {"selectedIds": ["chat"], "customText": ""}, run_id="r-gate-1")
        await session.task
        self.assertEqual(session.running["status"], "succeeded", json.dumps({k: session.running.get(k) for k in ("status", "outcomeReason", "error", "plan", "graphNode")}, ensure_ascii=False))
        self.assertIn("todo_update", model.turn_tool_names[0])
        self.assertIn("parallel_tasks", model.turn_tool_names[0])
        self.assertIn("artifact_write", model.turn_tool_names[0])
        self.assertNotIn("doc_write", model.turn_tool_names[0])
        self.assertIn("tool_search", model.turn_tool_names[0])
        self.assertTrue(model.saw_todo_since)
        self.assertIn("deliverables", model.tool_results[0])
        self.assertEqual(session.running["askUserCount"], 1)
        self.assertEqual(session.running["taskState"]["goal"], "调研趋势")

    def test_parallel_quota_and_post_artifact_convergence_window(self):
        from dv_agent.execution import ExecutionLedger
        run = {"runId": "r-conv", "mode": "craft"}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        self.assertIsNone(ledger.check_parallel_quota())
        ledger.record_parallel_call()
        ledger.record_parallel_call()
        self.assertIsNone(ledger.check_parallel_quota())
        ledger.record_parallel_call()
        self.assertIsNotNone(ledger.check_parallel_quota())

        # Post-artifact convergence window triggers soft landing after window rounds
        run2 = {"runId": "r-conv2", "mode": "craft"}
        ledger2 = ExecutionLedger(run2, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run2["metrics"]["modelRequests"] = 5
        ledger2.mark_artifact_written()
        self.assertIsNone(ledger2.should_soft_land())
        run2["metrics"]["modelRequests"] = 9
        self.assertIsNone(ledger2.should_soft_land())
        run2["metrics"]["modelRequests"] = 10
        self.assertIn("收敛窗口", ledger2.should_soft_land())

        # Default safety cap applies to unlimited main runs (maxModelRequests=0 -> 80 requests)
        run3 = {"runId": "r-safety", "mode": "craft"}
        ledger3 = ExecutionLedger(run3, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run3["metrics"]["modelRequests"] = 78
        self.assertIsNone(ledger3.should_soft_land())
        run3["metrics"]["modelRequests"] = 79
        self.assertIn("执行轮数即将达到上限", ledger3.should_soft_land())

        # Scratch churn increments before formal artifact creation and stops after mark_artifact_written
        for _ in range(14):
            ledger3.record_scratch_activity("workspace_exec", {"command": "echo 1"})
        self.assertEqual(ledger3.scratch_churn, 14)
        ledger3.mark_artifact_written()
        ledger3.record_scratch_activity("artifact_write", {"name": ".scratch/tmp.py"})
        self.assertEqual(ledger3.scratch_churn, 14)

        # Multi-deliverable run: post_artifact_window must not fire while required deliverables are missing
        run_multi = {
            "runId": "r-multi",
            "mode": "craft",
            "deliverables": [
                {"id": "d1", "requirement": "file1", "required": True},
                {"id": "d2", "requirement": "file2", "required": True},
            ],
            "deliveryReceipts": {},
        }
        ledger_multi = ExecutionLedger(run_multi, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run_multi["metrics"]["modelRequests"] = 10
        ledger_multi.mark_artifact_written()
        self.assertIsNone(ledger_multi.post_artifact_request_base)
        run_multi["metrics"]["modelRequests"] = 15
        self.assertIsNone(ledger_multi.should_soft_land())
        run_multi["deliveryReceipts"]["d1"] = {"id": "a1"}
        ledger_multi.mark_artifact_written()
        self.assertIsNone(ledger_multi.post_artifact_request_base)
        run_multi["deliveryReceipts"]["d2"] = {"id": "a2"}
        ledger_multi.mark_artifact_written()
        self.assertEqual(ledger_multi.post_artifact_request_base, 15)
        run_multi["metrics"]["modelRequests"] = 19
        self.assertIsNone(ledger_multi.should_soft_land())
        run_multi["metrics"]["modelRequests"] = 20
        self.assertIn("收敛窗口", ledger_multi.should_soft_land())

        # Refreshing artifact_write extends post_artifact_request_base up to post_artifact_max_window (10)
        run_two = {"runId": "r-two", "mode": "craft"}
        ledger_two = ExecutionLedger(run_two, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run_two["metrics"]["modelRequests"] = 10
        ledger_two.mark_artifact_written()
        run_two["metrics"]["modelRequests"] = 13
        ledger_two.mark_artifact_written()
        self.assertEqual(ledger_two.first_artifact_request_base, 10)
        self.assertEqual(ledger_two.post_artifact_request_base, 13)
        run_two["metrics"]["modelRequests"] = 17
        self.assertIsNone(ledger_two.should_soft_land())
        run_two["metrics"]["modelRequests"] = 18
        self.assertIn("收敛窗口", ledger_two.should_soft_land())

        run_cap = {"runId": "r-cap", "mode": "craft"}
        ledger_cap = ExecutionLedger(run_cap, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run_cap["metrics"]["modelRequests"] = 10
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 14
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 18
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 20
        self.assertIn("收敛窗口", ledger_cap.should_soft_land())

        # Unfinished todos prevent deliverable_ready soft-landing
        run_todos = {
            "runId": "r-todos",
            "mode": "craft",
            "todos": [{"id": "t1", "title": "step 1", "status": "in_progress"}],
        }
        ledger_todos = ExecutionLedger(run_todos, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run_todos["metrics"]["modelRequests"] = 5
        ledger_todos.mark_artifact_written()
        run_todos["metrics"]["modelRequests"] = 12
        self.assertIsNone(ledger_todos.should_soft_land())
        run_todos["todos"][0]["status"] = "completed"
        self.assertIn("收敛窗口", ledger_todos.should_soft_land())

    async def test_workspace_exec_artifacts_do_not_trigger_deliverable_ready(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.tool_registry import ToolRegistry
        from dv_agent.workspace_tools import register_workspace_tools

        run = {"runId": "r-exec", "mode": "craft", "artifacts": []}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run["metrics"]["modelRequests"] = 5
        checkpoints = []

        async def checkpoint():
            checkpoints.append(len(run["artifacts"]))

        async def host(method, payload, **_kwargs):
            if method == "workspace.exec":
                return {"ok": True, "artifacts": [{"id": "a1", "name": "slice.png", "sizeBytes": 100}]}
            if method == "artifact.list":
                return {"total": len(run["artifacts"]), "items": run["artifacts"]}
            return {}

        registry = ToolRegistry()
        session = SimpleNamespace(execution=ledger, checkpoint=checkpoint, context=None)
        config = SimpleNamespace(settings={"skills": []})
        register_workspace_tools(registry, session, run, host, config)

        exec_fn = registry.entries["workspace_exec"][1]
        res = await exec_fn({"code": "print('ok')"})
        self.assertTrue(res["ok"])
        self.assertEqual(len(run["artifacts"]), 1)
        self.assertIsNone(ledger.post_artifact_request_base)
        run["metrics"]["modelRequests"] = 15
        self.assertIsNone(ledger.should_soft_land())

    async def test_plan_revision_loop_and_craft_requires_explicit_todo_completion(self):
        from dv_agent.runtime import TaskRuntime

        class PlanReviseModel:
            def __init__(self):
                self.turns = 0
                self.seen_prompts = []

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.seen_prompts.append("".join(str(m.get("content", "")) for m in messages if m.get("role") in ("user", "tool")))
                idx = self.turns
                self.turns += 1
                if idx == 0:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_p1", "type": "function",
                            "function": {"name": "plan_submit", "arguments": json.dumps({
                                "summary": "生成报告",
                                "steps": [{"id": "1", "title": "写Word报告"}],
                                "deliverables": [{"id": "d1", "requirement": "报告", "required": True, "extension": ".docx"}],
                            }, ensure_ascii=False)},
                        }],
                    }
                if idx == 1:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_p2", "type": "function",
                            "function": {"name": "plan_submit", "arguments": json.dumps({
                                "summary": "直接输出分析结论",
                                "steps": [{"id": "1", "title": "直接输出"}],
                            }, ensure_ascii=False)},
                        }],
                    }
                if idx == 2:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_t1", "type": "function",
                            "function": {"name": "todo_update", "arguments": json.dumps({
                                "todos": [{"id": "1", "title": "直接输出", "status": "done", "result": "已完成"}]
                            }, ensure_ascii=False)},
                        }],
                    }
                if idx == 3:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_v1", "type": "function",
                            "function": {"name": "verification_submit", "arguments": json.dumps({
                                "passed": True, "summary": "已按修改意见直接输出", "references": []
                            }, ensure_ascii=False)},
                        }],
                    }
                return {"role": "assistant", "content": "这是最终直接输出的分析结论。"}

        async def host(method, args=None, **_kwargs):
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            return None

        async def noop(*_, **__):
            pass

        cfg = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}}, secret=lambda _k: asyncio.sleep(0, result=""))
        mcp = SimpleNamespace(tools=lambda: [])
        model = PlanReviseModel()
        rt = TaskRuntime(cfg, model, mcp, host, noop, noop, [], {})
        await rt.start({
            "run": {"runId": "r-plan-rev", "kind": "agent", "mode": "plan", "tabId": "t1", "chatId": "c-plan-rev", "modelId": "m1"},
            "chat": {"id": "c-plan-rev", "messages": [{"role": "user", "content": "帮我调研"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session = rt.runs["r-plan-rev"]
        for _ in range(40):
            if session.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(session.plan_event)
        await rt.confirm_plan(False, "不要生成docx，直接输出分析结果", run_id="r-plan-rev")
        for _ in range(80):
            if len(model.seen_prompts) >= 2 and session.plan_event is not None and (session.running.get("plan") or {}).get("status") == "pending":
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(session.plan_event)
        await rt.confirm_plan(True, "", run_id="r-plan-rev")
        await session.task
        self.assertEqual(session.running["status"], "succeeded", json.dumps({k: session.running.get(k) for k in ("status", "outcomeReason", "error", "plan", "graphNode")}, ensure_ascii=False))
        self.assertTrue(any("不要生成docx" in p for p in model.seen_prompts), repr(model.seen_prompts))

        # An existing artifact and a final answer do not complete a trailing todo.
        async def host_craft(method, args=None, **_kwargs):
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            if method == "artifact.write":
                return {"id": "a1", "name": args["name"], "path": "/tmp/" + args["name"], "previewUrl": "artifact://chat/" + args["name"], "mimeType": "text/markdown", "sizeBytes": 100, "updatedAt": 1}
            return None

        class CraftTrailModel:
            def __init__(self):
                self.turns = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                idx = self.turns
                self.turns += 1
                if idx == 0:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_tu", "type": "function",
                            "function": {"name": "todo_update", "arguments": json.dumps({
                                "todos": [
                                    {"id": "1", "title": "检索", "status": "done", "result": "ok"},
                                    {"id": "2", "title": "输出", "status": "in_progress"},
                                ]
                            }, ensure_ascii=False)},
                        }],
                    }
                if idx == 1:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_aw", "type": "function",
                            "function": {"name": "artifact_write", "arguments": json.dumps({
                                "name": "report.md", "content": "# Report\nok"
                            }, ensure_ascii=False)},
                        }],
                    }
                return {"role": "assistant", "content": "## 调研结论\n已完成分析。"}

        rt2 = TaskRuntime(cfg, CraftTrailModel(), mcp, host_craft, noop, noop, [], {})
        await rt2.start({
            "run": {"runId": "r-craft-trail", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-craft-trail", "modelId": "m1"},
            "chat": {"id": "c-craft-trail", "messages": [{"role": "user", "content": "查看 https://example.com 并总结"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        session2 = rt2.runs["r-craft-trail"]
        await session2.task
        self.assertEqual(session2.running["status"], "failed", repr(session2.running))
        self.assertEqual(session2.running["todos"][1]["status"], "in_progress")

    async def test_plan_gate_and_craft_soft_landing_and_parallel_errors(self):
        from dv_agent.runtime import TaskRuntime
        from dv_agent.execution import ExecutionLedger

        cfg = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}, secret=lambda _k: asyncio.sleep(0, result=""))
        mcp = SimpleNamespace(tools=lambda: [])

        async def noop(*_args, **_kwargs):
            return None

        # 1. Plan mode: _plan_completion_gate intercepts direct answer after tool calls and forces plan_submit
        async def host_plan(method, args=None, **_kwargs):
            if method == "run.checkpoint":
                return {"sequence": args["sequence"]}
            if method == "web.search":
                return {"query": args.get("query"), "results": [{"title": "Example", "url": "https://example.com", "snippet": "ok"}]}
            return None

        class PlanSkipAttemptModel:
            def __init__(self):
                self.turns = 0
                self.seen_user_feedback = []

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                for m in messages:
                    if m.get("role") == "user" and "禁止跳过计划确认" in str(m.get("content") or ""):
                        self.seen_user_feedback.append(str(m["content"]))
                idx = self.turns
                self.turns += 1
                if idx == 0:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": "call_ws", "type": "function", "function": {"name": "web_search", "arguments": json.dumps({"query": "test"})}}],
                    }
                if idx == 1:
                    return {"role": "assistant", "content": "## 直接输出的调研报告\n不应该跳过计划确认。"}
                if idx == 2:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": "call_ps", "type": "function", "function": {"name": "plan_submit", "arguments": json.dumps({"summary": "调研计划", "steps": ["步骤1"]}, ensure_ascii=False)}}],
                    }
                if idx == 3:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": "call_tu_step1", "type": "function", "function": {"name": "todo_update", "arguments": json.dumps({"todos": [{"id": "1", "title": "步骤1", "status": "done", "result": "ok"}]}, ensure_ascii=False)}}],
                    }
                return {"role": "assistant", "content": "已完成。"}

        plan_model = PlanSkipAttemptModel()
        rt1 = TaskRuntime(cfg, plan_model, mcp, host_plan, noop, noop, [], {})
        await rt1.start({
            "run": {"runId": "r-plan-gate", "kind": "agent", "mode": "plan", "tabId": "t1", "chatId": "c-plan-gate", "modelId": "m1"},
            "chat": {"id": "c-plan-gate", "messages": [{"role": "user", "content": "帮我调研前端框架趋势"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        s1 = rt1.runs["r-plan-gate"]
        for _ in range(60):
            if s1.plan_event is not None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(s1.plan_event)
        self.assertTrue(any("禁止跳过计划确认" in fb for fb in plan_model.seen_user_feedback))
        await rt1.confirm_plan(True, "", run_id="r-plan-gate")
        await s1.task
        self.assertEqual(s1.running["status"], "succeeded")

        # 2. A chat-only budget summary preserves todos and the stop reason.
        cfg_short = SimpleNamespace(settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {"maxActiveMs": 0, "maxModelRequests": 3}}, secret=lambda _k: asyncio.sleep(0, result=""))

        class CraftSoftLandModel:
            def __init__(self):
                self.turns = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                idx = self.turns
                self.turns += 1
                if idx == 0:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_tu", "type": "function",
                            "function": {"name": "todo_update", "arguments": json.dumps({
                                "todos": [
                                    {"id": "1", "title": "确认口径", "status": "done", "result": "ok"},
                                    {"id": "2", "title": "抓取数据", "status": "in_progress"},
                                    {"id": "3", "title": "整理结论", "status": "pending"},
                                ]
                            }, ensure_ascii=False)},
                        }],
                    }
                if idx == 1:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": "call_ws2", "type": "function", "function": {"name": "task_state_read", "arguments": "{}"}}],
                    }
                return {"role": "assistant", "content": "## 调研结论\n已基于当前数据在对话中输出完整分析。"}

        rt2 = TaskRuntime(cfg_short, CraftSoftLandModel(), mcp, host_plan, noop, noop, [], {})
        await rt2.start({
            "run": {"runId": "r-craft-soft", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-craft-soft", "modelId": "m1"},
            "chat": {"id": "c-craft-soft", "messages": [{"role": "user", "content": "调研 https://example.com 并在对话中给出结论"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
            "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
            "config": {"skills": [], "mcp": []},
        })
        s2 = rt2.runs["r-craft-soft"]
        await s2.task
        self.assertEqual(s2.running["status"], "cancelled", repr(s2.running))
        self.assertTrue(s2.running.get("settled"))
        self.assertEqual(s2.running["settleReasonCode"], "budget_requests")
        self.assertEqual(s2.running["stopReason"], "budget_soft_land")
        self.assertEqual([t["status"] for t in s2.running["todos"]], ["done", "in_progress", "pending"])

        # 3. parallel_tasks surfaces BudgetExceeded / exception details instead of swallowing them
        from dv_agent.runtime import _run_parallel_tasks, RunContext, ToolRegistry
        from dv_agent.errors import BudgetExceeded

        class FailingWorkerModel:
            async def complete(self, *args, **kwargs):
                raise RuntimeError("upstream socket closed")

        class BudgetWorkerModel:
            async def complete(self, *args, **kwargs):
                raise BudgetExceeded("子任务超时 120s")

        for model_cls, expected in [(FailingWorkerModel, "RuntimeError: upstream socket closed"), (BudgetWorkerModel, "子任务超时 120s")]:
            rt_p = SimpleNamespace(
                config=cfg,
                model=model_cls(),
                checkpoint=noop,
                event=noop,
                host=host_plan,
                execution=ExecutionLedger({"runId": "parent-1"}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}),
            )
            ctx_p = RunContext(
                {"runId": "parent-1", "tabId": "t1"},
                {"id": "c-p", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 32000}},
                {"id": "m1", "model": "m1", "maxContextTokens": 32000},
                "k",
                ToolRegistry(),
                rt_p,
            )
            res = await _run_parallel_tasks(ctx_p, {"tasks": [{"id": "t1", "prompt": "do work"}]})
            self.assertFalse(res["results"][0]["ok"])
            self.assertIn(expected, res["results"][0]["error"])

        # 4. Claude SDK alignment: maxActiveMs=0 does not inject 480s wall-clock soft-land; BUDGET_LOW blocks near-limit fan-out; worker 1-shot synthesis recovers partial findings
        ledger_no_wall = ExecutionLedger({"runId": "r-no-wall", "metrics": {"modelRequests": 5}}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        ledger_no_wall.active_ms = lambda: 600_000
        self.assertIsNone(ledger_no_wall.should_soft_land())

        ledger_low = ExecutionLedger({"runId": "r-low", "metrics": {"modelRequests": 42}}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        rt_low = SimpleNamespace(config=cfg, model=BudgetWorkerModel(), checkpoint=noop, event=noop, host=host_plan, execution=ledger_low)
        ctx_low = RunContext({"runId": "r-low", "tabId": "t1", "metrics": {"modelRequests": 42}}, {"id": "c-low", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 32000}}, {"id": "m1", "model": "m1", "maxContextTokens": 32000}, "k", ToolRegistry(), rt_low)
        with self.assertRaises(AppError) as err_low:
            await _run_parallel_tasks(ctx_low, {"tasks": [{"id": "t1", "prompt": "do work"}]})
        self.assertEqual(err_low.exception.code, "BUDGET_LOW")

        class SynthWorkerModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"role": "assistant", "content": "", "tool_calls": [{"id": "c_tr", "type": "function", "function": {"name": "task_state_read", "arguments": "{}"}}]}
                if not tools:
                    return {"role": "assistant", "content": "已基于已收集数据汇总阶段结论。"}
                raise BudgetExceeded("有效执行时限已用尽")

        reg_w = ToolRegistry()
        async def fake_read(_args):
            return {"goal": "done-data"}
        reg_w.register({"type": "function", "function": {"name": "task_state_read", "parameters": {"type": "object"}}}, fake_read, classification="readonly")
        rt_synth = SimpleNamespace(config=cfg, model=SynthWorkerModel(), checkpoint=noop, event=noop, host=host_plan, execution=ExecutionLedger({"runId": "r-synth"}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}))
        # Temporarily remove task_state_read from _WORKER_EXCLUDED_TOOLS? Instead register a custom readonly tool
        reg_w2 = ToolRegistry()
        async def fake_fetch(_args):
            return {"data": "React 19.3.1"}
        reg_w2.register({"type": "function", "function": {"name": "web_fetch", "parameters": {"type": "object"}}}, fake_fetch, classification="readonly")

        class SynthWorkerModel2:
            def __init__(self):
                self.calls = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"role": "assistant", "content": "", "tool_calls": [{"id": "c_wf", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]}
                if not tools:
                    return {"role": "assistant", "content": "已基于已收集数据汇总阶段结论：React 19.3.1。"}
                raise BudgetExceeded("有效执行时限已用尽")

        rt_synth2 = SimpleNamespace(config=cfg, model=SynthWorkerModel2(), checkpoint=noop, event=noop, host=host_plan, execution=ExecutionLedger({"runId": "r-synth"}, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}))
        ctx_synth = RunContext({"runId": "r-synth", "tabId": "t1", "metrics": {"modelRequests": 1}}, {"id": "c-s", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 32000}}, {"id": "m1", "model": "m1", "maxContextTokens": 32000}, "k", reg_w2, rt_synth2)
        res_synth = await _run_parallel_tasks(ctx_synth, {"tasks": [{"id": "t1", "prompt": "fetch"}]})
        self.assertTrue(res_synth["results"][0]["ok"], repr(res_synth))
        self.assertTrue(res_synth["results"][0].get("partial"))
        self.assertIn("React 19.3.1", res_synth["results"][0]["output"])

        # 5. Tool error on turn 1 does not poison final text completion on turn 2 (last_failed reset / Claude SDK alignment)
        reg_err_recover = ToolRegistry()
        async def failing_fetch(_args):
            return {"error": "HTTP 403 Forbidden"}
        reg_err_recover.register({"type": "function", "function": {"name": "web_fetch", "parameters": {"type": "object"}}}, failing_fetch, classification="readonly")

        class RecoverAfterToolErrorModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"role": "assistant", "content": "", "tool_calls": [{"id": "c_err", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]}
                return {"role": "assistant", "content": "目标站点返回 403，已说明数据缺口并完成整理。"}

        run_rec = {"runId": "r-rec", "tabId": "t1", "metrics": {"modelRequests": 1}}
        rt_rec = SimpleNamespace(config=cfg, model=RecoverAfterToolErrorModel(), checkpoint=noop, event=noop, host=host_plan, execution=ExecutionLedger(run_rec, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}))
        ctx_rec = RunContext(run_rec, {"id": "c-rec", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 32000}}, {"id": "m1", "model": "m1", "maxContextTokens": 32000}, "k", reg_err_recover, rt_rec)
        res_rec = await _run_parallel_tasks(ctx_rec, {"tasks": [{"id": "market", "prompt": "check 2025 survey"}]})
        self.assertTrue(res_rec["results"][0]["ok"], repr(res_rec))
        self.assertIn("403", res_rec["results"][0]["output"])
        self.assertEqual(run_rec["workers"][0]["status"], "succeeded")

        # 6. Non-BudgetExceeded incomplete worker still triggers graceful fallback synthesis
        class IncompleteThenSynthModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, model, key, messages, tools, delta, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"role": "assistant", "content": "", "tool_calls": [{"id": "c_ok", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]}
                if not tools:
                    return {"role": "assistant", "content": "降级汇总：React 19.3.1 稳定发布。"}
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c_ok2", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]}

        run_inc = {"runId": "r-inc", "tabId": "t1", "metrics": {"modelRequests": 1}}
        cfg_inc = SimpleNamespace(settings={
            "skills": [],
            "safety": {"autoApprove": True, "autoApproveLevels": ["readonly", "navigation"]},
            "executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0, "workerMaxModelRequests": 2},
        })
        rt_inc = SimpleNamespace(config=cfg_inc, model=IncompleteThenSynthModel(), checkpoint=noop, event=noop, host=host_plan, execution=ExecutionLedger(run_inc, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}))
        ctx_inc = RunContext(run_inc, {"id": "c-inc", "messages": [], "traces": [], "context": {"tokens": 0, "limit": 32000}}, {"id": "m1", "model": "m1", "maxContextTokens": 32000}, "k", reg_w2, rt_inc)
        res_inc = await _run_parallel_tasks(ctx_inc, {"tasks": [{"id": "market2", "prompt": "fetch"}]})
        self.assertTrue(res_inc["results"][0]["ok"], repr(res_inc))
        self.assertIn("React 19.3.1", res_inc["results"][0]["output"])

    async def test_skill_read_actionable_errors(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from dv_agent.errors import AppError
        from dv_agent.runtime import TaskRuntime
        from dv_agent.skills import read_skill

        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo\n---\n# Demo\n", encoding="utf-8")
            refs = skill_dir / "references"
            refs.mkdir()
            (refs / "components.md").write_text("# Components\n", encoding="utf-8")
            (skill_dir / "bad_utf8.md").write_bytes(b"\xff\xfe\x00\x00")

            # Missing file suggests matching relative path in references/
            with self.assertRaises(AppError) as missing_ctx:
                read_skill(skill_dir, "components.md")
            self.assertIn("技能资源不存在: components.md", str(missing_ctx.exception))
            self.assertIn("references/components.md", str(missing_ctx.exception))

            # Directory target lists available files inside directory
            with self.assertRaises(AppError) as dir_ctx:
                read_skill(skill_dir, "references")
            self.assertIn("目标是目录而非文件", str(dir_ctx.exception))
            self.assertIn("references/components.md", str(dir_ctx.exception))

            # Invalid UTF-8 reports encoding specifically
            with self.assertRaises(AppError) as enc_ctx:
                read_skill(skill_dir, "bad_utf8.md")
            self.assertIn("UTF-8", str(enc_ctx.exception))

            # Path traversal outside skill root is still blocked without leaking files
            with self.assertRaises(AppError) as trav_ctx:
                read_skill(skill_dir, "../outside.md")
            self.assertIn("只能读取技能目录内的文本资源", str(trav_ctx.exception))

            # Runtime skill_read distinguishes missing id vs unknown id and surfaces enabled skill IDs
            async def noop_async(*_args, **_kwargs):
                return {}

            cfg = SimpleNamespace(
                settings={
                    "skills": [
                        {"id": "skill-1", "name": "skill-dataview", "directory": str(skill_dir), "enabled": True},
                        {"id": "skill-2", "name": "disabled-skill", "directory": str(skill_dir), "enabled": False},
                    ],
                    "mcpServers": [],
                    "safety": {"autoApprove": True, "autoApproveLevels": ["readonly", "navigation"]},
                }
            )
            runtime = TaskRuntime(cfg, SimpleNamespace(), SimpleNamespace(tools=lambda: []), noop_async, noop_async, noop_async, [])
            registry = runtime.make_tools({"runId": "r-skill", "tabId": "t1"}, SimpleNamespace(context=None))

            # Single enabled skill: omitting id or passing skill name resolves automatically
            content_omitted = await registry.call("skill_read", {"file": "references/components.md"})
            self.assertEqual(content_omitted, "# Components\n")
            content_by_name = await registry.call("skill_read", {"id": "skill-dataview", "file": "references/components.md"})
            self.assertEqual(content_by_name, "# Components\n")

            with self.assertRaises(AppError) as bad_id_ctx:
                await registry.call("skill_read", {"id": "unknown-id", "file": "SKILL.md"})
            self.assertIn("技能不存在或已停用: unknown-id", str(bad_id_ctx.exception))
            self.assertIn("skill-dataview(skill-1)", str(bad_id_ctx.exception))

            content = await registry.call("skill_read", {"id": "skill-1", "file": "references/components.md"})
            self.assertEqual(content, "# Components\n")

            # Multiple enabled skills: omitting id fails with enabled list; duplicate name reports ambiguity
            cfg_multi = SimpleNamespace(
                settings={
                    "skills": [
                        {"id": "skill-1", "name": "skill-dataview", "directory": str(skill_dir), "enabled": True},
                        {"id": "skill-2", "name": "skill-dataview", "directory": str(skill_dir), "enabled": True},
                        {"id": "skill-3", "name": "disabled-skill", "directory": str(skill_dir), "enabled": False},
                    ],
                    "mcpServers": [],
                    "safety": {"autoApprove": True, "autoApproveLevels": ["readonly", "navigation"]},
                }
            )
            rt_multi = TaskRuntime(cfg_multi, SimpleNamespace(), SimpleNamespace(tools=lambda: []), noop_async, noop_async, noop_async, [])
            reg_multi = rt_multi.make_tools({"runId": "r-skill-2", "tabId": "t1"}, SimpleNamespace(context=None))

            with self.assertRaises(AppError) as no_id_ctx:
                await reg_multi.call("skill_read", {"file": "references/components.md"})
            self.assertIn("缺少必填参数 id", str(no_id_ctx.exception))
            self.assertIn("skill-dataview(skill-1)", str(no_id_ctx.exception))
            self.assertNotIn("skill-3", str(no_id_ctx.exception))

            with self.assertRaises(AppError) as ambig_ctx:
                await reg_multi.call("skill_read", {"id": "skill-dataview", "file": "SKILL.md"})
            self.assertIn("技能名称存在歧义", str(ambig_ctx.exception))
            self.assertIn("skill-1", str(ambig_ctx.exception))
            self.assertIn("skill-2", str(ambig_ctx.exception))


if __name__ == "__main__":
    unittest.main()
