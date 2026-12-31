"""P0 minimal fix regression tests (T01 - T16) for ScopedWorker V1."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.errors import AppError, BudgetExceeded
from dv_agent.execution import ExecutionLedger, empty_notes
from dv_agent.explore import guard_reads, prepare
from dv_agent.parallel import build_worker_registry, run_parallel_tasks
from dv_agent.runtime import RunContext
from dv_agent.tool_registry import ToolRegistry, register_tool_result_read


class P0ResourceAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    """P0-1: Unified Worker Resource Authorization Boundary (T01, T02, T03)."""

    async def test_t01_model_submitting_nonexistent_or_untrusted_ref_is_rejected(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        # Model-submitted contextResource without runtime trust must NOT be trusted.
        parent_run = {
            "runId": "run-p01-t01",
            "profileId": "p1",
            "workspaceId": "ws1",
            "tabId": "t1",
            "contextResources": [{"ref": "forged-ref-1", "version": "v1", "source": "model"}],
        }
        ledger = ExecutionLedger(parent_run, settings)
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
        )
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": [], "traces": []}, {"id": "m1"}, "k", ToolRegistry(), parent_rt)

        class NeverRunExecutor:
            async def execute(self, _child):
                raise AssertionError("Worker must not execute when requesting unauthorized refs")

        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w1", "prompt": "read forged", "contextRefs": ["nonexistent-ref"]}]},
            executor_cls=NeverRunExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(res["results"][0]["ok"])
        self.assertIn("未授权", res["results"][0]["error"])

        res_forged = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w2", "prompt": "read forged", "contextRefs": ["forged-ref-1"]}]},
            executor_cls=NeverRunExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(res_forged["results"][0]["ok"])
        self.assertIn("未授权", res_forged["results"][0]["error"])

    async def test_t02_worker_without_context_refs_cannot_read_parent_resources(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {
            "runId": "run-p01-t02",
            "profileId": "p1",
            "workspaceId": "ws1",
            "tabId": "t1",
            "_ownResultRefs": {"parent-secret-ref"},
        }
        ledger = ExecutionLedger(parent_run, settings)
        host_calls = []

        async def fake_host(method, payload, **_kw):
            host_calls.append((method, payload))
            return {"content": "secret parent body", "hasMore": False}

        def make_tools(run_obj, _session):
            reg = ToolRegistry()
            register_tool_result_read(reg, run_obj, fake_host)
            return reg

        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
            host=fake_host,
            make_tools=make_tools,
        )
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": [], "traces": []}, {"id": "m1"}, "k", make_tools(parent_run, None), parent_rt)

        read_errors = []

        class ProbeParentRefExecutor:
            async def execute(self, child):
                try:
                    await child.tools.call("tool_result_read", {"ref": "parent-secret-ref"})
                except AppError as exc:
                    read_errors.append(exc.code)
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "done"})

        # Parallel worker with NO contextRefs must be denied reading parent-secret-ref.
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w1", "prompt": "try read parent"}]},
            executor_cls=ProbeParentRefExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(read_errors, ["RESOURCE_ACCESS_DENIED"])
        self.assertEqual(host_calls, [])

        # Explore worker with NO resource refs must also be denied reading parent-secret-ref.
        read_errors.clear()
        tasks = prepare({"tasks": [{"id": "e1", "prompt": "try read parent"}]})

        class ExploreProbeExecutor:
            async def execute(self, child):
                try:
                    await child.tools.call("tool_result_read", {"ref": "parent-secret-ref"})
                except AppError as exc:
                    read_errors.append(exc.code)
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": json.dumps({"findings": [], "sources": [], "gaps": ["denied"]})})

        await run_parallel_tasks(
            parent_ctx,
            tasks,
            explore_mode="low",
            executor_cls=ExploreProbeExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(read_errors, ["RESOURCE_ACCESS_DENIED"])
        self.assertEqual(host_calls, [])

    async def test_t03_worker_can_read_its_own_generated_resource_even_without_context_refs(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {
            "runId": "run-p01-t03",
            "profileId": "p1",
            "workspaceId": "ws1",
            "tabId": "t1",
        }
        ledger = ExecutionLedger(parent_run, settings)

        async def fake_host(method, payload, **_kw):
            if method == "toolResult.read":
                return {"content": f"own-body:{payload['ref']}", "hasMore": False}
            return {"ok": True}

        def make_tools(run_obj, _session):
            reg = ToolRegistry()
            register_tool_result_read(reg, run_obj, fake_host)
            return reg

        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
            host=fake_host,
            make_tools=make_tools,
        )
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": [], "traces": []}, {"id": "m1"}, "k", make_tools(parent_run, None), parent_rt)

        read_outputs = []

        class OwnResourceExecutor:
            async def execute(self, child):
                # Simulate runtime offloading a tool result created by this worker.
                from dv_agent.scoped_worker import record_trusted_result_ref

                record_trusted_result_ref(child.run, "worker-own-ref-1")
                res = await child.tools.call("tool_result_read", {"ref": "worker-own-ref-1"})
                read_outputs.append(res["content"])
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "read own ok"})

        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w1", "prompt": "generate and read own"}]},
            executor_cls=OwnResourceExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(read_outputs, ["own-body:worker-own-ref-1"])


class P0ResumeValidationTests(unittest.IsolatedAsyncioTestCase):
    """P0-2: Fix Resume Incorrect Reuse (T04, T05, T06, T07, T08)."""

    def _make_parent(self, *, run_overrides=None, chat_id="chat-1", skills=None):
        settings = {"skills": skills or [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {
            "runId": "run-p02",
            "profileId": "p1",
            "workspaceId": "",
            "workspacePath": "D:/ws/projectA",
            "tabId": "t1",
            "_ownResultRefs": {"ref-1"},
            "contextResources": [{"ref": "ref-1", "version": "v1", "sourceCallId": "c1"}],
            "confirmedConstraints": ["constraint-A"],
        }
        if run_overrides:
            parent_run.update(run_overrides)
        ledger = ExecutionLedger(parent_run, settings)
        reg = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "read_doc", "parameters": {"type": "object", "properties": {}}}}, noop, classification="readonly")
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
        )
        parent_ctx = RunContext(parent_run, {"id": chat_id, "messages": [], "traces": []}, {"id": "m1", "model": "m1"}, "k", reg, parent_rt)
        return parent_ctx, parent_run, parent_rt, ledger

    async def test_t04_resume_invalidates_old_context_when_resource_auth_revoked(self):
        parent_ctx, parent_run, _, _ = self._make_parent()
        calls = []

        class Exec:
            async def execute(self, child):
                calls.append({"workerId": child.run["workerId"], "authRefs": set(child.run.get("_authorizedRefs") or ())})
                b = child.runtime.execution
                rec = b.model_record()
                b.begin(rec, "model")
                b.finish(rec, "succeeded")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": f"ans-{len(calls)}"})

        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "a", "prompt": "analyze", "lifecycle": "run_scoped", "contextRefs": ["ref-1"]}]},
            executor_cls=Exec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid = r1["results"][0]["workerId"]
        self.assertEqual(calls[-1]["authRefs"], {"ref-1"})

        # Revoke ref-1 from parent trusted refs
        parent_run["_ownResultRefs"].discard("ref-1")
        parent_run["contextResources"] = []

        r2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "b", "prompt": "analyze", "resumeWorkerId": wid}]},
            executor_cls=Exec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(r2["results"][0]["ok"])
        self.assertFalse(r2["results"][0].get("cached", False))
        # Old worker context must be discarded and recreated without revoked ref-1
        self.assertNotEqual(r2["results"][0]["workerId"], wid)
        self.assertEqual(calls[-1]["authRefs"], set())

    async def test_t05_workspace_path_or_chat_change_rejects_resume(self):
        parent_ctx, parent_run, parent_rt, _ = self._make_parent(chat_id="chat-A")

        class Exec:
            async def execute(self, child):
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "ok"})

        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "a", "prompt": "analyze", "lifecycle": "run_scoped"}]},
            executor_cls=Exec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid = r1["results"][0]["workerId"]

        # Change chat ID -> must reject resume
        parent_ctx.chat["id"] = "chat-B"
        r_chat = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "b", "prompt": "analyze", "resumeWorkerId": wid}]},
            executor_cls=Exec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(r_chat["results"][0]["ok"])
        self.assertIn("Chat", r_chat["results"][0]["error"])

        # Restore chat ID, change workspacePath (when workspaceId is empty) -> must reject resume
        parent_ctx.chat["id"] = "chat-A"
        parent_run["workspacePath"] = "D:/ws/projectB"
        r_ws = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "c", "prompt": "analyze", "resumeWorkerId": wid}]},
            executor_cls=Exec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(r_ws["results"][0]["ok"])
        self.assertIn("Workspace", r_ws["results"][0]["error"])

    async def test_t06_result_schema_change_forbids_reusing_old_receipt(self):
        parent_ctx, _, _, _ = self._make_parent()
        calls = []

        class SchemaExec:
            async def execute(self, child):
                calls.append(len(calls) + 1)
                child.run["executionOutcome"] = "completed"
                if len(calls) == 1:
                    child.chat["messages"].append({"role": "assistant", "content": json.dumps({"name": "alpha"})})
                else:
                    child.chat["messages"].append({"role": "assistant", "content": json.dumps({"count": 42})})

        schema1 = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        schema2 = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}

        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "a", "prompt": "extract", "lifecycle": "run_scoped", "resultSchema": schema1}]},
            executor_cls=SchemaExec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(r1["results"][0]["ok"])
        self.assertEqual(r1["results"][0]["structured"], {"name": "alpha"})
        wid = r1["results"][0]["workerId"]

        # Resume with a different resultSchema -> must NOT reuse cached receipt, must re-execute!
        r2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "b", "prompt": "extract", "resumeWorkerId": wid, "resultSchema": schema2}]},
            executor_cls=SchemaExec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(r2["results"][0]["ok"])
        self.assertFalse(r2["results"][0].get("cached", False))
        self.assertEqual(r2["results"][0]["structured"], {"count": 42})
        self.assertEqual(len(calls), 2)

    async def test_t07_skill_content_or_resource_version_change_reexecutes(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmpdir:
            skill_file = Path(tmpdir) / "SKILL.md"
            skill_file.write_text("# Skill v1\nOriginal rules", encoding="utf-8")
            skills = [{"id": "sk1", "name": "Skill1", "enabled": True, "directory": tmpdir}]
            parent_ctx, _, _, _ = self._make_parent(skills=skills)
            calls = []

            class SkillExec:
                async def execute(self, child):
                    calls.append(child.user_text)
                    child.run["executionOutcome"] = "completed"
                    child.chat["messages"].append({"role": "assistant", "content": f"run-{len(calls)}"})

            r1 = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "a", "prompt": "check", "lifecycle": "run_scoped", "skillRefs": ["sk1"]}]},
                executor_cls=SkillExec,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            wid = r1["results"][0]["workerId"]
            self.assertEqual(len(calls), 1)
            self.assertIn("Original rules", calls[0])

            # Mutate SKILL.md content -> resume must reload skill and re-execute!
            skill_file.write_text("# Skill v2\nUpdated rules", encoding="utf-8")
            r2 = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "b", "prompt": "check", "resumeWorkerId": wid, "skillRefs": ["sk1"]}]},
                executor_cls=SkillExec,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            self.assertTrue(r2["results"][0]["ok"])
            self.assertFalse(r2["results"][0].get("cached", False))
            self.assertEqual(len(calls), 2)
            self.assertIn("Updated rules", calls[1])

    async def test_t08_identical_execution_conditions_reuse_with_zero_model_calls(self):
        parent_ctx, _, _, ledger = self._make_parent()
        calls = []

        class CountingExec:
            async def execute(self, child):
                calls.append(1)
                b = child.runtime.execution
                rec = b.model_record()
                b.begin(rec, "model")
                b.finish(rec, "succeeded")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": json.dumps({"ok": True})})

        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "a", "prompt": "same", "role": "auditor", "lifecycle": "run_scoped", "contextRefs": ["ref-1"], "resultSchema": schema}], "systemHint": "hint-1"},
            executor_cls=CountingExec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid = r1["results"][0]["workerId"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ledger.total_model_requests(), 1)

        r2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "b", "prompt": "same", "role": "auditor", "resumeWorkerId": wid, "contextRefs": ["ref-1"], "resultSchema": schema}], "systemHint": "hint-1"},
            executor_cls=CountingExec,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(r2.get("allCached"))
        self.assertTrue(r2["results"][0].get("cached"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(ledger.total_model_requests(), 1)


class P0MainBudgetReserveTests(unittest.IsolatedAsyncioTestCase):
    """P0-3: Reserve Last 2 Model Requests for Main Task (T09, T10)."""

    async def test_t09_concurrent_workers_cannot_consume_main_last_two_requests(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 10}}
        parent_run = {"runId": "run-p03-t09", "tabId": "t1"}
        ledger = ExecutionLedger(parent_run, settings)
        parent_run["metrics"]["modelRequests"] = 4  # 6 left total -> 4 for workers, 2 reserved for main
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
        )
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": []}, {}, "", ToolRegistry(), parent_rt)

        class ConcurrentGreedyWorker:
            async def execute(self, child):
                b = child.runtime.execution
                for _ in range(8):
                    rec = b.model_record()
                    b.begin(rec, "model")
                    await asyncio.sleep(0)
                    b.finish(rec, "succeeded")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "done"})

        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": f"w{i}", "prompt": f"p{i}"} for i in range(4)], "maxConcurrency": 4},
            executor_cls=ConcurrentGreedyWorker,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(parent_run["metrics"]["modelRequests"], 4)
        self.assertEqual(parent_run["descendantMetrics"]["modelRequests"], 4)
        self.assertEqual(ledger.total_model_requests(), 8)
        self.assertEqual(ledger.remaining_model_requests(), 2)
        # Main task can still execute its last 2 reserved requests!
        for _ in range(2):
            ledger.check(model=True)
            rec = ledger.model_record()
            ledger.begin(rec, "model")
            ledger.finish(rec, "succeeded")
        self.assertEqual(ledger.total_model_requests(), 10)
        self.assertEqual(ledger.remaining_model_requests(), 0)

    async def test_t10_worker_summary_request_touching_reserve_is_rejected_and_uncharged(self):
        from dv_agent.execution import SummaryModel

        settings = {"skills": [], "executionLimits": {"maxModelRequests": 6}}
        parent_run = {"runId": "run-p03-t10", "tabId": "t1"}
        parent_ledger = ExecutionLedger(parent_run, settings)
        parent_run["metrics"]["modelRequests"] = 4  # Only 2 remaining -> reserved for main!

        child_run = {"runId": "run-p03-t10:worker:w1", "parentRunId": "run-p03-t10"}
        child_ledger = ExecutionLedger(child_run, {"executionLimits": {"maxModelRequests": 4}}, parent_ledger=parent_ledger)
        model = SimpleNamespace(complete=AsyncMock(return_value={"content": "should not run"}))
        summary_model = SummaryModel(model, child_ledger, purpose="worker_summary")

        with self.assertRaises(BudgetExceeded):
            await summary_model.complete({}, "", [{"role": "user", "content": "summarize"}], [], AsyncMock())

        model.complete.assert_not_awaited()
        # Rejected request must NOT be charged and must NOT leave a running record!
        self.assertEqual(child_run["metrics"]["modelRequests"], 0)
        self.assertEqual(parent_ledger.total_model_requests(), 4)
        self.assertEqual(child_run["modelRequests"], [])
        self.assertEqual(parent_ledger.remaining_model_requests(), 2)


class P0ConvergenceCompletionTests(unittest.IsolatedAsyncioTestCase):
    """P0-4: Separate Stop Reason from Open Items & Fix Completion Gate (T11, T12)."""

    async def test_t11_exploration_stopped_with_real_open_items_is_incomplete(self):
        from dv_agent.convergence import evaluate_convergence
        from dv_agent.state_machine import PlanExecuteStateMachine

        # 1. Convergence engine must NOT pollute openItems with system stop descriptions when there are no real gaps.
        clean_run = {"runId": "r-clean", "taskState": empty_notes(), "v3Metrics": {}}
        ev = evaluate_convergence(clean_run, resource_exhausted=True, budget_reason_code="budget_requests")
        self.assertEqual(ev["decision"]["reason"], "budget_requests")
        self.assertEqual(ev["decision"]["openItems"], [])
        self.assertTrue(ev["decision"].get("softLandReason"))

        # 2. Exploration stopped with a genuine unresolved open item must be marked incomplete (resumable).
        run = {
            "runId": "r-p04-t11",
            "mode": "craft",
            "stopReason": "exploration_converged",
            "finalStopReason": "exploration_converged",
            "settleReasonCode": "exploration_converged",
            "settleReason": "已停止继续探索并返回阶段性结果",
            "convergenceState": {"openItems": ["尚未核实接口返回码与错误分支"], "conflicts": []},
            "convergenceDecision": {
                "action": "finalize_partial",
                "reason": "exploration_converged",
                "openItems": ["尚未核实接口返回码与错误分支"],
            },
        }
        chat = {
            "id": "c-p04-t11",
            "messages": [
                {"role": "user", "content": "排查接口失败原因并给出完整修复方案"},
                {"role": "assistant", "content": "目前初步看到超时日志，但尚未核实接口返回码。", "runId": "r-p04-t11"},
            ],
            "traces": [],
        }
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=AsyncMock(), event=AsyncMock())
        ctx = RunContext(run, chat, {}, "", ToolRegistry(), rt)
        sm = PlanExecuteStateMachine(ctx, ExecutionLedger(run, {}))
        ok = sm._apply_completion_decision(failed=False, require_answer=True)
        self.assertFalse(ok)
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertIn("尚未核实接口返回码", run.get("outcomeReason", ""))

    async def test_t12_exploration_stopped_with_goal_satisfied_is_completed(self):
        from dv_agent.state_machine import PlanExecuteStateMachine

        run = {
            "runId": "r-p04-t12",
            "mode": "craft",
            "stopReason": "exploration_converged",
            "finalStopReason": "exploration_converged",
            "settleReasonCode": "exploration_converged",
            "settleReason": "已停止继续探索并返回阶段性结果",
            "convergenceState": {"openItems": [], "conflicts": []},
            "convergenceDecision": {
                "action": "finalize_partial",
                "reason": "exploration_converged",
                "openItems": [],
                "softLandReason": "重新决策后连续探索仍未取得有效目标进展，已返回阶段性结果",
            },
        }
        chat = {
            "id": "c-p04-t12",
            "messages": [
                {"role": "user", "content": "确认配置文件是否包含超时参数"},
                {"role": "assistant", "content": "已确认配置文件包含 timeout=30000ms 参数。", "runId": "r-p04-t12"},
            ],
            "traces": [],
        }
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=AsyncMock(), event=AsyncMock())
        ctx = RunContext(run, chat, {}, "", ToolRegistry(), rt)
        sm = PlanExecuteStateMachine(ctx, ExecutionLedger(run, {}))
        ok = sm._apply_completion_decision(failed=False, require_answer=True)
        self.assertTrue(ok)
        self.assertEqual(run["executionOutcome"], "completed")


class P0RealReadCoverageTests(unittest.IsolatedAsyncioTestCase):
    """P0-5: Determine Resource Coverage Based on Real Read Records (T13, T14, T15, T16)."""

    async def test_t13_same_basename_in_different_dirs_never_cross_contaminates(self):
        from dv_agent.reference_router import maybe_auto_explore_references

        run = {"runId": "r-p05-t13", "profileId": "p1", "v3Metrics": {}}
        registry = ToolRegistry()

        async def fake_explore(_args):
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "complete",
                        "findings": ["dirA/guide.md 定义了认证参数与超时限制"],
                        "sources": [
                            {"tool": "skill_read", "location": {"id": "s1", "file": "dirA/guide.md"}},
                        ],
                        "verifiedReads": [
                            {"skillId": "s1", "path": "dirA/guide.md", "ref": "skill:s1:dirA/guide.md", "version": "v1"},
                        ],
                        "sourceRefs": ["skill_read:{\"file\":\"dirA/guide.md\"}"],
                        "unresolved": [],
                    }
                ]
            }

        registry.register(
            {"type": "function", "function": {"name": "explore", "parameters": {"type": "object", "properties": {}}}},
            fake_explore,
        )
        res, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["dirA/guide.md", "dirB/guide.md"],
            deferred_versions={"dirA/guide.md": "v1", "dirB/guide.md": "v1"},
        )
        self.assertEqual(res["coveredFiles"], ["dirA/guide.md"])
        by_ref = {r["ref"]: r for r in run["contextResources"]}
        self.assertTrue(by_ref["skill:s1:dirA/guide.md"]["hasSummary"])
        self.assertFalse(by_ref["skill:s1:dirB/guide.md"]["hasSummary"])

    async def test_t14_completed_status_with_partial_reads_leaves_unread_uncovered(self):
        from dv_agent.reference_router import maybe_auto_explore_references

        run = {"runId": "r-p05-t14", "profileId": "p1", "v3Metrics": {}}
        registry = ToolRegistry()
        calls = []

        async def fake_explore(args):
            calls.append(args)
            if len(calls) == 1:
                # Model reports "complete" even though only doc1.md was actually read!
                return {
                    "results": [
                        {
                            "id": "auto-explore-refs",
                            "status": "complete",
                            "findings": ["doc1.md 包含完整的配置字段与限制说明"],
                            "sources": [{"tool": "skill_read", "location": {"id": "s1", "file": "doc1.md"}}],
                            "verifiedReads": [{"skillId": "s1", "path": "doc1.md", "ref": "skill:s1:doc1.md", "version": "v1"}],
                            "unresolved": [],
                        }
                    ]
                }
            # Second call should only need to read doc2.md!
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "complete",
                        "findings": ["doc2.md 包含错误码与重试策略"],
                        "sources": [{"tool": "skill_read", "location": {"id": "s1", "file": "doc2.md"}}],
                        "verifiedReads": [{"skillId": "s1", "path": "doc2.md", "ref": "skill:s1:doc2.md", "version": "v1"}],
                        "unresolved": [],
                    }
                ]
            }

        registry.register(
            {"type": "function", "function": {"name": "explore", "parameters": {"type": "object", "properties": {}}}},
            fake_explore,
        )
        res1, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["doc1.md", "doc2.md"],
            deferred_versions={"doc1.md": "v1", "doc2.md": "v1"},
        )
        self.assertEqual(res1["coveredFiles"], ["doc1.md"])
        by_ref = {r["ref"]: r for r in run["contextResources"]}
        self.assertTrue(by_ref["skill:s1:doc1.md"]["hasSummary"])
        self.assertFalse(by_ref["skill:s1:doc2.md"]["hasSummary"])

        # Subsequent request for [doc1.md, doc2.md] must NOT falsely hit full cache;
        # it should only fetch missing doc2.md and preserve doc1.md!
        res2, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["doc1.md", "doc2.md"],
            deferred_versions={"doc1.md": "v1", "doc2.md": "v1"},
        )
        self.assertEqual(len(calls), 2)
        self.assertNotIn("doc1.md", calls[1]["tasks"][0]["prompt"])
        self.assertIn("doc2.md", calls[1]["tasks"][0]["prompt"])
        self.assertEqual(set(res2["coveredFiles"]), {"doc1.md", "doc2.md"})

    async def test_t15_model_fabricated_source_refs_produce_zero_coverage(self):
        from dv_agent.reference_router import maybe_auto_explore_references

        run = {"runId": "r-p05-t15", "profileId": "p1", "v3Metrics": {}}
        registry = ToolRegistry()

        async def fake_explore(_args):
            # Model fabricates findings and sourceRefs, but runtime sources/verifiedReads are empty!
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "complete",
                        "findings": ["secret.md 中定义了所有内部字段与限制"],
                        "sourceRefs": ["skill_read:{\"id\":\"s1\",\"file\":\"secret.md\"}"],
                        "sources": [],
                        "verifiedReads": [],
                        "unresolved": [],
                    }
                ]
            }

        registry.register(
            {"type": "function", "function": {"name": "explore", "parameters": {"type": "object", "properties": {}}}},
            fake_explore,
        )
        res, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["secret.md"],
            deferred_versions={"secret.md": "v1"},
        )
        self.assertEqual(res["coveredFiles"], [])
        by_ref = {r["ref"]: r for r in run["contextResources"]}
        self.assertFalse(by_ref["skill:s1:secret.md"]["hasSummary"])

    async def test_t16_cached_resource_version_change_invalidates_cache(self):
        from dv_agent.reference_router import maybe_auto_explore_references

        run = {"runId": "r-p05-t16", "profileId": "p1", "v3Metrics": {}}
        registry = ToolRegistry()
        explore_calls = 0

        async def fake_explore(_args):
            nonlocal explore_calls
            explore_calls += 1
            ver = "v1" if explore_calls == 1 else "v2"
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "complete",
                        "findings": [f"spec.md ({ver}) 定义了核心协议与约束条件"],
                        "sources": [{"tool": "skill_read", "location": {"id": "s1", "file": "spec.md"}}],
                        "verifiedReads": [{"skillId": "s1", "path": "spec.md", "ref": "skill:s1:spec.md", "version": ver}],
                        "unresolved": [],
                    }
                ]
            }

        registry.register(
            {"type": "function", "function": {"name": "explore", "parameters": {"type": "object", "properties": {}}}},
            fake_explore,
        )
        res1, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["spec.md"],
            deferred_versions={"spec.md": "v1"},
        )
        self.assertEqual(explore_calls, 1)
        self.assertEqual(res1["coveredFiles"], ["spec.md"])

        # Same version v1 -> cache hit (0 new explore calls)
        res_hit, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["spec.md"],
            deferred_versions={"spec.md": "v1"},
        )
        self.assertEqual(explore_calls, 1)
        self.assertTrue(res_hit.get("reused"))

        # Version changes to v2 -> cache invalidated, must re-explore!
        res2, _ = await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["spec.md"],
            deferred_versions={"spec.md": "v2"},
        )
        self.assertEqual(explore_calls, 2)
        self.assertFalse(res2.get("reused", False))
        self.assertEqual(res2["coveredFiles"], ["spec.md"])


if __name__ == "__main__":
    unittest.main()
