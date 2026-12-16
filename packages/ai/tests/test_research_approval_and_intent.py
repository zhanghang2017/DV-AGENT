import asyncio
import json
import unittest

from dv_agent.errors import AppError
from dv_agent.research_intent import (
    classify_conversation_intent,
    draft_research_plan,
    might_need_research_routing,
    normalize_public_origin,
)
from dv_agent.runtime import RunSession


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
        self.assertTrue(might_need_research_routing("查一下 MDN，GET 和 HEAD 有什么区别？给我一张对比表，附上来源。"))
        self.assertFalse(might_need_research_routing("Create markdown artifact"))
        self.assertEqual(normalize_public_origin("https://developer.mozilla.org/en-US/docs/Web/HTTP"), "https://developer.mozilla.org")
        self.assertIsNone(normalize_public_origin("http://127.0.0.1/test"))
        self.assertIsNone(normalize_public_origin("http://localhost.local/test"))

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
