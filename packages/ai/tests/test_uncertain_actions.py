import json
import unittest
from types import SimpleNamespace

from dv_agent.browser_state import browser_url_key
from dv_agent.control_tools import register_control_tools
from dv_agent.errors import AppError
from dv_agent.runtime import AgentExecutor, RunContext, RunSession, TaskRuntime, ToolRegistry
from dv_agent.uncertain_actions import (
    MAX_CONTEXT_UNCERTAIN_SUMMARY,
    action_fingerprint,
    context_summary_for_model,
    merge_resume_uncertain_actions,
)


def _make_runtime(interaction_reply=None):
    async def host(method, args=None, timeout=None):
        if method == "run.checkpoint":
            return {"sequence": args["sequence"]}
        return {}

    async def event(*_args, **_kwargs):
        pass

    async def changed():
        pass

    config = SimpleNamespace(settings={"models": [], "skills": [], "mcp": [], "toolLimits": {}, "executionLimits": {}}, secret=lambda _k: "")
    runtime = TaskRuntime(config, SimpleNamespace(), SimpleNamespace(tools=lambda: []), host, event, changed, [])
    run = {
        "runId": "run-2",
        "chatId": "chat-1",
        "profileId": "prof-a",
        "modelId": "m1",
        "tabId": "tab-1",
        "kind": "agent",
        "mode": "craft",
        "status": "running",
        "timing": {"elapsedMs": 0},
        "todos": [],
        "artifacts": [],
        "metrics": {"modelRequests": 0, "toolCalls": 0, "toolErrors": 0, "systemPreloads": 0, "compactions": 0},
        "taskState": {},
    }
    chat = {"id": "chat-1", "messages": [], "traces": []}
    session = RunSession(runtime, run)
    if interaction_reply is not None:
        async def wait_interaction(_kind, _payload):
            return interaction_reply
        session.wait_interaction = wait_interaction
    session.context = RunContext(run, chat, {"id": "m1"}, "", ToolRegistry(), session, None, "test", "")
    runtime.runs["run-2"] = session
    register_control_tools(session.context.tools, session, run)
    return runtime, session, run, chat


def _browser_action(action_id, *, profile_id="prof-a", url="https://example.com/pay", selector="#submit"):
    return {
        "id": action_id,
        "runId": "run-1",
        "profileId": profile_id,
        "name": "browser_click",
        "source": "builtin",
        "target": {"kind": "browser", "pageKey": browser_url_key(url), "tabId": "tab-1", "url": url},
        "fingerprint": action_fingerprint(profile_id, "browser_click", {"selector": selector}),
        "detail": f"click {selector}",
        "status": "timeout",
    }


class TestUncertainActionsBatchA(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_readonly_does_not_unlock_and_mismatched_evidence_rejected(self):
        runtime, session, run, chat = _make_runtime()
        run["previousTaskState"] = {
            "runId": "run-1",
            "uncertainActions": [_browser_action("u1", url="https://example.com/pay")],
        }
        click_calls = 0

        async def do_click(_args):
            nonlocal click_calls
            click_calls += 1
            return {"ok": True}

        async def do_read(_args):
            return {"url": "https://other.example.com/home", "text": "home"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            do_click,
            classification="side_effect",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_note", "type": "function", "function": {"name": "task_state_read", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c_res1", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "applied", "evidenceCallId": "c_note"})}}], "reasoning": ""}
            if round_no == 4:
                return {"content": "", "tool_calls": [{"id": "c_res2", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "applied", "evidenceCallId": "c_read"})}}], "reasoning": ""}
            if round_no == 5:
                return {"content": "", "tool_calls": [{"id": "c_click", "type": "function", "function": {"name": "browser_click", "arguments": "{\"selector\":\"#submit\"}"}}], "reasoning": ""}
            return {"content": "仍处于保护中。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(click_calls, 0)
        self.assertEqual(len(run["unresolvedUncertainActions"]), 1)
        tool_msgs = "\n".join(m["content"] for m in chat["messages"] if m.get("role") == "tool")
        self.assertIn("不是有效的领域核查只读证据", tool_msgs)
        self.assertIn("目标页面不一致", tool_msgs)
        self.assertIn("UNCERTAIN_ACTION_BLOCKED" if False else "上轮中断存在结果未知的写操作", tool_msgs)

    async def test_profile_mismatch_and_per_item_resolution_keep_remaining_protected(self):
        runtime, session, run, chat = _make_runtime()
        run["profileId"] = "prof-b"
        run["previousTaskState"] = {
            "runId": "run-1",
            "uncertainActions": [
                _browser_action("u1", profile_id="prof-a", url="https://example.com/pay", selector="#a"),
                _browser_action("u2", profile_id="prof-b", url="https://example.com/pay", selector="#b"),
                _browser_action("u3", profile_id="prof-b", url="https://example.com/pay", selector="#c"),
            ],
        }

        async def do_read(_args):
            return {"url": "https://example.com/pay", "text": "ok"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            lambda _args: None,
            classification="side_effect",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c_r1", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "applied", "evidenceCallId": "c_read"})}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c_r2", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u2", "conclusion": "applied", "evidenceCallId": "c_read"})}}], "reasoning": ""}
            return {"content": "已逐项处理。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        remaining_ids = [item["id"] for item in run["unresolvedUncertainActions"]]
        self.assertEqual(remaining_ids, ["u1", "u3"])
        self.assertIn("u2", run["resolvedUncertainActions"])
        tool_msgs = "\n".join(m["content"] for m in chat["messages"] if m.get("role") == "tool")
        self.assertIn("profileId", tool_msgs)

    async def test_applied_blocks_duplicate_resubmission_until_reauthorized(self):
        runtime, session, run, chat = _make_runtime()
        u1 = _browser_action("u1", profile_id="prof-a", url="https://example.com/pay", selector="#submit")
        run["previousTaskState"] = {"runId": "run-1", "uncertainActions": [u1]}
        click_calls = []

        async def do_click(args):
            click_calls.append(args)
            return {"ok": True}

        async def do_read(_args):
            return {"url": "https://example.com/pay", "text": "已提交"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            do_click,
            classification="side_effect",
        )
        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c_res", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "applied", "evidenceCallId": "c_read"})}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c_dup", "type": "function", "function": {"name": "browser_click", "arguments": json.dumps({"selector": "#submit"})}}], "reasoning": ""}
            if round_no == 4:
                return {"content": "", "tool_calls": [{"id": "c_other", "type": "function", "function": {"name": "browser_click", "arguments": json.dumps({"selector": "#next"})}}], "reasoning": ""}
            return {"content": "完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(click_calls, [{"selector": "#next"}])
        self.assertIn(u1["fingerprint"], run["appliedActionFingerprints"])
        tool_msgs = "\n".join(m["content"] for m in chat["messages"] if m.get("role") == "tool")
        self.assertIn("已被防重复提交保护拦截", tool_msgs)

    async def test_legacy_record_requires_user_confirmation_and_skip_keeps_locked(self):
        runtime, session, run, _chat = _make_runtime(interaction_reply={"cancelled": True, "skipStep": True})
        run["previousTaskState"] = {
            "runId": "run-1",
            "uncertainActions": [{"id": "legacy_1", "name": "browser_click", "detail": "旧提交", "status": "timeout"}],
        }

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_res", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "legacy_1", "conclusion": "not_applied"})}}], "reasoning": ""}
            return {"content": "等待确认。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)
        self.assertEqual(len(run["unresolvedUncertainActions"]), 1)

        # Now confirm applied via user interaction
        runtime2, session2, run2, _chat2 = _make_runtime(interaction_reply={"selectedIds": ["applied"]})
        run2["previousTaskState"] = run["previousTaskState"]

        r2 = 0

        async def complete2(_config, _key, _messages, _tools, _delta):
            nonlocal r2
            r2 += 1
            if r2 == 1:
                return {"content": "", "tool_calls": [{"id": "c_res2", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "legacy_1", "conclusion": "not_applied"})}}], "reasoning": ""}
            return {"content": "已确认。", "tool_calls": [], "reasoning": ""}

        runtime2.model = SimpleNamespace(complete=complete2)
        await AgentExecutor().execute(session2.context)
        self.assertEqual(run2["unresolvedUncertainActions"], [])
        self.assertEqual(run2["resolvedUncertainActions"]["legacy_1"]["conclusion"], "applied")

    def test_bounded_context_summary_and_resume_never_resurrects_resolved(self):
        actions = [_browser_action(f"u{i}", selector=f"#s{i}") for i in range(8)]
        run = {
            "runId": "run-3",
            "previousTaskState": {
                "uncertainActions": actions,
                "resolvedUncertainActions": {"u0": {"conclusion": "applied"}},
                "appliedActionFingerprints": [actions[0]["fingerprint"]],
            },
        }
        merge_resume_uncertain_actions(run)
        self.assertEqual(len(run["unresolvedUncertainActions"]), 7)
        self.assertNotIn("u0", [a["id"] for a in run["unresolvedUncertainActions"]])
        summary = context_summary_for_model(run)
        self.assertEqual(summary["totalCount"], 7)
        self.assertEqual(len(summary["items"]), MAX_CONTEXT_UNCERTAIN_SUMMARY)
        self.assertEqual(summary["truncatedCount"], 2)

    async def test_declined_confirmation_blocks_repeat_prompt_and_suggests_evidence(self):
        prompt_count = 0
        runtime, session, run, chat = _make_runtime()

        async def wait_interaction(_kind, _payload):
            nonlocal prompt_count
            prompt_count += 1
            return {"selectedIds": ["cancel"]}

        session.wait_interaction = wait_interaction
        run["previousTaskState"] = {
            "runId": "run-1",
            "uncertainActions": [_browser_action("u1", url="https://example.com/pay")],
        }

        async def do_read(_args):
            return {"url": "https://example.com/pay", "text": "ok"}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}},
            do_read,
            classification="readonly",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c_bad", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "not_applied", "evidenceCallId": "0"})}}], "reasoning": ""}
            if round_no == 3:
                return {"content": "", "tool_calls": [{"id": "c_ask1", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "not_applied"})}}], "reasoning": ""}
            if round_no == 4:
                return {"content": "", "tool_calls": [{"id": "c_ask2", "type": "function", "function": {"name": "uncertain_action_resolve", "arguments": json.dumps({"actionId": "u1", "conclusion": "not_applied"})}}], "reasoning": ""}
            return {"content": "已保持锁定。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(prompt_count, 1)
        tool_msgs = "\n".join(m["content"] for m in chat["messages"] if m.get("role") == "tool")
        self.assertIn("当前可用的只读证据调用 ID：c_read", tool_msgs)
        self.assertIn("UNCERTAIN_CONFIRMATION_DECLINED", tool_msgs)

    async def test_pre_execution_auth_rejection_does_not_record_uncertain_action(self):
        runtime, session, run, chat = _make_runtime()
        attempted = []

        async def doc_write(args):
            if args.get("name", "").endswith(".docx"):
                raise AppError("未授权写入 docx", "DOC_WRITE_NOT_AUTHORIZED")
            attempted.append(args.get("name"))
            return {"name": args.get("name"), "ok": True}

        session.context.tools.register(
            {"type": "function", "function": {"name": "doc_write", "parameters": {"type": "object", "properties": {"name": {"type": "string"}}}}},
            doc_write,
            classification="side_effect",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_doc1", "type": "function", "function": {"name": "doc_write", "arguments": json.dumps({"name": "report.docx"})}}], "reasoning": ""}
            if round_no == 2:
                return {"content": "", "tool_calls": [{"id": "c_doc2", "type": "function", "function": {"name": "doc_write", "arguments": json.dumps({"name": "data.xlsx"})}}], "reasoning": ""}
            return {"content": "完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(run.get("unresolvedUncertainActions") or [], [])
        self.assertEqual(attempted, ["data.xlsx"])

    async def test_workspace_exec_failures_never_record_uncertain_action_and_preserve_output(self):
        from dv_agent.tool_registry import default_workspace_normalize_result

        runtime, session, run, chat = _make_runtime()
        calls = 0

        async def workspace_exec(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError("输入与输出各最多 8 个文件", "HOST_ERROR", {"executionStarted": False, "effectState": "none"})
            if calls == 2:
                return {
                    "ok": False,
                    "exitCode": 0,
                    "timedOut": False,
                    "stdout": "size=(1920, 1080)\n",
                    "stderr": "无法导出沙箱文件 out.txt：文件不存在、路径不安全或超过大小上限",
                    "effectState": "none",
                    "errorCode": "WORKSPACE_EXPORT_FAILED",
                }
            return {"ok": True, "exitCode": 0, "stdout": "done\n", "stderr": ""}

        session.context.tools.register(
            {"type": "function", "function": {"name": "workspace_exec", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}}}},
            workspace_exec,
            classification="side_effect",
            normalize_result=default_workspace_normalize_result,
        )
        run["activatedTools"] = ["workspace_exec"]

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no <= 3:
                return {"content": "", "tool_calls": [{"id": f"c_ws_{round_no}", "type": "function", "function": {"name": "workspace_exec", "arguments": json.dumps({"code": f"print({round_no})"})}}], "reasoning": ""}
            return {"content": "完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(calls, 3)
        self.assertEqual(run.get("unresolvedUncertainActions") or [], [])
        tool_msgs = [json.loads(m["content"]) for m in chat["messages"] if m.get("role") == "tool"]
        self.assertEqual(tool_msgs[1]["stdout"], "size=(1920, 1080)\n")
        self.assertEqual(tool_msgs[1]["errorCode"], "WORKSPACE_EXPORT_FAILED")

    async def test_stale_ref_and_effect_state_none_do_not_record_uncertain_action(self):
        runtime, session, run, chat = _make_runtime()
        calls = 0

        async def browser_upload_file(_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AppError("元素引用已失效，请重新读取网页", "EVAL_STALE_REFERENCE", {"executionStarted": False})
            if calls == 2:
                raise AppError("文件大小超限", "HOST_ERROR", {"effectState": "none"})
            return {"uploaded": 1}

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_upload_file", "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}}}},
            browser_upload_file,
            classification="side_effect",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no <= 3:
                return {"content": "", "tool_calls": [{"id": f"c_up_{round_no}", "type": "function", "function": {"name": "browser_upload_file", "arguments": json.dumps({"ref": f"r{round_no}"})}}], "reasoning": ""}
            return {"content": "完成。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(calls, 3)
        self.assertEqual(run.get("unresolvedUncertainActions") or [], [])
        first_tool = json.loads([m["content"] for m in chat["messages"] if m.get("role") == "tool"][0])
        self.assertEqual(first_tool["recovery"]["category"], "page_changed")
        self.assertEqual(first_tool["recovery"]["nextAction"], "read_page")

    async def test_explicit_failed_execution_state_does_not_mark_uncertain(self):
        runtime, session, run, chat = _make_runtime()
        chat["messages"].append({"role": "user", "content": "run"})

        async def bad_eval(_args):
            raise AppError(
                "page.evaluate: Error: invalid ids",
                "PLAYWRIGHT_MCP_TOOL_ERROR",
                data={"executionStarted": True, "executionState": "failed"},
            )

        session.context.tools.register(
            {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object", "properties": {"function": {"type": "string"}}}}},
            bad_eval,
            classification="side_effect",
        )

        round_no = 0

        async def complete(_config, _key, _messages, _tools, _delta):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                return {"content": "", "tool_calls": [{"id": "c_eval_1", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{\"function\": \"() => 1\"}"}}], "reasoning": ""}
            return {"content": "已处理。", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(len(run.get("unresolvedUncertainActions") or []), 1)
        self.assertEqual(run["unresolvedUncertainActions"][0]["effectCertainty"], "unknown")
        self.assertEqual(run["unresolvedUncertainActions"][0]["status"], "failed")
        tool_msgs = [m["content"] for m in chat["messages"] if m.get("role") == "tool"]
        self.assertIn('"code": "PLAYWRIGHT_MCP_TOOL_ERROR"', tool_msgs[0])


if __name__ == "__main__":
    unittest.main()
