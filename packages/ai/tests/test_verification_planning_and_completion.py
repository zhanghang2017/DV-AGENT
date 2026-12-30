"""Regression tests for Phase 5 (P1-04 & P1-05): Autonomous verification planning, Todo decoupling & generic completion check."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from dv_agent.plan_control_tools import register_plan_control_tools
from dv_agent.reliability import completion_record
from dv_agent.state_machine import (
    PlanExecuteStateMachine,
    fulfill_task_requirement,
    get_verification_policy,
    register_task_requirements,
)
from dv_agent.tool_registry import ToolRegistry
from dv_agent.visual_verification import mark_visual_evidence_stale


class VerificationPlanningAndCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_autonomous_visual_verification_without_todo(self) -> None:
        run = {"runId": "r-vis-1", "mode": "craft", "taskState": {}, "metrics": {"toolCalls": 0}}
        chat = {"messages": [{"role": "user", "content": "请按设计稿实现并核对视觉效果", "runId": "r-vis-1"}], "traces": []}
        async def _ckpt():
            return None
        session = SimpleNamespace(context=SimpleNamespace(chat=chat), checkpoint=_ckpt)
        registry = ToolRegistry()
        register_plan_control_tools(registry, session, run)

        # Before declaration: no visual policy, no todos
        self.assertEqual(get_verification_policy(run)["mode"], "none")
        self.assertEqual(run.get("todos"), None)

        # Agent declares visual verification via task_state_update without creating any Todo
        res = await registry.call(
            "task_state_update",
            {
                "requirements": [
                    {
                        "id": "verify-design",
                        "kind": "verification",
                        "description": "核对最终页面与参考设计稿的一致性",
                        "required": True,
                        "verification": {
                            "method": "visual",
                            "criteria": ["布局与参考稿一致", "文字和数据完整可见"],
                        },
                    }
                ]
            },
        )
        self.assertEqual(get_verification_policy(run)["mode"], "visual")
        self.assertEqual(len(res["requirements"]), 1)
        self.assertEqual(res["requirements"][0]["verification"]["method"], "visual")

        # Cannot complete before verification is fulfilled
        rec_before = completion_record(run, [], [], chat=chat)
        self.assertFalse(rec_before["canComplete"])
        self.assertTrue(rec_before["unverified"])
        self.assertEqual(rec_before["outcome"], "unverified")

        # Fulfill requirement via visual verification evidence
        fulfill_task_requirement(run, "verification", evidence_ref="cmp_trace_1", verification_method="visual")
        rec_after = completion_record(run, [], [], chat=chat)
        self.assertTrue(rec_after["canComplete"])
        self.assertFalse(rec_after["unverified"])
        self.assertEqual(rec_after["outcome"], "completed")
        self.assertIn("cmp_trace_1", rec_after["evidenceRefs"])

    def test_stale_evidence_after_mutation_reopens_custom_visual_requirement(self) -> None:
        run = {
            "runId": "r-stale",
            "visualEvidence": {
                "cmp_1": {
                    "compareTraceId": "cmp_1",
                    "tabId": "tab-1",
                    "status": "verified",
                    "stale": False,
                }
            },
        }
        register_task_requirements(
            run,
            [
                {
                    "id": "verify-custom",
                    "kind": "verification",
                    "description": "视觉一致",
                    "required": True,
                    "verification": {"method": "visual"},
                }
            ],
        )
        fulfill_task_requirement(run, "verification", evidence_ref="cmp_1", verification_method="visual")
        self.assertEqual(run["taskRequirements"][0]["status"], "fulfilled")

        # Page mutation invalidates visual evidence -> custom requirement must reopen as stale
        marked = mark_visual_evidence_stale(run, tab_id="tab-1")
        self.assertGreaterEqual(marked, 1)
        self.assertEqual(run["taskRequirements"][0]["status"], "pending")
        self.assertTrue(run["taskRequirements"][0].get("evidenceStale"))

        rec = completion_record(run, [], [])
        self.assertFalse(rec["canComplete"])
        self.assertTrue(rec["unverified"])
        self.assertEqual(rec["outcome"], "unverified")

    def test_ordinary_research_with_figma_link_or_screenshot_never_auto_activates_visual_policy(self) -> None:
        run = {"runId": "r-research", "mode": "craft"}
        chat = {
            "messages": [
                {
                    "role": "user",
                    "content": "请调研 https://www.figma.com/design/abc/test?node-id=1-2 并分析我上传的截图",
                    "runId": "r-research",
                    "attachments": [{"id": "img-1", "name": "shot.png"}],
                }
            ]
        }
        self.assertEqual(get_verification_policy(run)["mode"], "none")
        rec = completion_record(run, [], [], chat=chat)
        self.assertTrue(rec["canComplete"])
        self.assertFalse(rec["unverified"])
        self.assertEqual(rec["outcome"], "completed")
        self.assertEqual(rec["requirements"], [])

    def test_cannot_downgrade_required_requirement_or_bypass_by_clearing_todos(self) -> None:
        run = {"runId": "r-guard", "todos": []}
        register_task_requirements(
            run,
            [
                {
                    "id": "req-must-verify",
                    "kind": "verification",
                    "description": "必须核实最终状态",
                    "required": True,
                    "verification": {"method": "state"},
                }
            ],
        )
        # Attempt to downgrade required=True -> required=False must not weaken obligation
        register_task_requirements(
            run,
            [
                {
                    "id": "req-must-verify",
                    "kind": "verification",
                    "description": "必须核实最终状态",
                    "required": False,
                }
            ],
        )
        self.assertTrue(run["taskRequirements"][0]["required"])
        # Even with empty todos, craft completion gate still blocks until required requirement is fulfilled
        ok, reason = PlanExecuteStateMachine._craft_completion_gate(run, {"content": "已完成"})
        self.assertFalse(ok)
        self.assertIn("必须核实最终状态", reason or "")

    def test_completion_record_distinguishes_blocked_and_partial(self) -> None:
        run_blocked = {"runId": "r-b", "browserBlock": {"tabId": "t1", "reason": "需要登录"}}
        rec_b = completion_record(run_blocked, [], [])
        self.assertEqual(rec_b["outcome"], "blocked")
        self.assertFalse(rec_b["canComplete"])

        run_partial = {"runId": "r-p"}
        rec_p = completion_record(run_partial, ["步骤 2"], ["report.md"])
        self.assertEqual(rec_p["outcome"], "partial")
        self.assertFalse(rec_p["canComplete"])
        self.assertEqual(rec_p["missing"], ["report.md"])


if __name__ == "__main__":
    unittest.main()
