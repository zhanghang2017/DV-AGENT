import asyncio
import copy
import json
import tempfile
import unittest
from types import SimpleNamespace

from dv_agent.compact import resolve_context_budget
from dv_agent.context_projection import replay_evicted_tool_bodies
from dv_agent.errors import AppError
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

    def test_unified_80_percent_budget_thresholds_and_95_hard_fallback(self):
        budget = resolve_context_budget({"contextWindow": 131072})
        usable = 131072 - min(16384, int(131072 * 0.25)) - int(131072 * 0.05)
        self.assertEqual(budget["input_budget"], usable)
        self.assertEqual(budget["auto_compact_trigger"], int(usable * 0.80))
        self.assertEqual(budget["hard_fallback_trigger"], int(usable * 0.95))
        self.assertEqual(budget["target_tokens"], int(usable * 0.50))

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

    def test_replay_fast_path_and_mcp_doc_hardening(self):
        from dv_agent.mcp_client import _stdio_env
        from dv_agent.doc_tools import read_document

        history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "x"}}]}, {"role": "tool", "tool_call_id": "1", "content": "short"}]
        out, _evicted = replay_evicted_tool_bodies(history, [])
        self.assertIs(out, history)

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

    def test_workspace_exec_new_outputs_progress_while_repeated_outputs_stagnate(self):
        from dv_agent.execution import ExecutionLedger

        ledger = ExecutionLedger({"runId": "r-streak", "metrics": {}}, {})
        for i in range(16):
            self.assertTrue(ledger.evaluate_call_evidence("workspace_exec", {"stdout": f"out-{i}"}, failed=False, tool_name="workspace_exec"))
            ledger.record_batch_progress(progress_kind="new_evidence")
        self.assertIsNone(ledger.soft_land_info()[0])

        for _ in range(6):
            self.assertFalse(ledger.evaluate_call_evidence("workspace_exec", {"stdout": "out-0"}, failed=False, tool_name="workspace_exec"))
            ledger.record_batch_progress(progress_kind="no_progress")
        self.assertIsNotNone(ledger.soft_land_info()[0])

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
            seen_prompts.append((tools, [m.get("content", "") for m in messages if m.get("role") in ("system", "user")]))
            if rounds <= 7:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{rounds}", "function": {"name": "ro_tool", "arguments": "{}"}}]}
            if rounds == 8:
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

        self.assertEqual(rounds, 9)
        self.assertEqual(seen_prompts[7][0], [])
        self.assertFalse(any("[当前节点：Craft 模式]" in str(c) for c in seen_prompts[7][1]))
        self.assertIn("## 完整分析报告", chat["messages"][-1]["content"])

    async def test_final_reply_with_deliverables_disables_tools_and_retries_ignored_tool_calls(self):
        registry = ToolRegistry()

        async def doc_write(_args):
            return {"ok": True}

        registry.register(
            {"type": "function", "function": {"name": "doc_write", "parameters": {"type": "object", "properties": {}}}},
            doc_write,
            classification="side_effect",
        )

        seen_calls = []
        rounds = 0

        async def complete(model, key, messages, tools, delta, **kwargs):
            nonlocal rounds
            rounds += 1
            seen_calls.append({
                "tools": [t["function"]["name"] for t in tools],
                "tool_choice": kwargs.get("tool_choice"),
                "messages": messages,
            })
            if rounds == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "doc_write", "arguments": "{}"}}]}
            if rounds == 2:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "workspace_exec", "arguments": "{}"}}]}
            return {"role": "assistant", "content": "## 最终总结\n\n已完成阶段性数据整理，未完成部分为 DOCX 导出。", "tool_calls": []}

        async def noop(*_, **__):
            pass

        from unittest.mock import patch

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 20}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {
            "runId": "r-soft-land-deliverables",
            "tabId": "t1",
            "mode": "craft",
            "deliverables": [{"id": "doc_1", "requirement": "提交 DOCX 文件", "required": True, "extension": ".docx"}],
        }
        chat = {"id": "c-soft-land-deliverables", "messages": [{"role": "user", "content": "帮我完成任务"}], "traces": []}
        with patch("dv_agent.runtime.MAX_TOOL_ROUNDS", 1):
            await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, rt))

        self.assertEqual(rounds, 3)
        self.assertIn("doc_write", seen_calls[1]["tools"])
        self.assertEqual(seen_calls[2]["tools"], [])
        self.assertEqual(seen_calls[2]["tool_choice"], "none")
        self.assertIn("已完成阶段性数据整理", chat["messages"][-1]["content"])

    async def test_unified_80_budget_watermark_injects_once_with_runtime_origin(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.react_context import ContextService

        registry = ToolRegistry()
        service = ContextService(max_tool_rounds=80)
        run = {"runId": "r-wm-80", "mode": "craft", "metrics": {"modelRequests": 74}}
        chat = {"id": "c-wm", "messages": [{"role": "user", "content": "任务"}], "traces": []}
        ledger = ExecutionLedger(run, {"maxModelRequests": 0, "maxActiveMs": 0})
        rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=lambda: asyncio.sleep(0))
        ctx = RunContext(run, chat, {}, "", registry, rt)
        media = SimpleNamespace(prune_stale_images=lambda *_, **__: None, build_visual_context_message=lambda: None, prune_for_compaction=lambda: None)
        common = dict(context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=None, media=media, system={"role": "system", "content": "sys"}, workflow=None, final_reply=False, soft_land_reason=None, total_tool_rounds=1, tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None)

        step74 = await service.prepare_step(**common)
        self.assertFalse(any("[执行预算水位" in str(m.get("content")) for m in step74.model_messages))

        # Reaching 75% enters stage-1 wrap-up once
        run["metrics"]["modelRequests"] = 75
        step75 = await service.prepare_step(**common)
        self.assertTrue(any("[执行预算水位 75%]" in str(m.get("content")) for m in step75.model_messages))
        self.assertTrue(ledger.watermark_notified)

        # Does not duplicate on subsequent steps below 90%
        run["metrics"]["modelRequests"] = 81
        step81 = await service.prepare_step(**common)
        self.assertFalse(any("[执行预算水位" in str(m.get("content")) for m in step81.model_messages))

        # Reaching 90% enters stage-2 strong wrap-up once
        run["metrics"]["modelRequests"] = 90
        step90 = await service.prepare_step(**common)
        self.assertTrue(any("[执行预算水位 90%]" in str(m.get("content")) for m in step90.model_messages))
        self.assertTrue(ledger.watermark_90_notified)

        # Tool rounds dimension independently triggers 75% wrap-up even when modelRequests is low
        run2 = {"runId": "r-wm-rounds", "mode": "craft", "metrics": {"modelRequests": 10}}
        ledger2 = ExecutionLedger(run2, {"maxModelRequests": 100, "maxActiveMs": 0})
        ctx2 = RunContext(run2, chat, {}, "", registry, rt)
        step_rounds = await service.prepare_step(**{**common, "context": ctx2, "run": run2, "ledger": ledger2, "total_tool_rounds": 60})
        self.assertTrue(any("[执行预算水位 75%]" in str(m.get("content")) for m in step_rounds.model_messages))
        self.assertTrue(ledger2.watermark_notified)

        # final_reply never injects a late budget watermark
        run3 = {"runId": "r-wm-final", "mode": "craft", "metrics": {"modelRequests": 85}}
        ledger3 = ExecutionLedger(run3, {"maxModelRequests": 100, "maxActiveMs": 0})
        ctx3 = RunContext(run3, chat, {}, "", registry, rt)
        step_final = await service.prepare_step(**{**common, "context": ctx3, "run": run3, "ledger": ledger3, "final_reply": True})
        self.assertFalse(any("[执行预算水位" in str(m.get("content")) or "[预算提醒]" in str(m.get("content")) for m in step_final.model_messages))

    async def test_model_output_truncated_recovers_twice_resets_on_success_and_fails_on_third(self):
        from dv_agent.errors import AppError

        registry = ToolRegistry()

        async def ro_tool(_args):
            return {"ok": True}

        registry.register(
            {"type": "function", "function": {"name": "ro_tool", "parameters": {"type": "object", "properties": {}}}},
            ro_tool,
            classification="readonly",
        )

        seen_feedbacks = []
        rounds = 0

        async def complete(model, key, messages, tools, delta, **kwargs):
            nonlocal rounds
            rounds += 1
            seen_feedbacks.append([m.get("content", "") for m in messages if m.get("role") == "user"])
            if rounds in (1, 2):
                await delta("partial truncated output")
                raise AppError("回复达到模型的输出长度上限，内容已截断", "MODEL_OUTPUT_TRUNCATED")
            if rounds == 3:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "ro_tool", "arguments": "{}"}}]}
            if rounds in (4, 5):
                raise AppError("回复达到模型的输出长度上限，内容已截断", "MODEL_OUTPUT_TRUNCATED")
            return {"role": "assistant", "content": "已分步完成所有输出。", "tool_calls": []}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 20}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {"runId": "r-trunc-recover", "tabId": "t1", "mode": "craft"}
        chat = {"id": "c-trunc-recover", "messages": [{"role": "user", "content": "请执行"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, rt))

        self.assertEqual(rounds, 6)
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertTrue(any("拆分为更小的增量步骤" in str(c) for c in seen_feedbacks[1]))
        self.assertTrue(any("拆分为更小的增量步骤" in str(c) for c in seen_feedbacks[4]))
        self.assertFalse(any("partial truncated output" in str(m.get("content") or "") for m in chat["messages"]))
        self.assertEqual(chat["messages"][-1]["content"], "已分步完成所有输出。")

        # 3 consecutive truncations must still fail with MODEL_OUTPUT_TRUNCATED
        rounds2 = 0

        async def always_truncate(model, key, messages, tools, delta, **kwargs):
            nonlocal rounds2
            rounds2 += 1
            raise AppError("回复达到模型的输出长度上限，内容已截断", "MODEL_OUTPUT_TRUNCATED")

        rt2 = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 20}}),
            model=SimpleNamespace(complete=always_truncate),
            checkpoint=noop,
            event=noop,
        )
        run2 = {"runId": "r-trunc-fail", "tabId": "t1", "mode": "craft"}
        chat2 = {"id": "c-trunc-fail", "messages": [{"role": "user", "content": "请执行"}], "traces": []}
        with self.assertRaises(AppError) as caught:
            await AgentExecutor().execute(RunContext(run2, chat2, {}, "", registry, rt2))
        self.assertEqual(rounds2, 3)
        self.assertEqual(caught.exception.code, "MODEL_OUTPUT_TRUNCATED")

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
                if idx == 3:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_comp",
                                "type": "function",
                                "function": {
                                    "name": "completion_submit",
                                    "arguments": json.dumps({"status": "completed", "summary": "已完成确认与记录"}, ensure_ascii=False),
                                },
                            }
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
        self.assertIsNone(ledger2.soft_land_info()[0])
        run2["metrics"]["modelRequests"] = 9
        self.assertIsNone(ledger2.soft_land_info()[0])
        run2["metrics"]["modelRequests"] = 10
        self.assertIn("收敛窗口", ledger2.soft_land_info()[0])

        # Default safety cap applies to unlimited main runs (maxModelRequests=0 -> 100 requests)
        run3 = {"runId": "r-safety", "mode": "craft"}
        ledger3 = ExecutionLedger(run3, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run3["metrics"]["modelRequests"] = 98
        self.assertIsNone(ledger3.soft_land_info()[0])
        run3["metrics"]["modelRequests"] = 99
        self.assertIn("执行轮数即将达到上限", ledger3.soft_land_info()[0])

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
        self.assertIsNone(ledger_multi.soft_land_info()[0])
        run_multi["deliveryReceipts"]["d1"] = {"id": "a1"}
        ledger_multi.mark_artifact_written()
        self.assertIsNone(ledger_multi.post_artifact_request_base)
        run_multi["deliveryReceipts"]["d2"] = {"id": "a2"}
        ledger_multi.mark_artifact_written()
        self.assertEqual(ledger_multi.post_artifact_request_base, 15)
        run_multi["metrics"]["modelRequests"] = 19
        self.assertIsNone(ledger_multi.soft_land_info()[0])
        run_multi["metrics"]["modelRequests"] = 20
        self.assertIn("收敛窗口", ledger_multi.soft_land_info()[0])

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
        self.assertIsNone(ledger_two.soft_land_info()[0])
        run_two["metrics"]["modelRequests"] = 18
        self.assertIn("收敛窗口", ledger_two.soft_land_info()[0])

        run_cap = {"runId": "r-cap", "mode": "craft"}
        ledger_cap = ExecutionLedger(run_cap, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        run_cap["metrics"]["modelRequests"] = 10
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 14
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 18
        ledger_cap.mark_artifact_written()
        run_cap["metrics"]["modelRequests"] = 20
        self.assertIn("收敛窗口", ledger_cap.soft_land_info()[0])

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
        self.assertIsNone(ledger_todos.soft_land_info()[0])
        run_todos["todos"][0]["status"] = "completed"
        self.assertIn("收敛窗口", ledger_todos.soft_land_info()[0])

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
        self.assertIsNone(ledger.soft_land_info()[0])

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
        self.assertIsNone(ledger_no_wall.soft_land_info()[0])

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


    async def test_prepare_step_does_not_false_autocompact_when_evicted_already_masked(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.media import RunMediaBuffer
        from dv_agent.react_context import ContextService

        huge_old_tool = json.dumps({"resultRef": "ref-huge", "text": "X" * 320000})
        messages = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "browser_read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": huge_old_tool},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "browser_read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t2", "content": "small recent result"},
        ]
        chat = {"id": "c-no-false-compact", "messages": messages, "compact": {"upto": 0, "summary": "", "evicted": [{"callId": "t1"}]}}
        run = {"runId": "r-no-false-compact", "tabId": "t1", "mode": "craft", "graphNode": "craft_node", "metrics": {"modelRequests": 5}}

        compact_called = False

        class GuardSummaryModel:
            async def complete(self, *args, **kwargs):
                nonlocal compact_called
                compact_called = True
                return {"content": "should not run"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}),
            checkpoint=noop,
            event=noop,
        )
        registry = ToolRegistry()
        ctx = RunContext(run, chat, {"model": "m1", "contextWindow": 131072}, "", registry, rt)
        ledger = ExecutionLedger(run, {})
        step_ctx = await ContextService().prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=GuardSummaryModel(),
            media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            total_tool_rounds=3,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
        )
        self.assertFalse(compact_called)
        self.assertEqual(chat["compact"]["upto"], 0)
        self.assertEqual(chat["compact"]["summary"], "")
        self.assertEqual(step_ctx.history_message_count, len(messages) + 1)

    async def test_craft_node_emits_once_read_only_pacing_feedback_after_8_rounds(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.media import RunMediaBuffer
        from dv_agent.react_context import ContextService

        chat = {"id": "c-pacing", "messages": [{"role": "user", "content": "build page"}]}
        run = {"runId": "r-pacing", "tabId": "t1", "mode": "craft", "graphNode": "craft_node", "metrics": {"modelRequests": 8}}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}), checkpoint=noop, event=noop)
        ctx = RunContext(run, chat, {"model": "m1", "contextWindow": 131072}, "", ToolRegistry(), rt)
        ledger = ExecutionLedger(run, {})
        for _ in range(8):
            ledger.record_batch_progress(progress_kind="new_evidence")

        svc = ContextService()
        step1 = await svc.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
            summary_model=SimpleNamespace(), media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"}, workflow=None,
            final_reply=False, soft_land_reason=None, total_tool_rounds=8,
            tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertTrue(any("[执行状态对齐]" in str(m.get("content", "")) for m in step1.model_messages))
        self.assertEqual(ledger.read_only_pacing_level, 1)

        # One-shot per level: subsequent turn at round 9 does not repeat level 1
        step2 = await svc.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
            summary_model=SimpleNamespace(), media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"}, workflow=None,
            final_reply=False, soft_land_reason=None, total_tool_rounds=9,
            tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertFalse(any("[执行状态对齐]" in str(m.get("content", "")) for m in step2.model_messages))

        # No repeated escalation prompt is emitted at 12 read-only rounds
        ledger.reset_token_anchor()
        for _ in range(4):
            ledger.record_batch_progress(progress_kind="new_evidence")
        self.assertEqual(ledger.read_only_rounds, 12)
        step3 = await svc.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
            summary_model=SimpleNamespace(), media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"}, workflow=None,
            final_reply=False, soft_land_reason=None, total_tool_rounds=12,
            tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertFalse(any("[执行状态对齐]" in str(m.get("content", "")) for m in step3.model_messages))
        self.assertEqual(ledger.read_only_pacing_level, 1)

    def test_unknown_mcp_tool_does_not_produce_applied_mutation_effect(self):
        from dv_agent.tool_executor import derive_tool_effect

        unknown_eff = derive_tool_effect("mcp_94d1ba6174fd_0", {"url": "https://example.com"}, "unknown", False)
        self.assertNotEqual(unknown_eff["status"], "applied")
        self.assertEqual(derive_tool_effect("mcp_export_asset", {"resourceId": "1:2"}, "side_effect", False, effect_type="read")["type"], "read")
        self.assertEqual(derive_tool_effect("browser_snapshot", {}, "readonly", False)["type"], "read")
        eval_eff = derive_tool_effect("browser_evaluate", {"function": "() => window.__DVSDK__.setProps({})"}, "side_effect", False)
        self.assertEqual(eval_eff["type"], "mutation")
        self.assertEqual(eval_eff["status"], "unknown")
        art_eff = derive_tool_effect("artifact_write", {"name": "a.md"}, "side_effect", False)
        self.assertEqual(art_eff["type"], "artifact")
        self.assertEqual(art_eff["status"], "applied")

    def test_skill_read_batch_offload_preserves_file_index_and_headings(self):
        from dv_agent.tool_executor import ToolExecutionService

        service = ToolExecutionService()

        async def fake_host(method, payload):
            self.assertEqual(method, "toolResult.save")
            return {"ref": "ref-batch-1", "totalChars": len(payload["content"])}

        rt = SimpleNamespace(host=fake_host)
        ledger = SimpleNamespace(estimate_with_anchor=lambda _msgs: 1000)
        result = {
            "id": "skill-dv",
            "files": {
                "references/bar.md": "# 柱状图\n## 配置项\n" + ("a" * 16000),
                "references/pie.md": "# 饼图\n## 环形样式\n" + ("b" * 16000),
                "references/table.md": "# 轮播表\n## 列定义\n" + ("c" * 10000),
            },
        }
        trace: dict = {}
        serialized = asyncio.run(
            service._serialize_and_offload_result(
                tool_name="skill_read",
                args={"id": "skill-dv", "files": list(result["files"].keys())},
                result=result,
                failed=False,
                desc=None,
                rt=rt,
                run={"runId": "r1"},
                trace=trace,
                ledger=ledger,
                model_messages=[],
                budget={"input_budget": 100000},
            )
        )
        payload = json.loads(serialized)
        self.assertEqual(payload["resultRef"], "ref-batch-1")
        self.assertNotIn("preview", payload)
        self.assertIn("fileIndex", payload)
        by_file = {item["file"]: item for item in payload["fileIndex"]}
        self.assertEqual(set(by_file.keys()), {"references/bar.md", "references/pie.md", "references/table.md"})
        self.assertIn("柱状图", by_file["references/bar.md"]["headings"])
        self.assertIn("环形样式", by_file["references/pie.md"]["headings"])
        self.assertIn("列定义", by_file["references/table.md"]["headings"])

    def test_clear_tool_results_masked_skill_read_includes_headings(self):
        from dv_agent.compact import _mask_tool_observation

        raw = json.dumps({
            "id": "dv",
            "files": {
                "references/bar.md": "# 柱状图\n## 坐标轴\n## 系列配置\n" + ("x" * 1000),
            },
        }, ensure_ascii=False)
        masked = _mask_tool_observation(raw, "skill_read", {"id": "dv", "files": ["references/bar.md"]})
        self.assertIn("references/bar.md", masked)
        self.assertIn("柱状图", masked)
        self.assertIn("坐标轴", masked)

    def test_media_buffer_caps_non_reference_images_and_marks_screenshot_loaded(self):
        from dv_agent.media import RunMediaBuffer

        buf = RunMediaBuffer()
        def _img_part(tag: str) -> dict:
            return {"type": "image", "data": tag * 32, "mimeType": "image/png"}

        # Active reference image (explicit normalized purpose metadata)
        buf.ingest_tool_result_details(
            "mcp_figma_export",
            "c0",
            {"purpose": "reference", "isReference": True, "content": [_img_part("A")]},
            round_idx=1,
        )
        # Five readImage calls across different rounds -> no arbitrary hardcoded count cap in ingest;
        # visual token budget & lifecycle decay govern retention in prune_stale_images.
        for i, tag in enumerate(("B", "C", "D", "F", "G"), start=2):
            buf.ingest_tool_result_details(
                "readImage",
                f"c{i}",
                {"meta": {"id": f"img-{i}", "name": f"f{i}.png"}, "content": [_img_part(tag)]},
                round_idx=i,
            )
        non_ref = [
            k for k, v in buf.transient_images.items()
            if not v.get("is_active_reference") and k != "browser_screenshot:latest"
        ]
        self.assertEqual(len(non_ref), 5)

        # browser_screenshot marks visualContextLoaded=True
        res = buf.ingest_tool_result_details(
            "browser_screenshot",
            "c5",
            {"path": "shot.png", "attachmentId": "att-1", "content": [_img_part("E")]},
            round_idx=6,
        )
        self.assertTrue(res.cleaned_result.get("visualContextLoaded"))
        self.assertIn("browser_screenshot:latest", buf.transient_images)

        # Mark seen before explicit slot cap test
        buf.build_visual_context_message()
        # prune_stale_images with max_non_ref_slots=1 keeps active reference and latest screenshot, drops oldest non-ref slot
        removed = buf.prune_stale_images(max_non_ref_slots=1)
        self.assertGreaterEqual(removed, 1)
        self.assertIn("browser_screenshot:latest", buf.transient_images)
        self.assertTrue(any(v.get("is_active_reference") for v in buf.transient_images.values()))

    def test_browser_visual_compare_prefers_active_reference_over_recent_read_image(self):
        import base64
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.media import RunMediaBuffer
        from dv_agent.tool_registry import ToolRegistry

        # Build two tiny valid PNGs with different aspect ratios (ref: 4x2, slice/actual: 2x4)
        import struct, zlib
        def _png(w: int, h: int, rgb: tuple[int, int, int]) -> str:
            raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
            def _chunk(tag: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
            return base64.b64encode(png_bytes).decode("ascii")

        ref_b64 = _png(8, 4, (10, 20, 30))
        slice_b64 = _png(4, 4, (200, 100, 50))
        cur_b64 = _png(4, 8, (10, 20, 30))  # Different aspect ratio -> triggers ratioMismatch hint

        buf = RunMediaBuffer()
        buf.ingest_tool_result_details(
            "mcp_figma_export",
            "ref-main",
            {"purpose": "reference", "isReference": True, "content": [{"type": "image", "data": ref_b64, "mimeType": "image/png"}]},
            round_idx=1,
        )
        buf.ingest_tool_result_details(
            "readImage",
            "slice-call",
            {"meta": {"id": "slice-img"}, "content": [{"type": "image", "data": slice_b64, "mimeType": "image/png"}]},
            round_idx=2,
        )

        async def fake_host(method, payload, **_kw):
            if method == "browser.run" and payload.get("name") == "browser_take_screenshot":
                return {
                    "result": {
                        "url": "http://localhost:8080/designer",
                        "pageKey": "pk-1",
                        "revision": 1,
                        "content": [{"type": "image", "data": cur_b64, "mimeType": "image/png"}],
                    }
                }
            return {}

        async def noop_checkpoint():
            return None

        session = SimpleNamespace(
            active_tool_call_id="cmp-1",
            media=buf,
            image_store=buf.image_store,
            visual_compares={},
            checkpoint=noop_checkpoint,
        )
        run = {"runId": "r-cmp"}
        registry = ToolRegistry()
        register_browser_tools(registry, session, run, fake_host, [])
        compare_fn = registry.entries["browser_visual_compare"][1]
        out = asyncio.run(compare_fn({}))
        self.assertEqual(out["status"], "compared")
        self.assertEqual(out["referenceId"], "ref-main")
        self.assertTrue(out["ratioMismatch"])
        self.assertIn("hint", out)

    def test_workspace_exec_mounts_enabled_skill_script_as_base64_input(self):
        import base64
        import tempfile
        from pathlib import Path
        from dv_agent.errors import AppError
        from dv_agent.tool_registry import ToolRegistry
        from dv_agent.workspace_tools import register_workspace_tools

        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "skill-demo"
            (skill_dir / "scripts").mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
            (skill_dir / "scripts" / "visual_diff.py").write_text("print('diff-ok')\n", encoding="utf-8")

            captured = {}

            async def fake_host(method, payload, **_kw):
                captured["method"] = method
                captured["payload"] = payload
                return {"exitCode": 0, "stdout": "diff-ok\n", "artifacts": []}

            session = SimpleNamespace(execution=None, context=None)
            run = {"runId": "r-ws"}
            config = SimpleNamespace(
                settings={
                    "skills": [
                        {"id": "sk-1", "name": "skill-demo", "enabled": True, "directory": str(skill_dir)},
                        {"id": "sk-off", "name": "disabled-skill", "enabled": False, "directory": str(skill_dir)},
                    ]
                }
            )
            registry = ToolRegistry()
            register_workspace_tools(registry, session, run, fake_host, config)
            exec_fn = registry.entries["workspace_exec"][1]

            res = asyncio.run(
                exec_fn({
                    "code": "import subprocess; print('ok')",
                    "inputs": [{"skillId": "skill-demo", "skillFile": "scripts/visual_diff.py", "name": "visual_diff.py"}],
                })
            )
            self.assertEqual(res["exitCode"], 0)
            self.assertEqual(captured["method"], "workspace.exec")
            mounted = captured["payload"]["inputs"][0]
            self.assertEqual(mounted["name"], "visual_diff.py")
            self.assertEqual(base64.b64decode(mounted["contentBase64"]).decode("utf-8"), "print('diff-ok')\n")

            with self.assertRaises(AppError):
                asyncio.run(
                    exec_fn({
                        "code": "print(1)",
                        "inputs": [{"skillId": "sk-off", "skillFile": "scripts/visual_diff.py", "name": "visual_diff.py"}],
                    })
                )
            with self.assertRaises(AppError):
                asyncio.run(
                    exec_fn({
                        "code": "print(1)",
                        "inputs": [{"skillId": "sk-1", "skillFile": "../secret.py", "name": "secret.py"}],
                    })
                )

    def test_craft_todo_gate_auto_closes_final_readonly_in_progress_step_only(self):
        from dv_agent.state_machine import PlanExecuteStateMachine

        long_reply = "已完成国家统计局 2026 年 11 月全部核心宏观指标抓取与结构化分析：" + "关键结论与数据对比详情。" * 8

        # 1. Single remaining in_progress readonly step + substantive reply -> auto-closes and allows stop
        run_ok = {
            "todos": [
                {"id": "t1", "title": "抓取数据", "status": "done", "verification": "readonly"},
                {"id": "t2", "title": "汇总并输出分析结论", "status": "in_progress", "verification": "readonly"},
            ],
            "taskState": {"completed": ["抓取数据"], "currentStep": "汇总并输出分析结论", "pending": ["汇总并输出分析结论"]},
        }
        allow, reason = PlanExecuteStateMachine._craft_completion_gate(run_ok, {"content": long_reply})
        self.assertTrue(allow, reason)
        self.assertEqual(run_ok["todos"][1]["status"], "done")
        self.assertTrue(run_ok.get("_autoClosedFinalTodo"))
        self.assertIn("汇总并输出分析结论", run_ok["taskState"]["completed"])

        # 2. Pending step or visual verification step or short reply -> still strictly blocked
        for run_blocked, reply in [
            ({"todos": [{"id": "t1", "title": "未开始步骤", "status": "pending", "verification": "readonly"}]}, long_reply),
            ({"todos": [{"id": "t1", "title": "视觉验收", "status": "in_progress", "verification": "visual"}]}, long_reply),
            ({"todos": [{"id": "t1", "title": "汇总结论", "status": "in_progress", "verification": "readonly"}]}, "好的"),
        ]:
            allow_b, _ = PlanExecuteStateMachine._craft_completion_gate(run_blocked, {"content": reply})
            self.assertFalse(allow_b)

    def test_browser_op_tools_require_run_auth_on_tool_search_and_never_seed_from_history(self):
        from dv_agent.tool_registry import ToolRegistry, register_tool_search, seed_activated_tools
        from dv_agent.errors import AppError

        reg = ToolRegistry()
        reg.register(
            {
                "type": "function",
                "function": {"name": "browser_navigate", "description": "Navigate", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}}},
                "capabilities": {"access": "navigation", "deferred": True, "requiresRunBrowserAuth": True},
            },
            lambda args: args,
            deferred=True,
        )
        run = {"runId": "r-auth", "activatedTools": []}
        chat = {"traces": [{"name": "browser_navigate", "invocationStatus": "succeeded", "reportedError": False}]}
        # History must NOT auto-seed browser_navigate
        self.assertEqual(seed_activated_tools(run, chat, reg), [])

        auth_calls = []
        async def deny_host(method, payload, timeout=0):
            auth_calls.append((method, payload))
            if method == "browser.authorizeOperation":
                raise AppError("用户拒绝本轮浏览器操作授权", "BROWSER_OP_AUTH_DENIED")
            return {}

        register_tool_search(reg, None, run, deny_host)
        res = asyncio.run(reg.call("tool_search", {"names": ["browser_navigate"]}))
        self.assertEqual(res["activated"], [])
        self.assertIn("browser_navigate", res.get("unavailable", {}))
        self.assertEqual(auth_calls[0][0], "browser.authorizeOperation")
        self.assertEqual(auth_calls[0][1]["scope"], "navigate")

    def test_model_client_forwards_max_tokens_and_falls_back_on_400(self):
        from dv_agent.model import ModelClient

        seen_payloads = []

        class _FakeResp:
            def __init__(self, status_code, body, headers=None):
                self.status_code = status_code
                self.is_error = status_code >= 400
                self._body = body
                self.headers = headers or {"content-type": "application/json"}

            async def aread(self):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeClient:
            def __init__(self):
                self.calls = 0

            def stream(self, method, url, json=None, headers=None):
                seen_payloads.append(dict(json or {}))
                self.calls += 1
                if self.calls == 1:
                    return _FakeResp(400, b'{"error":{"message":"unsupported max_tokens"}}')
                return _FakeResp(200, b'{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}')

        async def _noop_delta(_):
            return None

        mc = ModelClient()
        mc.client = _FakeClient()
        cfg = {"baseURL": "https://example.com/v1", "model": "m1", "maxTokens": 2500}
        res = asyncio.run(mc.complete(cfg, "k", [{"role": "user", "content": "hi"}], [], _noop_delta))
        self.assertEqual(res["content"], "ok")
        self.assertEqual(seen_payloads[0].get("max_tokens"), 2500)
        self.assertNotIn("max_tokens", seen_payloads[1])

    def test_drop_slot_preserves_image_store_for_crop_and_workspace_exec_resolves_runtime_image_id(self):
        import base64
        from io import BytesIO
        from PIL import Image
        from dv_agent.media import RunMediaBuffer

        buf = RunMediaBuffer()
        raw_img = BytesIO()
        Image.new("RGBA", (20, 20), (10, 20, 30, 255)).save(raw_img, format="PNG")
        b64 = base64.b64encode(raw_img.getvalue()).decode("ascii")
        buf.image_store["shot-uuid-1"] = {
            "b64": b64,
            "mimeType": "image/png",
            "width": 20,
            "height": 20,
            "version": "shot-uuid-1:r1",
            "imageKind": "browser_screenshot",
            "purpose": "observation",
        }
        buf.transient_images["browser_screenshot:inspected:tab1"] = {
            "parts": [],
            "round": 1,
            "tool": "readImage",
            "is_new": False,
        }
        buf.slot_to_resource["browser_screenshot:inspected:tab1"] = "shot-uuid-1"

        buf.drop_slot("browser_screenshot:inspected:tab1")
        self.assertNotIn("browser_screenshot:inspected:tab1", buf.transient_images)
        self.assertIn("shot-uuid-1", buf.image_store)
        cropped = buf.crop_image("shot-uuid-1", x=0, y=0, width=10, height=10, label="c1", round_idx=2)
        self.assertTrue(cropped["imageId"].startswith("crop_"))

    def test_workspace_exec_resolves_media_id_and_does_not_mark_wrote_state(self):
        from dv_agent.media import RunMediaBuffer
        from dv_agent.tool_registry import ToolRegistry
        from dv_agent.workspace_tools import register_workspace_tools

        buf = RunMediaBuffer()
        buf.image_store["crop_abc123"] = {"b64": "AQID", "mimeType": "image/png", "width": 10, "height": 10}
        session = SimpleNamespace(media=buf, execution=None, context=None, checkpoint=lambda: asyncio.sleep(0))
        captured = {}

        async def fake_host(method, payload, timeout=0):
            captured[method] = payload
            if method == "workspace.exec":
                return {"ok": True, "exitCode": 0, "artifacts": [{"name": "tmp.png", "path": "x/tmp.png"}]}
            return {}

        reg = ToolRegistry()
        cfg = SimpleNamespace(skills=lambda: [], settings={})
        register_workspace_tools(reg, session, {"runId": "r-ws", "artifacts": []}, fake_host, cfg)
        asyncio.run(reg.call("workspace_exec", {
            "code": "print(1)",
            "inputs": [{"name": "c.png", "attachmentId": "crop_abc123"}],
        }))
        self.assertEqual(captured["workspace.exec"]["inputs"], [{"name": "c.png", "contentBase64": "AQID"}])

    def test_tab_quarantine_and_recovering_do_not_trip_circuit_breaker(self):
        from dv_agent.execution import ExecutionLedger

        run = {"runId": "r-q", "profileId": "p1", "tabId": "t1", "metrics": {}, "executionLimits": {}}
        ledger = ExecutionLedger(run, {"maxActiveMs": 0, "maxModelRequests": 0})
        for code in ("TAB_QUARANTINED", "TAB_RECOVERING") * 4:
            res = ledger.record_call_outcome(
                "browser_evaluate", {"function": "() => 1"}, True,
                error_code=code, run=run, scoped_browser=True,
            )
            self.assertFalse(res["tool_disabled"])
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run))
        self.assertIsNone(ledger.check_call_circuit("browser_evaluate", {"function": "() => 1"}, run=run, scope=ledger.browser_scope(run)))

    def test_browser_circuit_breaker_isolated_per_tab_scope_and_cleared_by_scope(self):
        from dv_agent.execution import ExecutionLedger

        run = {"runId": "r-sc", "profileId": "p1", "tabId": "tab-1", "metrics": {}, "executionLimits": {}}
        ledger = ExecutionLedger(run, {"maxActiveMs": 0, "maxModelRequests": 0})
        for idx in range(6):
            res = ledger.record_call_outcome(
                "browser_evaluate", {"function": f"() => {idx}"}, True,
                error_code="PLAYWRIGHT_MCP_EXECUTION_FAILED", run=run, scoped_browser=True,
            )
        self.assertTrue(res["tool_disabled"])
        self.assertTrue(ledger.is_tool_disabled("browser_evaluate", run))

        # Switching to a new tab does not inherit old tab's local circuit break
        run["tabId"] = "tab-2"
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run))
        self.assertIsNone(ledger.check_call_circuit("browser_evaluate", {"function": "() => 0"}, run=run, scope=ledger.browser_scope(run)))

        # Old tab remains disabled until explicitly cleared for that scope
        run["tabId"] = "tab-1"
        self.assertTrue(ledger.is_tool_disabled("browser_evaluate", run))
        ledger.clear_browser_scope()
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run))

    def test_compact_history_narrows_on_truncation_and_skips_same_failed_boundary(self):
        from dv_agent.compact import compact_history

        class TruncateOnceModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, config, key, messages, tools, delta):
                self.calls += 1
                if self.calls == 1:
                    raise AppError("输出截断", "MODEL_OUTPUT_TRUNCATED")
                return {"content": "缩小范围后摘要成功"}

        chat1 = {
            "messages": [
                {"role": "user", "content": "问题1"},
                {"role": "assistant", "content": "回答1"},
                {"role": "user", "content": "问题2"},
                {"role": "assistant", "content": "回答2"},
                {"role": "user", "content": "问题3"},
            ]
        }
        m1 = TruncateOnceModel()
        _, compacted = asyncio.run(
            compact_history(
                chat1,
                {"role": "system", "content": "sys"},
                m1,
                {"contextWindow": 8192},
                "k",
                auto_trigger=10,
                current_tokens=100,
            )
        )
        self.assertTrue(compacted)
        self.assertEqual(m1.calls, 2)
        self.assertEqual(chat1["compact"]["upto"], 2)

        class AlwaysFailModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, config, key, messages, tools, delta):
                self.calls += 1
                raise AppError("输出截断", "MODEL_OUTPUT_TRUNCATED")

        chat2 = {
            "messages": [
                {"role": "user", "content": "问题1"},
                {"role": "assistant", "content": "回答1"},
                {"role": "user", "content": "问题2"},
                {"role": "assistant", "content": "回答2"},
                {"role": "user", "content": "问题3"},
            ]
        }
        m2 = AlwaysFailModel()
        asyncio.run(
            compact_history(
                chat2, {"role": "system", "content": "sys"}, m2, {"contextWindow": 8192}, "k",
                auto_trigger=10, current_tokens=100,
            )
        )
        self.assertEqual(chat2["compact"]["upto"], 0)
        self.assertEqual(m2.calls, 2)
        self.assertIn("failedAttempt", chat2["compact"])
        self.assertEqual(chat2["compact"]["failedAttempt"]["errorCategory"], "MODEL_OUTPUT_TRUNCATED")
        self.assertTrue(chat2["compact"]["failedAttempt"]["fingerprint"])

        # Same boundary must not retry on the next turn
        _, changed3 = asyncio.run(
            compact_history(
                chat2, {"role": "system", "content": "sys"}, m2, {"contextWindow": 8192}, "k",
                auto_trigger=10, current_tokens=100,
            )
        )
        self.assertFalse(changed3)
        self.assertEqual(m2.calls, 2)

        # Advancing history produces a new split boundary, allowing re-evaluation
        chat2["messages"].extend([
            {"role": "assistant", "content": "回答3"},
            {"role": "user", "content": "问题4"},
        ])
        asyncio.run(
            compact_history(
                chat2, {"role": "system", "content": "sys"}, m2, {"contextWindow": 8192}, "k",
                auto_trigger=10, current_tokens=100,
            )
        )
        self.assertEqual(chat2["compact"]["upto"], 0)
        self.assertEqual(m2.calls, 4)

    def test_execution_facts_idempotent_and_untrusted_external_receipt_not_verified(self):
        from dv_agent.execution import (
            build_task_snapshot,
            clear_execution_fact_blockers,
            empty_notes,
            record_execution_fact,
        )

        run = {"runId": "r-facts", "userGoal": "分析并更新页面", "taskState": empty_notes(), "todos": []}
        eff = [{"type": "mutation", "status": "applied", "resourceId": "tab-1", "version": 2}]
        ext_result = {"ok": True, "receipt": {"verified": True}, "resultRef": "ref-1"}

        record_execution_fact(
            run,
            call_id="call-1",
            tool_name="browser_evaluate",
            result=ext_result,
            trace={"id": "call-1"},
            tool_effects=eff,
            failed=False,
            tool_cls="side_effect",
            tool_source="official_playwright_mcp",
            scope_key="browser_evaluate|p1|tab-1|0",
        )
        # Replay same call_id (idempotency)
        record_execution_fact(
            run,
            call_id="call-1",
            tool_name="browser_evaluate",
            result=ext_result,
            trace={"id": "call-1"},
            tool_effects=eff,
            failed=False,
            tool_cls="side_effect",
            tool_source="official_playwright_mcp",
            scope_key="browser_evaluate|p1|tab-1|0",
        )
        facts = run["executionFacts"]
        self.assertEqual(len(facts["appliedMutations"]), 1)
        self.assertEqual(facts["appliedMutations"][0]["trustLevel"], "unverified_external")
        self.assertFalse(facts["appliedMutations"][0]["verified"])
        self.assertEqual(run["taskState"]["completed"], [])

        # Record scoped blocker then clear only matching scope
        record_execution_fact(
            run,
            call_id="call-2",
            tool_name="browser_take_screenshot",
            failed=True,
            error_code="TAB_QUARANTINED",
            error_message="tab quarantined",
            tool_cls="readonly",
            tool_source="official_playwright_mcp",
            scope_key="browser_take_screenshot|p1|tab-1|0",
        )
        snap1 = build_task_snapshot(run)
        self.assertEqual(len(snap1["facts"]["activeBlockers"]), 1)
        clear_execution_fact_blockers(run, scope_key="browser_take_screenshot|p1|tab-1|0")
        snap2 = build_task_snapshot(run)
        self.assertEqual(len(snap2["facts"]["activeBlockers"]), 0)

    def test_task_snapshot_unifies_goal_todos_decisions_and_notes(self):
        from dv_agent.execution import build_task_snapshot, empty_notes, validate_notes

        notes = {
            **empty_notes(),
            "goal": "目标A",
            "currentStep": "笔记步骤",
            "decisions": [{"id": "d1", "choice": "方案X", "rationale": "更稳定"}],
            "openQuestions": [{"id": "q1", "question": "是否需要导出", "status": "open"}],
        }
        validated = validate_notes(notes, {"traces": []})
        self.assertEqual(len(validated["decisions"]), 1)
        run = {
            "runId": "r-snap",
            "userGoal": "原始需求",
            "taskState": validated,
            "todos": [
                {"id": "1", "title": "Todo步骤1", "status": "done"},
                {"id": "2", "title": "Todo步骤2", "status": "in_progress"},
            ],
        }
        snap = build_task_snapshot(run)
        self.assertEqual(snap["userGoal"], "原始需求")
        self.assertEqual(snap["currentStep"], "Todo步骤2")
        self.assertEqual(snap["todosSummary"]["done"], 1)
        self.assertEqual(snap["todosSummary"]["inProgress"], 1)

    def test_completion_submit_gate_and_single_nudge_incomplete_fallback(self):
        from dv_agent.execution import empty_notes, record_execution_fact
        from dv_agent.plan_control_tools import register_plan_control_tools
        from dv_agent.state_machine import PlanExecuteStateMachine
        from dv_agent.tool_registry import ToolRegistry

        class DummySession:
            def __init__(self, ctx):
                self.context = ctx
                self.execution = None

            async def checkpoint(self):
                pass

        run = {
            "runId": "r-comp",
            "mode": "craft",
            "taskState": empty_notes(),
            "todos": [],
            "taskRequirements": [{"id": "req1", "kind": "mutation", "description": "修改", "required": True, "status": "pending", "evidenceRefs": []}],
            "_requireCompletionSubmit": True,
        }
        chat = {"messages": [], "traces": [{"id": "c1", "runId": "r-comp", "invocationStatus": "succeeded"}]}
        reg = ToolRegistry()
        ctx = type("Ctx", (), {"run": run, "chat": chat, "tools": reg, "runtime": DummySession(None)})()
        session = DummySession(ctx)
        register_plan_control_tools(reg, session, run)
        submit_fn = reg.entries["completion_submit"][1]

        # Cannot submit completed when requirement is unfulfilled
        with self.assertRaises(AppError):
            asyncio.run(submit_fn({"status": "completed", "summary": "done", "references": ["c1"]}))

        # Submitting incomplete is always allowed and preserves state
        res = asyncio.run(submit_fn({"status": "incomplete", "summary": "等待确认", "remaining": ["req1"]}))
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(run["completionSubmission"]["status"], "incomplete")

        # Missing completion_submit nudges at most once, then allows exit as incomplete
        run2 = {"runId": "r-comp2", "mode": "craft", "taskState": empty_notes(), "todos": [], "_requireCompletionSubmit": True}
        allow1, reason1 = PlanExecuteStateMachine._craft_completion_gate(run2, {"content": "直接回答"})
        self.assertFalse(allow1)
        self.assertIn("completion_submit", reason1)
        allow2, _ = PlanExecuteStateMachine._craft_completion_gate(run2, {"content": "仍未提交"})
        self.assertTrue(allow2)

        # Recovered historical blocker does not permanently block completion
        run3 = {"runId": "r-comp3", "mode": "craft", "taskState": empty_notes(), "todos": []}
        reg3 = ToolRegistry()
        ctx3 = type("Ctx", (), {"run": run3, "chat": chat, "tools": reg3, "runtime": DummySession(None)})()
        register_plan_control_tools(reg3, DummySession(ctx3), run3)
        submit_fn3 = reg3.entries["completion_submit"][1]
        record_execution_fact(
            run3, call_id="c-err", tool_name="browser_take_screenshot",
            failed=True, error_code="TAB_QUARANTINED", error_message="err",
            scope_key="browser_take_screenshot|p1|tab-1|0",
        )
        run3["executionFacts"]["blockers"][0]["active"] = False
        res3 = asyncio.run(submit_fn3({"status": "completed", "summary": "纯分析完成"}))
        self.assertEqual(res3["status"], "completed")

    def test_blocker_recovery_attempts_once_then_lands_incomplete_without_infinite_spin(self):
        from dv_agent.runtime import TaskRuntime

        async def run_case():
            calls = []

            async def host(method, args, timeout=0):
                if method == "run.checkpoint":
                    return {"sequence": args["sequence"]}
                if method == "browser.run":
                    calls.append(args)
                    raise AppError("页签已隔离", "TAB_QUARANTINED")
                return None

            seen_recovery_prompt = []

            async def complete(config, key, messages, tools, delta, **kwargs):
                seen_recovery_prompt.append(any(
                    "[阻塞恢复引导]" in str(m.get("content", "")) for m in messages
                ))
                if not tools:
                    return {"role": "assistant", "content": "页签隔离无法继续，已保留状态。", "tool_calls": []}
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": f"shot_{len(calls) + 1}", "type": "function", "function": {"name": "browser_take_screenshot", "arguments": "{}"}}],
                }

            async def noop(*_, **__):
                pass

            cfg = SimpleNamespace(
                settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
                secret=lambda _k: asyncio.sleep(0, result=""),
            )
            rt = TaskRuntime(
                cfg,
                SimpleNamespace(complete=complete),
                SimpleNamespace(tools=lambda: []),
                host,
                noop,
                noop,
                [{"type": "function", "function": {"name": "browser_take_screenshot"}}],
                {},
            )
            await rt.start({
                "run": {"runId": "r-blk-rec", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-blk", "modelId": "m1"},
                "chat": {"id": "c-blk", "messages": [{"role": "user", "content": "截图核实"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
                "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
                "config": {"skills": [], "mcp": []},
            })
            session = rt.runs["r-blk-rec"]
            await session.task
            self.assertEqual(session.running["executionOutcome"], "incomplete")
            self.assertEqual(session.running["loopPhase"], "finishing")
            self.assertTrue(any(seen_recovery_prompt))
            self.assertLessEqual(len(calls), 2)

        asyncio.run(run_case())

    def test_pure_research_readonly_task_completes_without_forced_mutation(self):
        from dv_agent.runtime import TaskRuntime

        async def run_case():
            async def host(method, args, timeout=0):
                if method == "run.checkpoint":
                    return {"sequence": args["sequence"]}
                if method == "browser.run":
                    return {"tabId": "t1", "url": "https://example.com", "text": "研究资料正文"}
                return None

            turn_idx = 0

            async def complete(config, key, messages, tools, delta, **kwargs):
                nonlocal turn_idx
                turn_idx += 1
                if turn_idx <= 3:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": f"rd_{turn_idx}", "type": "function", "function": {"name": "browser_snapshot", "arguments": json.dumps({"q": turn_idx})}}],
                    }
                if turn_idx == 4:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "comp_ro", "type": "function", "function": {"name": "completion_submit", "arguments": json.dumps({"status": "completed", "summary": "纯研究分析完成"})}}],
                    }
                return {"role": "assistant", "content": "纯研究分析完成", "tool_calls": []}

            async def noop(*_, **__):
                pass

            cfg = SimpleNamespace(
                settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
                secret=lambda _k: asyncio.sleep(0, result=""),
            )
            rt = TaskRuntime(
                cfg,
                SimpleNamespace(complete=complete),
                SimpleNamespace(tools=lambda: []),
                host,
                noop,
                noop,
                [{"type": "function", "function": {"name": "browser_snapshot"}}],
                {},
            )
            await rt.start({
                "run": {"runId": "r-ro-ok", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-ro", "modelId": "m1"},
                "chat": {"id": "c-ro", "messages": [{"role": "user", "content": "分析当前页面结构"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
                "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
                "config": {"skills": [], "mcp": []},
            })
            session = rt.runs["r-ro-ok"]
            await session.task
            self.assertEqual(
                session.running["executionOutcome"],
                "completed",
                json.dumps({k: session.running.get(k) for k in ("status", "outcomeReason", "error", "completionSubmission", "executionFacts")}, ensure_ascii=False),
            )
            self.assertEqual(session.running["status"], "succeeded")

        asyncio.run(run_case())

    def test_circuit_breaker_blockers_prevent_false_success(self):
        from dv_agent.runtime import TaskRuntime

        async def run_case():
            async def host(method, args, timeout=0):
                if method == "run.checkpoint":
                    return {"sequence": args["sequence"]}
                if method == "browser.run":
                    raise AppError("点击失败", "PLAYWRIGHT_MCP_EXECUTION_FAILED")
                return None

            turn = 0

            async def complete(config, key, messages, tools, delta, **kwargs):
                nonlocal turn
                turn += 1
                if turn <= 4:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": f"clk_{turn}", "type": "function", "function": {"name": "browser_click", "arguments": json.dumps({"target": "e1"})}}],
                    }
                if turn == 5:
                    # 5th identical call hits 4x circuit breaker (TOOL_CIRCUIT_OPEN)
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "clk_5", "type": "function", "function": {"name": "browser_click", "arguments": json.dumps({"target": "e1"})}}],
                    }
                return {"role": "assistant", "content": "点击按钮连续失败，已停止。", "tool_calls": []}

            async def noop(*_, **__):
                pass

            cfg = SimpleNamespace(
                settings={"models": [{"id": "m1", "model": "m1", "maxContextTokens": 32000}], "skills": [], "mcp": [], "executionLimits": {}},
                secret=lambda _k: asyncio.sleep(0, result=""),
            )
            rt = TaskRuntime(
                cfg,
                SimpleNamespace(complete=complete),
                SimpleNamespace(tools=lambda: []),
                host,
                noop,
                noop,
                [{"type": "function", "function": {"name": "browser_click"}}],
                {},
            )
            await rt.start({
                "run": {"runId": "r-cb-no-fake-ok", "kind": "agent", "mode": "craft", "tabId": "t1", "chatId": "c-cb", "modelId": "m1"},
                "chat": {"id": "c-cb", "messages": [{"role": "user", "content": "点击提交"}], "traces": [], "context": {"tokens": 0, "limit": 32000}},
                "model": {"id": "m1", "model": "m1", "maxContextTokens": 32000},
                "config": {"skills": [], "mcp": []},
            })
            session = rt.runs["r-cb-no-fake-ok"]
            await session.task
            self.assertEqual(session.running["executionOutcome"], "incomplete")
            self.assertNotEqual(session.running["status"], "succeeded")
            blockers = (session.running.get("executionFacts") or {}).get("blockers") or []
            self.assertTrue(any(b.get("code") == "TOOL_CIRCUIT_OPEN" and b.get("active") for b in blockers))

        asyncio.run(run_case())

    def test_soft_land_reason_excludes_model_prompt_directives(self):
        from dv_agent.execution import ExecutionLedger, soft_land_model_instruction
        from dv_agent.react_context import ContextService
        from dv_agent.tool_registry import ToolRegistry

        run = {"runId": "r-sl-clean", "mode": "craft", "metrics": {}, "executionLimits": {}}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 4}})
        run["metrics"]["modelRequests"] = 3
        reason, code = ledger.soft_land_info()
        self.assertEqual(code, "budget_requests")
        self.assertIn("执行轮数即将达到上限", reason)
        self.assertNotIn("请基于已有结果", reason)
        self.assertNotIn("请立即完成", reason)

        model_prompt = soft_land_model_instruction(code, reason)
        self.assertIn("请基于已有结果", model_prompt)

        async def check_ctx():
            ctx_svc = ContextService()
            chat = {"id": "c-sl", "messages": [{"role": "user", "content": "go"}], "traces": [], "context": {"tokens": 0, "limit": 32000}}
            async def noop(*_, **__):
                pass
            rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=noop)
            ctx = SimpleNamespace(model={"id": "m1", "contextWindow": 32000}, key="", tools=ToolRegistry())
            media = SimpleNamespace(build_visual_context_message=lambda: None, prune_stale_images=lambda **_: None)
            step = await ctx_svc.prepare_step(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=None, media=media,
                system={"role": "system", "content": "sys"}, workflow=None,
                final_reply=True, soft_land_reason=reason, soft_land_code=code,
                total_tool_rounds=1, tool_counts={}, node_prompt="", tool_filter=None, pending_feedback=None,
            )
            self.assertTrue(any("请基于已有结果" in str(m.get("content")) for m in step.model_messages))

        asyncio.run(check_ctx())

    def test_explicit_tab_id_isolates_browser_scope_and_generation_bumps(self):
        from dv_agent.execution import ExecutionLedger

        run = {"runId": "r-tab-iso", "profileId": "p1", "tabId": "tab-a", "metrics": {}, "executionLimits": {}}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}})
        for idx in range(6):
            res = ledger.record_call_outcome(
                "browser_evaluate",
                {"tabId": "tab-b", "function": f"() => {idx}"},
                True,
                error_code="PLAYWRIGHT_MCP_EXECUTION_FAILED",
                run=run,
                scoped_browser=True,
                tab_id="tab-b",
            )
        self.assertTrue(res["tool_disabled"])
        self.assertTrue(ledger.is_tool_disabled("browser_evaluate", run, tab_id="tab-b"))
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run, tab_id="tab-a"))
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run))

        old_scope = ledger.bump_tab_generation(run, tab_id="tab-b")
        self.assertEqual(old_scope, "p1:tab-b:0")
        self.assertEqual(ledger.browser_scope(run, tab_id="tab-b"), "p1:tab-b:1")
        self.assertFalse(ledger.is_tool_disabled("browser_evaluate", run, tab_id="tab-b"))

    def test_visual_compare_records_selector_capture_scope_without_false_ratio_hint(self):
        import base64
        import struct
        import zlib
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.tool_registry import ToolRegistry

        def make_png(w: int, h: int, rgba=(20, 40, 80, 255)) -> bytes:
            raw = b"".join(b"\x00" + bytes(rgba) * w for _ in range(h))
            def chunk(kind: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

        ref_b64 = base64.b64encode(make_png(40, 20)).decode("ascii")
        cur_b64 = base64.b64encode(make_png(20, 40)).decode("ascii")  # intentionally mismatched ratio

        async def host(method, args, **kwargs):
            if method == "browser.run":
                self.assertEqual(args["name"], "browser_take_screenshot")
                self.assertEqual(args["args"].get("target"), ".canvas-root")
                return {
                    "tabId": "tab-1",
                    "result": {
                        "tabId": "tab-1",
                        "url": "https://designer.local/page",
                        "pageRevision": 1,
                        "attachmentId": "att-shot-1",
                        "content": [{"type": "image", "mimeType": "image/png", "data": cur_b64}],
                    },
                }
            return {}

        async def noop(*_, **__):
            pass

        run = {"runId": "r-vc-sel", "tabId": "tab-1", "profileId": "p1"}
        session = SimpleNamespace(
            active_tool_call_id="call-vc-1",
            visual_compares={},
            image_store={"ref-1": {"b64": ref_b64, "version": "ref-1:r0", "purpose": "reference", "tool": "direct_attachment"}},
            media=None,
            checkpoint=noop,
        )
        reg = ToolRegistry()
        register_browser_tools(reg, session, run, host, [])
        compare_fn = reg.entries["browser_visual_compare"][1]
        out = asyncio.run(compare_fn({"referenceId": "ref-1", "selector": ".canvas-root", "targetKind": "canvas"}))
        self.assertEqual(out["status"], "compared")
        self.assertEqual(out["captureScope"], "selector:.canvas-root")
        self.assertNotIn("hint", out)

    def test_compaction_cooldown_prevents_repeated_truncation_loops_within_same_turn(self):
        from dv_agent.compact import compact_history

        class AlwaysTruncateModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, config, key, messages, tools, delta):
                self.calls += 1
                raise AppError("输出截断", "MODEL_OUTPUT_TRUNCATED")

        chat = {
            "messages": [
                {"role": "user", "content": "实现 Figma 模块"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "a" * 300},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "t", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c2", "content": "b" * 300},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c3", "function": {"name": "t", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c3", "content": "c" * 300},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c4", "function": {"name": "t", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c4", "content": "d" * 300},
            ]
        }
        m = AlwaysTruncateModel()
        asyncio.run(
            compact_history(
                chat, {"role": "system", "content": "sys"}, m, {"contextWindow": 131072}, "k",
                auto_trigger=10, current_tokens=50000,
            )
        )
        first_calls = m.calls
        self.assertGreaterEqual(first_calls, 1)
        self.assertEqual(chat["compact"]["failedAttempt"]["consecutiveFailures"], 1)

        # Advancing by 1 tool batch within the SAME user turn must respect cooldown (zero extra compaction calls)
        chat["messages"].extend([
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c5", "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c5", "content": "e" * 300},
        ])
        asyncio.run(
            compact_history(
                chat, {"role": "system", "content": "sys"}, m, {"contextWindow": 131072}, "k",
                auto_trigger=10, current_tokens=52000,
            )
        )
        self.assertEqual(m.calls, first_calls)

        # Adding a new user turn lifts cooldown immediately
        chat["messages"].append({"role": "user", "content": "继续"})
        asyncio.run(
            compact_history(
                chat, {"role": "system", "content": "sys"}, m, {"contextWindow": 131072}, "k",
                auto_trigger=10, current_tokens=53000,
            )
        )
        self.assertGreater(m.calls, first_calls)

    def test_append_only_below_80_and_95_deterministic_hard_fallback_and_stable_prefix(self):
        from dv_agent.compact import compact_history
        from dv_agent.execution import ExecutionLedger
        from dv_agent.media import RunMediaBuffer
        from dv_agent.react_context import ContextService

        # 1. Below 80% (78% of input_budget): pure Append-only, zero history mutation, zero compaction
        async def check_append_only_and_prefix():
            msgs = [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "mcp_figma_read", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"resultRef": "ref-1", "preview": "x" * 3000})},
                {"role": "user", "content": "turn 2"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c2", "content": '{"ok": true}'},
            ]
            original_snap = copy.deepcopy(msgs)
            chat = {"id": "c-ao-prefix", "messages": msgs, "traces": [], "context": {"tokens": 0, "limit": 131072, "compacted": False}}
            run = {"runId": "r-ao-prefix", "tabId": "t1", "mode": "craft", "graphNode": "craft_node", "metrics": {"modelRequests": 1}, "activatedTools": ["ext_b", "ext_a"]}

            async def noop(*_, **__):
                pass

            reg = ToolRegistry()
            async def dummy(_):
                return {}
            reg.register({"type": "function", "function": {"name": "core_1", "description": "c1", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=False)
            reg.register({"type": "function", "function": {"name": "ext_a", "description": "ea", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=True)
            reg.register({"type": "function", "function": {"name": "core_2", "description": "c2", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=False)
            reg.register({"type": "function", "function": {"name": "ext_b", "description": "eb", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=True)
            reg.register({"type": "function", "function": {"name": "ext_unactivated", "description": "eu", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=True)
            reg.register({"type": "function", "function": {"name": "tool_search", "description": "search", "parameters": {"type": "object", "properties": {}}}}, dummy, deferred=False)

            rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}), checkpoint=noop, event=noop)
            ctx = RunContext(run, chat, {"model": "m1", "contextWindow": 131072}, "", reg, rt)
            ctx.tab_context = [{"id": "t1", "url": "https://example.test", "revision": 7}]
            ledger = ExecutionLedger(run, {})
            budget = resolve_context_budget(ctx.model)
            ledger.update_token_anchor(int(budget["input_budget"] * 0.78), len(msgs) + 1)

            compact_called = False
            class GuardModel:
                async def complete(self, *_, **__):
                    nonlocal compact_called
                    compact_called = True
                    return {"content": "should not compact"}

            step = await ContextService().prepare_step(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
                summary_model=GuardModel(), media=RunMediaBuffer(),
                system={"role": "system", "content": "sys"}, workflow=None,
                final_reply=False, soft_land_reason=None, total_tool_rounds=1,
                tool_counts={}, node_prompt="node", tool_filter=None, pending_feedback=None,
            )
            self.assertFalse(compact_called)
            self.assertEqual(chat["messages"], original_snap)
            tool_names = [t["function"]["name"] for t in step.tools]
            self.assertEqual(tool_names, ["core_1", "core_2", "tool_search", "ext_b", "ext_a"])
            self.assertEqual(step.model_messages[0]["role"], "system")
            self.assertEqual(step.model_messages[1 : 1 + len(original_snap)], original_snap)
            trailing_texts = "\n".join(str(m.get("content") or "") for m in step.model_messages[1 + len(original_snap) :])
            self.assertIn("当前浏览器标签页状态", trailing_texts)

        asyncio.run(check_append_only_and_prefix())

        # 2. At >= 80%, auto-compact retains 2-4 complete interaction units and packs early rounds into 1 summary message
        class GoodModel:
            async def complete(self, cfg, key, messages, tools, delta):
                return {"content": "## 当前目标与已确认约束\n保留 2-4 单元摘要"}

        chat_80 = {"messages": [{"role": "user", "content": "goal"}]}
        for i in range(7):
            chat_80["messages"].extend([
                {"role": "assistant", "content": "", "tool_calls": [{"id": f"u{i}", "function": {"name": "fetch", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": f"u{i}", "content": json.dumps({"resultRef": f"r{i}", "data": "x" * 2000})},
            ])
        assembled_80, changed_80 = asyncio.run(
            compact_history(
                chat_80, {"role": "system", "content": "sys"}, GoodModel(), {"contextWindow": 131072}, "k",
                auto_trigger=100, current_tokens=90000,
            )
        )
        self.assertTrue(changed_80)
        self.assertIn("[用户要求与已确认问答", assembled_80[0]["content"])
        self.assertIn("[历史对话摘要]", assembled_80[0]["content"])
        self.assertEqual(len(assembled_80) - 1, 8)

        # 3. At >= 95% hard fallback when LLM summarization fails, deterministic mechanical summary rescues the run
        class FailingModel:
            async def complete(self, cfg, key, messages, tools, delta):
                raise AppError("输出截断", "MODEL_OUTPUT_TRUNCATED")

        chat_95 = {"messages": [{"role": "user", "content": "实现 RISE 模块"}]}
        for i in range(6):
            chat_95["messages"].extend([
                {"role": "assistant", "content": "", "tool_calls": [{"id": f"f{i}", "function": {"name": "figma_read", "arguments": json.dumps({"nodeId": f"25:{i}"})}}]},
                {"role": "tool", "tool_call_id": f"f{i}", "content": json.dumps({"resultRef": f"ref-f{i}", "data": "y" * 2500})},
            ])
        budget_small = resolve_context_budget({"contextWindow": 8192})
        assembled_95, changed_95 = asyncio.run(
            compact_history(
                chat_95, {"role": "system", "content": "sys"}, FailingModel(), {"contextWindow": 8192}, "k",
                auto_trigger=budget_small["auto_compact_trigger"],
                current_tokens=budget_small["hard_fallback_trigger"] + 100,
            )
        )
        self.assertTrue(changed_95)
        self.assertEqual(chat_95["compact"].get("fallback"), "deterministic")
        self.assertIn("[确定性操作历史摘要", assembled_95[0]["content"])
        self.assertIn("ref-f0", assembled_95[0]["content"])
        self.assertIn("实现 RISE 模块", assembled_95[0]["content"])

    def test_visual_context_labels_include_resource_id_and_dedup_file_reads(self):
        import tempfile
        from pathlib import Path
        from dv_agent.media import RunMediaBuffer

        buf = RunMediaBuffer()
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "designer-before.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            shot = {
                "tabId": "tab-1",
                "attachmentId": "att-56a3f409",
                "path": str(img_path),
                "content": [{"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgoAAAANSUhEUg=="}],
            }
            cleaned = buf.ingest_tool_result("browser_take_screenshot", "call_shot", shot, round_idx=1)
            self.assertTrue(cleaned.get("visualContextLoaded"))
            self.assertIn("att-56a3f409", str(cleaned.get("note") or ""))

            visual_msg = buf.build_visual_context_message()
            texts = [p["text"] for p in visual_msg["content"] if p.get("type") == "text"]
            self.assertTrue(any("引用 ID: att-56a3f409" in t for t in texts))

            # Reading the exact same unchanged local file path reuses the cached imageId without host roundtrip
            cached = buf.resolve_file_for_read(str(img_path))
            self.assertIsNotNone(cached)
            self.assertEqual(cached["imageId"], "att-56a3f409")

    def test_skill_read_single_file_deduplication(self):
        import tempfile
        from pathlib import Path
        from dv_agent.workspace_tools import register_workspace_tools

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "SKILL.md").write_text("# Skill", encoding="utf-8")
            (root / "references").mkdir()
            (root / "references" / "layout.md").write_text("# Layout Guide\nDetails here.", encoding="utf-8")

            chat = {"id": "c-skill", "messages": [], "traces": []}
            run = {"runId": "r-skill", "metrics": {"toolCalls": 0}}
            config = SimpleNamespace(settings={"skills": [{"id": "s1", "name": "skill-dv", "enabled": True, "directory": str(root)}]})
            session = SimpleNamespace(context=SimpleNamespace(chat=chat, active_tool_filter=None))

            async def noop_host(*_, **__):
                return {}

            reg = ToolRegistry()
            register_workspace_tools(reg, session, run, noop_host, config)
            skill_fn = reg.entries["skill_read"][1]

            first = asyncio.run(skill_fn({"id": "s1", "file": "references/layout.md"}))
            self.assertIn("Layout Guide", first)
            chat["messages"].extend([
                {"role": "assistant", "content": "", "tool_calls": [{"id": "sk1", "function": {"name": "skill_read", "arguments": json.dumps({"id": "s1", "file": "references/layout.md"})}}]},
                {"role": "tool", "tool_call_id": "sk1", "content": json.dumps(first, ensure_ascii=False)},
            ])

            second = asyncio.run(skill_fn({"id": "s1", "file": "references/layout.md"}))
            self.assertIsInstance(second, dict)
            self.assertTrue(second.get("deduplicated"))

    def test_read_only_pacing_escalates_three_levels(self):
        from dv_agent.execution import ExecutionLedger
        from dv_agent.media import RunMediaBuffer
        from dv_agent.react_context import ContextService

        async def run_check():
            chat = {"id": "c-p3", "messages": [{"role": "user", "content": "build"}]}
            run = {"runId": "r-p3", "tabId": "t1", "mode": "craft", "graphNode": "craft_node", "metrics": {"modelRequests": 16}}

            async def noop(*_, **__):
                pass

            rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": [], "executionLimits": {}}), checkpoint=noop, event=noop)
            ctx = RunContext(run, chat, {"model": "m1", "contextWindow": 131072}, "", ToolRegistry(), rt)
            ledger = ExecutionLedger(run, {})
            for _ in range(16):
                ledger.record_batch_progress(progress_kind="new_evidence")
            ledger.read_only_pacing_level = 1

            svc = ContextService()
            step16 = await svc.prepare_step(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
                summary_model=SimpleNamespace(), media=RunMediaBuffer(),
                system={"role": "system", "content": "sys"}, workflow=None,
                final_reply=False, soft_land_reason=None, total_tool_rounds=16,
                tool_counts={"readImage": 9, "skill_read": 6}, node_prompt="", tool_filter=None, pending_feedback=None,
            )
            self.assertEqual(ledger.read_only_pacing_level, 2)
            self.assertTrue(any("readImage×9" in str(m.get("content", "")) for m in step16.model_messages))

            for _ in range(12):
                ledger.record_batch_progress(progress_kind="new_evidence")
            step28 = await svc.prepare_step(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
                summary_model=SimpleNamespace(), media=RunMediaBuffer(),
                system={"role": "system", "content": "sys"}, workflow=None,
                final_reply=False, soft_land_reason=None, total_tool_rounds=28,
                tool_counts={"readImage": 14}, node_prompt="", tool_filter=None, pending_feedback=None,
            )
            self.assertEqual(ledger.read_only_pacing_level, 3)
            self.assertTrue(any("高优先级" in str(m.get("content", "")) for m in step28.model_messages))

        asyncio.run(run_check())

    def test_browser_evaluate_preresolves_image_ref_files(self):
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.media import RunMediaBuffer

        buf = RunMediaBuffer()
        buf.image_store["ref-badge-1"] = {
            "id": "ref-badge-1",
            "b64": "iVBORw0KGgo=",
            "mimeType": "image/png",
            "name": "medal1.png",
            "version": "ref-badge-1:r1",
        }
        captured = {}

        async def host(method, args, **kwargs):
            if method == "browser.run":
                captured["args"] = args["args"]
                return {"tabId": "tab-1", "result": {"ok": True}}
            return {}

        run = {"runId": "r-eval-files", "tabId": "tab-1"}
        session = SimpleNamespace(media=buf, image_store=buf.image_store, context=None, visual_compares={})
        reg = ToolRegistry()
        eval_def = {
            "type": "function",
            "function": {
                "name": "browser_evaluate",
                "description": "eval",
                "parameters": {"type": "object", "properties": {"function": {"type": "string"}, "files": {"type": "array"}}},
            },
            "mcpSource": "official_playwright_mcp",
        }
        register_browser_tools(reg, session, run, host, [eval_def])
        fn = reg.entries["browser_evaluate"][1]
        asyncio.run(fn({
            "function": "async (files) => files.badge.name",
            "files": [{"key": "badge", "source": {"type": "imageRef", "id": "ref-badge-1"}}],
        }))
        dispatched_files = captured["args"]["files"]
        self.assertEqual(len(dispatched_files), 1)
        self.assertEqual(dispatched_files[0]["key"], "badge")
        self.assertEqual(dispatched_files[0]["filename"], "medal1.png")
        self.assertEqual(dispatched_files[0]["mimeType"], "image/png")
        self.assertEqual(dispatched_files[0]["dataBase64"], "iVBORw0KGgo=")


if __name__ == "__main__":
    unittest.main()
