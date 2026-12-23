import asyncio
import json
from types import SimpleNamespace
import unittest

from dv_agent.control_tools import register_control_tools
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.react_context import ContextService
from dv_agent.research_intent import (
    browser_environment,
    classify_conversation_intent,
    draft_research_plan,
    might_need_research_routing,
    normalize_public_origin,
    should_classify_intent,
)
from dv_agent.runtime import RunSession
from dv_agent.tool_registry import ToolRegistry


class _FakeModelClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def complete(self, model, api_key, messages, tools, on_delta):
        self.calls.append({"messages": messages, "tools": tools})
        content = self.responses.pop(0) if self.responses else "{}"
        return {"content": content, "tool_calls": []}


class ResearchApprovalAndIntentTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirm_plan_is_idempotent_on_same_decision_and_rejects_conflict_or_stale_revision(self):
        run = {
            "runId": "r-plan-1",
            "plan": {"status": "pending", "revision": 2, "summary": "Test", "steps": [{"id": "1", "title": "s1"}]},
            "timing": {"elapsedMs": 0},
        }
        session = RunSession.__new__(RunSession)
        session.running = run
        session.plan_confirm_lock = asyncio.Lock()
        session.plan_decisions = {}
        session.plan_event = asyncio.Event()
        session.plan_decision = None

        with self.assertRaises(AppError) as stale_ctx:
            await session.confirm_plan(True, "", revision=1)
        self.assertEqual(stale_ctx.exception.code, "STALE_PLAN_REVISION")

        first = await session.confirm_plan(True, "", revision=2)
        self.assertEqual(first["approved"], True)
        self.assertEqual(first["idempotent"], False)
        self.assertTrue(session.plan_event.is_set())

        repeat = await session.confirm_plan(True, "", revision=2)
        self.assertEqual(repeat["approved"], True)
        self.assertEqual(repeat["idempotent"], True)

        with self.assertRaises(AppError) as conflict_ctx:
            await session.confirm_plan(False, "changed mind", revision=2)
        self.assertEqual(conflict_ctx.exception.code, "PLAN_CONFLICT")

    async def test_intent_routing_and_toolless_research_plan_generation(self):
        self.assertTrue(should_classify_intent("查一下 MDN，GET 和 HEAD 有什么区别？给我一张对比表，附上来源。"))
        self.assertTrue(might_need_research_routing("总结 React 19 与 18 的变化并附官方出处"))
        self.assertFalse(should_classify_intent(""))
        self.assertFalse(should_classify_intent("/plan 整理笔记"))
        self.assertFalse(should_classify_intent("你好"))
        self.assertEqual(normalize_public_origin("https://developer.mozilla.org/en-US/docs/Web/HTTP"), "https://developer.mozilla.org")
        self.assertIsNone(normalize_public_origin("http://127.0.0.1/test"))
        self.assertIsNone(normalize_public_origin("http://localhost.local/test"))
        self.assertEqual(
            browser_environment("https://www.figma.com/design/J91jXmBXEsNDzrwNe2lPxP/%E9%A6%96%E9%A1%B5?node-id=25-29&m=dev 实现这个效果"),
            "work",
        )
        self.assertEqual(browser_environment("分析当前页面上的内容"), "user")
        self.assertEqual(browser_environment("打开 https://example.com"), "open")
        self.assertEqual(browser_environment("查一下 https://developer.mozilla.org 文档里的缓存头"), "work")
        self.assertEqual(browser_environment("调研一下 React 19 新特性"), "work")

        model_client = _FakeModelClient([
            json.dumps({"intent": "public_research", "reason": "需要查阅 MDN 并对比输出带来源表格"}),
            json.dumps({
                "summary": "查阅 MDN 官方文档对比 HTTP GET 与 HEAD 方法并整理带来源对比表",
                "steps": ["检索并读取 MDN GET/HEAD 文档", "核对差异并生成带来源引用的对比表"],
                "researchOrigins": ["https://developer.mozilla.org"],
                "needsUserSources": False,
            }),
        ])
        intent = await classify_conversation_intent(
            model_client,
            {"id": "m1"},
            "k",
            "查一下 MDN，GET 和 HEAD 有什么区别？给我一张对比表，附上来源。",
            "https://www.bing.com/",
        )
        self.assertEqual(intent["intent"], "public_research")
        self.assertEqual(model_client.calls[0]["tools"], [])

        plan = await draft_research_plan(
            model_client,
            {"id": "m1"},
            "k",
            "查一下 MDN，GET 和 HEAD 有什么区别？给我一张对比表，附上来源。",
            intent["explicitUrls"],
        )
        self.assertEqual(model_client.calls[1]["tools"], [])
        self.assertFalse(plan["needsUserSources"])
        self.assertEqual(plan["researchOrigins"], ["https://developer.mozilla.org"])
        self.assertEqual(len(plan["steps"]), 2)

        empty_client = _FakeModelClient([json.dumps({"needsUserSources": True, "message": "请提供公开来源网址"})])
        missing = await draft_research_plan(empty_client, {"id": "m1"}, "k", "对比一下内部系统", [])
        self.assertTrue(missing["needsUserSources"])
        self.assertIn("公开来源", missing["message"])

    async def test_todo_update_allows_partial_subset_and_rejects_unknown_ids_when_approved(self):
        class _DummyRegistry:
            def __init__(self):
                self.handlers = {}

            def register(self, spec, handler, **_kwargs):
                self.handlers[spec["function"]["name"]] = handler

        class _DummyPolicy:
            require_plan_confirm = False

        class _DummyContext:
            chat = {"traces": [{"id": "t1", "invocationStatus": "succeeded"}]}
            policy = _DummyPolicy()

        class _DummySession:
            def __init__(self):
                self.context = _DummyContext()
                self.running = {
                    "runId": "r-todo-1",
                    "plan": {"status": "approved"},
                    "todos": [
                        {"id": "1", "title": "Step 1", "status": "in_progress"},
                        {"id": "2", "title": "Step 2", "status": "pending"},
                    ],
                }

            async def checkpoint(self):
                return None

        session = _DummySession()
        registry = _DummyRegistry()
        register_control_tools(registry, session, session.running)
        update_todos = registry.handlers["todo_update"]

        await update_todos(
            {"todos": [{"id": "1", "status": "done", "result": "verified", "references": ["t1"]}]}
        )
        self.assertEqual(len(session.running["todos"]), 2)
        self.assertEqual(session.running["todos"][0]["status"], "done")
        self.assertEqual(session.running["todos"][1]["status"], "pending")

        # Omitting status preserves existing status instead of resetting to pending
        await update_todos({"todos": [{"id": "1", "result": "verified v2"}]})
        self.assertEqual(session.running["todos"][0]["status"], "done")

        with self.assertRaises(AppError) as err_ctx:
            await update_todos({"todos": [{"id": "new-99", "title": "Extra", "status": "pending"}]})
        self.assertEqual(err_ctx.exception.code, "INVALID_ARGUMENT")

    async def test_research_auto_rejects_unconfirmed_deliverable_replan(self):
        class _DummyRegistry:
            def __init__(self):
                self.handlers = {}

            def register(self, spec, handler, **_kwargs):
                self.handlers[spec["function"]["name"]] = handler

        class _DummyPolicy:
            require_plan_confirm = False

        class _DummyContext:
            chat = {"traces": []}
            policy = _DummyPolicy()

        class _DummySession:
            def __init__(self):
                self.context = _DummyContext()
                self.running = {
                    "runId": "r-auto-1",
                    "researchAuto": True,
                    "planRevision": 1,
                    "replanCount": 1,
                    "todos": [],
                }

            async def checkpoint(self):
                return None

        session = _DummySession()
        registry = _DummyRegistry()
        register_control_tools(registry, session, session.running)
        submit_plan = registry.handlers["plan_submit"]

        with self.assertRaises(AppError) as no_src_err:
            await submit_plan(
                {
                    "summary": "转为本地文件",
                    "steps": [{"id": "1", "title": "写报告"}],
                    "deliverables": [{"requirement": "report.md", "filename": "report.md", "required": True}],
                }
            )
        self.assertEqual(no_src_err.exception.code, "INVALID_ARGUMENT")

    async def test_tool_visibility_and_plan_mode_code_gates(self):
        class _DummyPolicy:
            require_plan_confirm = False

        class _DummyContext:
            def __init__(self, run, tools):
                self.run = run
                self.tools = tools
                self.chat = {"traces": [], "messages": [{"role": "user", "content": "hi"}]}
                self.policy = _DummyPolicy()
                self.runtime = None
                self.model = {"id": "m1", "model": "m1", "maxContextTokens": 32000}
                self.key = ""

        class _DummySession:
            def __init__(self, run, tools):
                self.context = _DummyContext(run, tools)
                self.running = run

            async def checkpoint(self):
                return None

        run = {"runId": "r-gate-1", "mode": "plan", "taskState": {}, "todos": [], "metrics": {}}
        registry = ToolRegistry()
        session = _DummySession(run, registry)
        register_control_tools(registry, session, run)

        ledger = ExecutionLedger(run, {"executionLimits": {"maxActiveMs": 0, "maxModelRequests": 0}}, None)

        class _DummyMedia:
            def inject(self, _messages):
                return None

            def build_visual_context_message(self):
                return None

            def apply(self, messages, _model):
                return messages

        rt_stub = SimpleNamespace(
            user_handoff_requested=False,
            checkpoint=lambda: asyncio.sleep(0),
            config=SimpleNamespace(settings={"skills": [], "mcp": [], "models": []}),
        )
        service = ContextService(max_tool_rounds=10)
        ctx_no_prev = await service.prepare_step(
            context=session.context,
            rt=rt_stub,
            run=run,
            chat=session.context.chat,
            ledger=ledger,
            summary_model=None,
            media=_DummyMedia(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason="",
            node_prompt="",
            tool_filter=None,
            total_tool_rounds=0,
            tool_counts={},
            pending_feedback=None,
        )
        self.assertNotIn("task_state_read", [t["function"]["name"] for t in ctx_no_prev.tools])

        run["previousTaskState"] = {"goal": "resume"}
        ctx_with_prev = await service.prepare_step(
            context=session.context,
            rt=rt_stub,
            run=run,
            chat=session.context.chat,
            ledger=ledger,
            summary_model=None,
            media=_DummyMedia(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason="",
            node_prompt="",
            tool_filter=None,
            total_tool_rounds=0,
            tool_counts={},
            pending_feedback=None,
        )
        self.assertNotIn("task_state_read", [t["function"]["name"] for t in ctx_with_prev.tools])
        self.assertTrue(any("[模型记录的任务笔记" in str(m.get("content") or "") and "resume" in str(m.get("content") or "") for m in ctx_with_prev.model_messages))

        update_notes = registry.entries["task_state_update"][1]
        with self.assertRaises(AppError) as plan_err:
            await update_notes({"deliverables": [{"requirement": "out.md", "filename": "out.md", "required": True}]})
        self.assertEqual(plan_err.exception.code, "INVALID_STATE")
