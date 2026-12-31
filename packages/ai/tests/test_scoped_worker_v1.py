"""Acceptance test suite for ScopedWorker V1 refactoring (Section 11.1)."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dv_agent.compact import estimate_text_tokens
from dv_agent.context_resources import (
    is_valid_resource_summary,
    mark_resource_summarized,
    register_context_resource,
)
from dv_agent.convergence import (
    WORKER_EPHEMERAL_REVIEW_THRESHOLD,
    WORKER_RUN_SCOPED_REVIEW_THRESHOLD,
    bootstrap_convergence_state,
    evaluate_convergence,
    resolve_convergence_profile,
)
from dv_agent.errors import AppError, BudgetExceeded
from dv_agent.execution import ExecutionLedger, empty_notes
from dv_agent.explore import EXPLORE_COMPACT_RECEIPT_MAX_TOKENS, handoff
from dv_agent.info_gain import evaluate_batch_info_gain, normalize_tool_facts
from dv_agent.parallel import build_worker_registry, register_parallel_tool, run_parallel_tasks
from dv_agent.reference_router import maybe_auto_explore_references
from dv_agent.runtime import RunContext
from dv_agent.scoped_worker import (
    MAX_SUSPENDED_WORKERS,
    build_scoped_worker_registry,
    get_worker_pool,
    release_all_workers,
)
from dv_agent.tool_executor import ToolExecutionService
from dv_agent.tool_registry import ToolRegistry, register_tool_result_read


class ScopedWorkerV1AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_explore_handoff_preserves_findings_and_handles_storage_failure(self):
        long_findings = [f"核心结论 {i}: " + ("细节说明" * 40) for i in range(45)]
        long_constraints = ["必须保持只读隔离", "禁止修改未授权资源"]
        sources = [{"tool": "skill_read", "origin": "builtin", "method": "skill_read", "location": {"id": "s1", "file": f"doc{i}.md"}} for i in range(1, 6)]
        raw_output = json.dumps({
            "findings": long_findings,
            "constraints": long_constraints,
            "alternatives": ["次要备选方案" * 50],
            "sources": [1, 2, 3],
            "gaps": [],
        }, ensure_ascii=False)
        self.assertGreater(estimate_text_tokens(raw_output), 4000)

        saved_calls = []

        async def host_ok(method, payload):
            saved_calls.append((method, payload))
            return {"ref": "ref-explore-full-1"}

        parent = SimpleNamespace(
            run={"runId": "run-parent-1", "v3Metrics": {}},
            runtime=SimpleNamespace(host=host_ok),
        )
        entry = {}
        res = await handoff({"id": "exp-1", "output": raw_output}, list(sources), parent, entry)
        self.assertEqual(len(saved_calls), 1)
        self.assertEqual(res["resultRef"], "ref-explore-full-1")
        self.assertTrue(res["findings"], "Oversized explore handoff must preserve key findings")
        self.assertTrue(res["constraints"], "Oversized explore handoff must preserve constraints")
        self.assertNotIn("read_full_result", res["gaps"])
        self.assertIn("ref-explore-full-1", res["sourceRefs"])
        self.assertLessEqual(estimate_text_tokens(json.dumps(res, ensure_ascii=False)), EXPLORE_COMPACT_RECEIPT_MAX_TOKENS + 80)

        # Storage failure must keep safe inline findings/constraints, mark storageFailed, and never return fake ref.
        async def host_fail(_method, _payload):
            raise RuntimeError("disk full")

        parent_fail = SimpleNamespace(
            run={"runId": "run-parent-2", "v3Metrics": {}},
            runtime=SimpleNamespace(host=host_fail),
        )
        res_fail = await handoff({"id": "exp-2", "output": raw_output}, list(sources), parent_fail, {})
        self.assertTrue(res_fail.get("storageFailed"))
        self.assertNotIn("resultRef", res_fail)
        self.assertTrue(res_fail["findings"])
        self.assertIn("result_storage_failed", res_fail["gaps"])

    def test_empty_and_placeholder_summaries_never_mark_has_summary_true(self):
        for bad in ("", "   ", "read_full_result", "已探索 a.md", "已隔离探索 refs/guide.md", "guide.md", "{}", "[]"):
            self.assertFalse(is_valid_resource_summary(bad), f"Expected invalid summary: {bad!r}")
        self.assertTrue(is_valid_resource_summary("支持只读查询，单次最多返回 100 条记录"))

        run = {"runId": "r-sum"}
        e1 = register_context_resource(run, ref="skill:s1:a.md", role="reference", summary="", has_summary=True)
        self.assertFalse(e1["hasSummary"])
        e2 = register_context_resource(run, ref="skill:s1:b.md", role="reference", summary="已隔离探索 b.md", has_summary=True)
        self.assertFalse(e2["hasSummary"])
        self.assertFalse(mark_resource_summarized(run, "skill:s1:b.md", "read_full_result"))
        self.assertFalse(e2["hasSummary"])
        self.assertTrue(mark_resource_summarized(run, "skill:s1:b.md", "包含核心字段 schema 与 3 条硬约束"))
        self.assertTrue(e2["hasSummary"])

    async def test_partial_auto_explore_only_marks_covered_files_and_validates_cache(self):
        run = {"runId": "r-partial", "profileId": "p1", "v3Metrics": {}}
        registry = ToolRegistry()
        explore_calls = 0

        async def fake_explore(_args):
            nonlocal explore_calls
            explore_calls += 1
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "partial",
                        "findings": ["doc_a.md 定义了参数 schema 与只读限制"],
                        "sources": [{"tool": "skill_read", "location": {"id": "s1", "file": "doc_a.md"}}],
                        "verifiedReads": [{"skillId": "s1", "path": "doc_a.md", "ref": "skill:s1:doc_a.md", "version": "v1"}],
                        "sourceRefs": ["skill_read:{\"file\":\"doc_a.md\"}"],
                        "unresolved": ["doc_b.md 尚未读取"],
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
            deferred_files=["doc_a.md", "doc_b.md"],
            deferred_versions={"doc_a.md": "v1", "doc_b.md": "v1"},
        )
        self.assertEqual(res1["status"], "partial")
        self.assertEqual(res1["coveredFiles"], ["doc_a.md"])
        by_ref = {r["ref"]: r for r in run["contextResources"]}
        self.assertTrue(by_ref["skill:s1:doc_a.md"]["hasSummary"])
        self.assertFalse(by_ref["skill:s1:doc_b.md"]["hasSummary"])

        # Re-requesting both files when doc_b.md was NOT covered must not claim a false cache hit.
        await maybe_auto_explore_references(
            run=run,
            registry=registry,
            skill_id="s1",
            deferred_files=["doc_a.md", "doc_b.md"],
            deferred_versions={"doc_a.md": "v1", "doc_b.md": "v1"},
        )
        self.assertEqual(explore_calls, 2)

    def test_worker_convergence_thresholds_are_differentiated_from_main(self):
        main_run = {"runId": "main", "userGoal": "分析项目", "taskState": empty_notes(), "v3Metrics": {}}
        eph_run = {"runId": "w1", "parentRunId": "main", "workerLifecycle": "ephemeral", "userGoal": "读取资料", "taskState": empty_notes(), "v3Metrics": {}}
        rs_run = {"runId": "w2", "parentRunId": "main", "workerLifecycle": "run_scoped", "userGoal": "深度分析", "taskState": empty_notes(), "v3Metrics": {}}

        self.assertEqual(resolve_convergence_profile(main_run)["reviewThreshold"], 6)
        self.assertEqual(resolve_convergence_profile(eph_run)["reviewThreshold"], WORKER_EPHEMERAL_REVIEW_THRESHOLD)
        self.assertEqual(resolve_convergence_profile(rs_run)["reviewThreshold"], WORKER_RUN_SCOPED_REVIEW_THRESHOLD)

        # Distinct reads in a worker are bounded by local request budget rather than premature exploration hard-stops.
        bootstrap_convergence_state(eph_run, user_text="读取资料")
        for idx in range(1, 4):
            facts = normalize_tool_facts("read_doc", {"page": idx}, {"ok": True, "text": f"content {idx}"}, call_id=f"c{idx}")
            ig = evaluate_batch_info_gain(eph_run, facts)
            conv = evaluate_convergence(eph_run, info_gain_report=ig)
            self.assertFalse(conv["shouldConverge"])
            self.assertEqual(conv["decision"]["action"], "continue")

        # Repeated duplicate reads in a worker still converge via objective stagnation (no_info_gain_converged).
        stalled_conv = None
        for idx in range(1, 5):
            dup = normalize_tool_facts("read_doc", {"page": 1}, {"ok": True, "text": "content 1"}, call_id=f"dup_{idx}")
            ig = evaluate_batch_info_gain(eph_run, dup)
            stalled_conv = evaluate_convergence(eph_run, info_gain_report=ig)
        self.assertTrue(stalled_conv["shouldConverge"])
        self.assertEqual(stalled_conv["decision"]["reason"], "no_info_gain_converged")

    def test_explicit_empty_allowed_tools_and_forbidden_tools_enforced(self):
        reg = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        for name, cls in (
            ("web_fetch", "readonly"),
            ("tool_result_read", "readonly"),
            ("explore", "readonly"),
            ("parallel_tasks", "readonly"),
            ("ask_user", "readonly"),
            ("write_file", "side_effect"),
        ):
            reg.register({"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}}, noop, classification=cls)

        # Explicit empty set -> zero tools (never falls back to all readonly tools).
        empty_reg = build_scoped_worker_registry(reg, allowed_tools=frozenset())
        self.assertEqual(set(empty_reg.entries.keys()), set())

        # Unspecified allowed_tools -> readonly tools excluding forbidden ones.
        default_reg = build_scoped_worker_registry(reg, allowed_tools=None)
        self.assertEqual(set(default_reg.entries.keys()), {"web_fetch", "tool_result_read"})

    async def test_worker_resource_access_isolation_blocks_unauthorized_refs(self):
        reg = ToolRegistry()
        own_refs: set[str] = {"own-ref-1"}
        worker_run = {
            "runId": "child-1",
            "parentRunId": "parent-1",
            "_authorizedRefs": {"auth-ref-1"},
            "_ownResultRefs": own_refs,
        }

        async def fake_host(method, payload, **_kw):
            self.assertEqual(method, "toolResult.read")
            return {"content": f"body-of-{payload['ref']}", "hasMore": False}

        register_tool_result_read(reg, worker_run, fake_host)
        scoped = build_worker_registry(reg, authorized_refs={"auth-ref-1"}, own_refs=own_refs)

        # Authorized parent ref -> allowed
        r1 = await scoped.call("tool_result_read", {"ref": "auth-ref-1"})
        self.assertIn("body-of-auth-ref-1", r1["content"])
        # Worker's own offloaded ref -> allowed
        r2 = await scoped.call("tool_result_read", {"ref": "own-ref-1"})
        self.assertIn("body-of-own-ref-1", r2["content"])
        # Foreign/unauthorized ref -> denied before hitting host
        with self.assertRaises(AppError) as err:
            await scoped.call("tool_result_read", {"ref": "secret-parent-ref"})
        self.assertEqual(err.exception.code, "RESOURCE_ACCESS_DENIED")

    async def test_run_scoped_suspend_resume_cache_hit_version_change_permission_shrink_and_lru(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {
            "runId": "run-resume-1",
            "profileId": "p1",
            "workspaceId": "ws1",
            "tabId": "t1",
            "_ownResultRefs": {"ref-doc-1"},
            "contextResources": [{"ref": "ref-doc-1", "version": "v1", "sourceCallId": "call-doc-1"}],
        }
        ledger = ExecutionLedger(parent_run, settings)
        reg = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "read_a", "parameters": {"type": "object", "properties": {}}}}, noop, classification="readonly")
        reg.register({"type": "function", "function": {"name": "read_b", "parameters": {"type": "object", "properties": {}}}}, noop, classification="readonly")

        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings=settings),
            execution=ledger,
            model=None,
            checkpoint=None,
            active_tool_call_id="call_parent_1",
        )
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": []}, {"id": "m1", "model": "m1", "reasoningEffort": "high"}, "k", reg, parent_rt)

        exec_calls = []

        class RecordingExecutor:
            async def execute(self, child):
                exec_calls.append({
                    "workerId": child.run["workerId"],
                    "effort": child.model.get("reasoningEffort"),
                    "tools": sorted(child.tools.entries.keys()),
                    "msgCount": len(child.chat["messages"]),
                })
                b = child.runtime.execution
                b.check(model=True)
                rec = b.model_record()
                b.begin(rec, "model")
                b.finish(rec, "succeeded")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": f"result #{len(exec_calls)}"})

        # 1. Create run_scoped worker inheriting parent reasoningEffort ("high", NOT forced to "low").
        res1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "t1", "prompt": "分析 doc 1", "lifecycle": "run_scoped", "contextRefs": ["ref-doc-1"]}]},
            executor_cls=RecordingExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        r1 = res1["results"][0]
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["resumable"])
        wid = r1["workerId"]
        self.assertEqual(exec_calls[-1]["effort"], "high")
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual(ledger.total_model_requests(), 1)

        # 2. Resume with NO changes (same objective, same ref version v1) -> 0 new model calls!
        res2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "t2", "prompt": "分析 doc 1", "resumeWorkerId": wid, "contextRefs": ["ref-doc-1"]}]},
            executor_cls=RecordingExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res2.get("allCached"))
        self.assertTrue(res2["results"][0].get("cached"))
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual(ledger.total_model_requests(), 1)

        # 3. Resource version changes (v1 -> v2) -> resumes & executes, cumulative budget NOT reset.
        parent_run["contextResources"][0]["version"] = "v2"
        res3 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "t3", "prompt": "分析 doc 1", "resumeWorkerId": wid, "contextRefs": ["ref-doc-1"]}]},
            executor_cls=RecordingExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res3["results"][0]["ok"])
        self.assertEqual(len(exec_calls), 2)
        self.assertEqual(exec_calls[-1]["workerId"], wid)
        self.assertGreater(exec_calls[-1]["msgCount"], 1)
        self.assertEqual(ledger.total_model_requests(), 2)
        self.assertEqual(parent_run["descendantMetrics"]["modelRequests"], 2)

        # 4. Permission shrinkage: remove read_b from parent registry -> worker recreated without read_b.
        reg.entries.pop("read_b")
        res4 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "t4", "prompt": "继续分析", "resumeWorkerId": wid, "contextRefs": ["ref-doc-1"]}]},
            executor_cls=RecordingExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res4["results"][0]["ok"])
        self.assertEqual(exec_calls[-1]["tools"], ["read_a"])
        self.assertNotEqual(res4["results"][0]["workerId"], wid)

        # 5. LRU eviction when exceeding MAX_SUSPENDED_WORKERS (3).
        for idx in range(MAX_SUSPENDED_WORKERS + 1):
            await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": f"lru-{idx}", "prompt": f"p-{idx}", "lifecycle": "run_scoped"}]},
                executor_cls=RecordingExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        pool = get_worker_pool(parent_rt)
        self.assertLessEqual(len(pool), MAX_SUSPENDED_WORKERS)

        # 6. Parent cleanup releases all suspended workers.
        release_all_workers(parent_rt)
        self.assertEqual(len(pool), 0)

    async def test_as_completed_aggregation_preserves_original_task_order(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {"runId": "run-order", "tabId": "t1"}
        ledger = ExecutionLedger(parent_run, settings)
        parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": []}, {"id": "m1"}, "k", ToolRegistry(), parent_rt)

        class StaggeredExecutor:
            async def execute(self, child):
                if "slow" in child.user_text:
                    await asyncio.sleep(0.05)
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": f"out:{child.user_text}"})

        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "first", "prompt": "slow"}, {"id": "second", "prompt": "fast"}]},
            executor_cls=StaggeredExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual([r["id"] for r in res["results"]], ["first", "second"])
        self.assertEqual(res["results"][0]["output"], "out:slow")
        self.assertEqual(res["results"][1]["output"], "out:fast")

    async def test_cache_hit_resume_does_not_consume_parallel_dispatch_quota(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 20}}
        parent_run = {
            "runId": "run-quota",
            "tabId": "t1",
            "_ownResultRefs": {"r1"},
            "contextResources": [{"ref": "r1", "version": "v1", "sourceCallId": "call-r1"}],
        }
        ledger = ExecutionLedger(parent_run, settings)
        parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
        parent_ctx = RunContext(parent_run, {"id": "c1", "messages": []}, {"id": "m1"}, "k", ToolRegistry(), parent_rt)
        session = SimpleNamespace(context=parent_ctx, execution=ledger)

        class QuickExecutor:
            async def execute(self, child):
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "ok"})

        async def runner(ctx, args):
            return await run_parallel_tasks(ctx, args, executor_cls=QuickExecutor, registry_cls=ToolRegistry, context_cls=RunContext)

        reg = ToolRegistry()
        register_parallel_tool(reg, session, runner)

        r1 = await reg.call("parallel_tasks", {"tasks": [{"id": "a", "prompt": "check", "lifecycle": "run_scoped", "contextRefs": ["r1"]}]})
        self.assertEqual(ledger.parallel_calls, 1)
        wid = r1["results"][0]["workerId"]

        # Unchanged resume -> cache hit -> parallel_calls remains 1!
        r2 = await reg.call("parallel_tasks", {"tasks": [{"id": "b", "prompt": "check", "resumeWorkerId": wid, "contextRefs": ["r1"]}]})
        self.assertTrue(r2["results"][0].get("cached"))
        self.assertEqual(ledger.parallel_calls, 1)

    async def test_final_reply_blocks_all_tools_and_preserves_kv_prefix_with_tool_choice_none(self):
        from dv_agent.runtime import AgentExecutor

        registry = ToolRegistry()
        writes = []

        async def write_artifact(args):
            writes.append(args)
            return {"ok": True}

        registry.register(
            {"type": "function", "function": {"name": "artifact_write", "parameters": {"type": "object", "properties": {}}}},
            write_artifact,
            classification="side_effect",
        )
        seen_tools = []
        seen_choices = []

        async def complete(config, key, messages, tools, delta, **kwargs):
            seen_tools.append([t["function"]["name"] for t in tools])
            seen_choices.append(kwargs.get("tool_choice"))
            if len(seen_tools) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "artifact_write", "arguments": "{}"}}]}
            # Even on final_reply with deliverables present, model gets tool_choice="none" and full tools prefix.
            return {"role": "assistant", "content": "阶段性总结：已完成数据整理。"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": [], "executionLimits": {"maxModelRequests": 2, "maxActiveMs": 60000}}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {
            "runId": "r-final-kv",
            "tabId": "t1",
            "deliverables": [{"id": "d1", "requirement": "报告", "required": True}],
        }
        chat = {"id": "c-final-kv", "messages": [{"role": "user", "content": "写报告"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "", registry, rt))
        self.assertEqual(len(writes), 1)
        self.assertEqual(seen_tools[0], ["artifact_write"])
        self.assertEqual(seen_tools[1], ["artifact_write"])
        self.assertEqual(seen_choices[1], "none")
        self.assertIn("阶段性总结", chat["messages"][-1]["content"])

    async def test_exploration_converged_without_unmet_contracts_completes_successfully(self):
        from dv_agent.state_machine import PlanExecuteStateMachine
        from dv_agent.execution import ExecutionLedger

        run = {
            "runId": "r-diag",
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
            "id": "c-diag",
            "messages": [
                {"role": "user", "content": "为什么没有居中"},
                {"role": "assistant", "content": "原因已定位：全局 * { margin: 0 } 覆盖了 dialog 的 margin: auto。", "runId": "r-diag"},
            ],
            "traces": [],
        }
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=AsyncMock(), event=AsyncMock())
        ctx = RunContext(run, chat, {}, "", ToolRegistry(), rt)
        sm = PlanExecuteStateMachine(ctx, ExecutionLedger(run, {}))
        ok = sm._apply_completion_decision(failed=False, require_answer=True)
        self.assertTrue(ok)
        self.assertEqual(run["executionOutcome"], "completed")

    async def test_offload_outline_includes_compact_item_summaries_for_batch_results(self):
        from dv_agent.tool_executor import _build_offload_outline

        payload = {
            "results": [
                {
                    "id": "w1",
                    "workerId": "worker_1",
                    "ok": True,
                    "status": "partial",
                    "partial": True,
                    "stopReason": "budget_requests",
                    "output": "核心发现：2026年1-11月数据已核实。" + ("明细" * 2000),
                },
                {
                    "id": "w2",
                    "workerId": "worker_2",
                    "ok": True,
                    "status": "completed",
                    "output": "人口数据结论：总量稳定。" + ("细节" * 2000),
                },
            ]
        }
        raw = json.dumps(payload, ensure_ascii=False)
        outline = _build_offload_outline(
            tool_name="parallel_tasks",
            ref="ref-batch-1",
            text=raw,
            parsed=payload,
            total_chars=len(raw),
            inline_limit=12000,
        )
        self.assertIn("itemSummaries", outline)
        self.assertEqual(len(outline["itemSummaries"]), 2)
        self.assertEqual(outline["itemSummaries"][0]["id"], "w1")
        self.assertEqual(outline["itemSummaries"][0]["status"], "partial")
        self.assertEqual(outline["itemSummaries"][0]["stopReason"], "budget_requests")
        self.assertIn("核心发现", outline["itemSummaries"][0]["summary"])
        self.assertLessEqual(len(outline["itemSummaries"][0]["summary"]), 505)

    async def test_fallback_incomplete_worker_emits_standard_receipt_fields(self):
        from dv_agent.parallel import fallback_incomplete_worker
        import time

        entry = {"id": "t1", "status": "running"}
        res = await fallback_incomplete_worker(
            parent_rt=SimpleNamespace(model=None),
            worker_model={},
            api_key="",
            worker_chat={"messages": []},
            item_id="t1",
            entry=entry,
            started_mono=time.monotonic(),
            sync_parent=AsyncMock(),
            reason="达到局部预算上限",
            activity_on_synth="部分完成",
            activity_on_fail="失败",
            existing_answer="已核实部分结论",
            ledger=None,
            stop_reason="budget_requests",
        )
        self.assertEqual(res["status"], "partial")
        self.assertEqual(res["stopReason"], "budget_requests")
        self.assertEqual(res["summary"], "已核实部分结论")
        self.assertEqual(res["unresolved"], ["达到局部预算上限"])
        self.assertFalse(res["resumable"])


if __name__ == "__main__":
    unittest.main()
