import asyncio
import json
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.mcp_service import McpInvocationService
from dv_agent.skill_workflow import SkillWorkflowService
from dv_agent.tool_registry import ToolRegistry


class TestSkillAndMcpServicesBatchF(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_authorization_denial_and_effect_ticket_protocol(self):
        events = []
        perm_states = []

        async def host(method, args=None, timeout=None):
            events.append((method, args))
            if method == "authorization.request":
                raise AppError("用户拒绝授权", "PERMISSION_DENIED")
            if method == "mcp.effect.prepare":
                return "ticket-123"
            if method == "mcp.effect.complete":
                return {"completed": True, "ticket": args["ticket"], "result": args["result"]}
            return {}

        mcp_calls = []

        class FakeMcp:
            def config(self, server_id):
                return {"id": server_id, "name": "DemoMCP", "effectTools": ["submit_order"]}

            async def call(self, server, name, args):
                mcp_calls.append((server, name, args))
                return {"ok": True}

            def tools(self):
                return [
                    {
                        "server": "s1",
                        "original": "read_item",
                        "limitKey": "read_item",
                        "classification": "readonly",
                        "definition": {"type": "function", "function": {"name": "mcp_read", "parameters": {"type": "object", "properties": {}}}},
                    },
                    {
                        "server": "s1",
                        "original": "submit_order",
                        "limitKey": "submit_order",
                        "classification": "side_effect",
                        "definition": {"type": "function", "function": {"name": "mcp_submit", "parameters": {"type": "object", "properties": {}}}},
                    },
                ]

        class FakeSession:
            authorization_lock = asyncio.Lock()

            async def permission(self, waiting):
                perm_states.append(waiting)

        svc = McpInvocationService()
        session = FakeSession()
        session.checkpoint = AsyncMock()
        run = {"runId": "r1"}

        with self.assertRaises(AppError) as ctx:
            await svc.invoke(host=host, mcp=FakeMcp(), run=run, server="s1", name="read_item", args={"id": 1}, session=session)
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")
        self.assertEqual(mcp_calls, [])
        self.assertEqual(perm_states, [True, False])

        # Effect tool uses prepare -> call -> complete
        res = await svc.invoke(host=host, mcp=FakeMcp(), run=run, server="s1", name="submit_order", args={"id": 2}, session=session)
        self.assertTrue(res["completed"])
        self.assertEqual(res["ticket"], "ticket-123")
        self.assertEqual(mcp_calls, [("s1", "submit_order", {"id": 2})])

        first = events[-2][1]["operationId"]
        self.assertTrue(first)
        self.assertNotIn("pendingEffects", run)
        session.checkpoint.reset_mock()
        session.active_tool_call_id = "call-1"
        invocation = dict(host=host, mcp=FakeMcp(), server="s1", name="submit_order", args={"id": 2}, session=session)
        interrupted = {"runId": "r2"}
        with self.assertRaises(ConnectionError):
            await svc.invoke(**{**invocation, "host": AsyncMock(side_effect=["ticket", ConnectionError()])}, run=interrupted)
        session.checkpoint.assert_awaited()
        session.active_tool_call_id = "call-2"
        resumed = {"runId": "r3", "previousTaskState": json.loads(json.dumps(interrupted))}
        await svc.invoke(**invocation, run=resumed)
        self.assertEqual(events[-2][1]["operationId"], next(iter(interrupted["pendingEffects"].values())))
        self.assertNotEqual(first, events[-2][1]["operationId"])
        session.active_tool_call_id = "call-3"
        uncertain_host = AsyncMock(side_effect=["ticket", {"failedItems": [{"uncertain": True}]}])
        with self.assertRaises(AppError) as error:
            await svc.invoke(**{**invocation, "host": uncertain_host}, run=resumed)
        self.assertEqual(error.exception.code, "EFFECT_UNCERTAIN")
        self.assertTrue(resumed["pendingEffects"])


        reg = ToolRegistry()
        svc.register_tools(reg, host=host, mcp=FakeMcp(), run=run, session=session)
        self.assertIn("mcp_read", reg.entries)
        self.assertIn("mcp_submit", reg.entries)

    async def test_skill_workflow_readonly_guard_and_pagination(self):
        svc = SkillWorkflowService()
        mcp_svc = McpInvocationService()

        class FakeMcp:
            def __init__(self, classification="readonly"):
                self.classification = classification

            def config(self, server_id):
                return {"id": server_id, "name": "Figma", "effectTools": []}

            def workflow_server(self, ref):
                return {"id": ref, "name": "Figma", "effectTools": []}

            async def require_enabled(self, _cfg):
                return None

            async def connect(self, _sid):
                return None

            def tools(self):
                return [{"server": "figma", "original": "outline", "limitKey": "outline", "classification": self.classification}]

            async def call(self, _server, _name, args):
                if not args.get("cursor"):
                    return {"structuredContent": {"items": [1], "nextCursor": "c2"}}
                return {"structuredContent": {"items": [2], "truncated": True}}

        async def host(_method, _args=None, timeout=None):
            return {"sequence": 1}

        run = {"runId": "r1", "tabId": "t1", "timing": {"elapsedMs": 0}, "metrics": {"toolCalls": 0, "toolErrors": 0}}
        chat = {"id": "c1", "messages": [], "traces": []}
        settings = {"toolLimits": {}, "executionLimits": {}}
        ledger = ExecutionLedger(run, settings)

        class FakeSession:
            authorization_lock = asyncio.Lock()
            execution = ledger

            async def permission(self, _waiting):
                pass

            async def checkpoint(self):
                pass

        skill = SimpleNamespace(record={"id": "figma", "policy": True})
        ctx = SimpleNamespace(skill=skill, run=run, chat=chat, model={"contextWindow": 128000}, user_text="https://figma.com/file/abc", tab_url="", runtime=FakeSession())
        workflow = {
            "server": "figma",
            "tool": "outline",
            "url": {"argument": "url"},
            "pagination": {"argument": "cursor", "next": "nextCursor", "truncated": "truncated"},
        }

        # Non-readonly tool is rejected
        with self.assertRaises(AppError) as err:
            await svc.run_workflow(ctx, workflow, session=FakeSession(), config=SimpleNamespace(settings=settings), mcp=FakeMcp("side_effect"), host=host, mcp_service=mcp_svc)
        self.assertEqual(err.exception.code, "TOOL_NOT_ALLOWED")

        # Readonly paginated workflow collects pages and reports truncation notice
        coverage = await svc.run_workflow(ctx, workflow, session=FakeSession(), config=SimpleNamespace(settings=settings), mcp=FakeMcp("readonly"), host=host, mcp_service=mcp_svc)
        self.assertIn("部分内容", coverage)


if __name__ == "__main__":
    unittest.main()
