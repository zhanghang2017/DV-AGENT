"""Acceptance tests T31 - T40 and Stage-1 revision regression tests for ScopedWorker V1."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.explore import register_explore
from dv_agent.parallel import register_parallel_tool, run_parallel_tasks
from dv_agent.reference_router import maybe_auto_explore_references
from dv_agent.runtime import RunContext, RunSession, TaskRuntime
from dv_agent.scoped_worker import collect_trusted_parent_refs, record_trusted_result_ref
from dv_agent.skill_workflow import load_skill
from dv_agent.tool_executor import ToolExecutionService
from dv_agent.tool_registry import ToolRegistry, register_tool_result_read
from dv_agent.workspace_tools import register_workspace_tools


class SkillWholeFileAndAutoDelegationTests(unittest.IsolatedAsyncioTestCase):
    """T31 - T40: Whole-file Skill loading, automatic ScopedWorker delegation, contracts, and offload metadata."""

    async def test_t31_small_skill_loads_in_full_on_main_without_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "small-skill"
            skill_dir.mkdir()
            skill_text = "# Small Skill\nComplete instructions for main agent."
            (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")

            reg = ToolRegistry()
            explore_calls: list[dict] = []

            async def mock_explore(payload):
                explore_calls.append(payload)
                return {"results": []}

            reg.register(
                {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            run: dict = {"runId": "r-t31", "profileId": "p1", "metrics": {"toolCalls": 0}}
            chat: dict = {"id": "c-t31", "messages": [], "traces": []}
            ctx = SimpleNamespace(chat=chat, model={"contextWindow": 128000}, user_text="执行小技能")
            session = SimpleNamespace(context=ctx, checkpoint=lambda: asyncio.sleep(0))
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-small", "name": "small", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, session, run, lambda *_a, **_k: {}, config)

            out = await reg.call("skill_read", {"id": "s-small", "file": "SKILL.md"})
            self.assertEqual(out, skill_text)
            self.assertEqual(len(explore_calls), 0)
            res_entry = next(r for r in run.get("contextResources", []) if r.get("ref") == "skill:s-small:SKILL.md")
            self.assertTrue(res_entry.get("loadedInFull"))

    async def test_t32_large_skill_exceeding_main_capacity_auto_delegates_to_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "large-skill"
            skill_dir.mkdir()
            large_text = "# Large Skill\n" + ("Detailed rule line.\n" * 1200)
            (skill_dir / "SKILL.md").write_text(large_text, encoding="utf-8")
            ver = hashlib.sha256(large_text.encode("utf-8")).hexdigest()[:16]

            reg = ToolRegistry()
            explore_calls: list[dict] = []

            async def mock_explore(payload):
                explore_calls.append(payload)
                return {
                    "results": [
                        {
                            "id": payload["tasks"][0]["id"],
                            "status": "complete",
                            "findings": ["完整读取了大型 SKILL.md 并提炼出核心规则"],
                            "constraints": ["必须遵循规则 A"],
                            "sourceRefs": ["skill:s-large:SKILL.md"],
                            "verifiedReads": [{"skillId": "s-large", "path": "SKILL.md", "version": ver}],
                            "gaps": [],
                        }
                    ]
                }

            reg.register(
                {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            run: dict = {"runId": "r-t32", "profileId": "p1", "metrics": {"toolCalls": 0}}
            chat: dict = {"id": "c-t32", "messages": [], "traces": []}
            # Small context window (8K tokens -> reserve 4K -> 4K * 3 = 12,000 chars available < len(large_text))
            ctx = SimpleNamespace(chat=chat, model={"contextWindow": 8000}, user_text="分析大型技能约束")
            session = SimpleNamespace(context=ctx, checkpoint=lambda: asyncio.sleep(0))
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-large", "name": "large", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, session, run, lambda *_a, **_k: {}, config)

            out = await reg.call("skill_read", {"id": "s-large", "file": "SKILL.md"})
            self.assertIsInstance(out, dict)
            self.assertTrue(out.get("budgetLimited"))
            self.assertTrue(out.get("capacityExceeded"))
            self.assertFalse(out.get("fullFileLoaded"))
            self.assertTrue(out.get("summaryGenerated"))
            self.assertEqual(len(explore_calls), 1)
            self.assertIn("分析大型技能约束", explore_calls[0]["tasks"][0]["prompt"])
            self.assertIn("skill:s-large", explore_calls[0]["tasks"][0]["refs"])
            self.assertIn("核心规则", out["exploration"]["summary"])

            # Also verify startup preload path (_load_startup_skill) auto-delegates when large Skill exceeds main capacity.
            rt = TaskRuntime(config, None, None, AsyncMock(return_value={}), AsyncMock(), AsyncMock(), None)
            skill_def = load_skill({"id": "s-large", "name": "large", "directory": str(skill_dir), "enabled": True})
            startup_run = {"runId": "r-t32-start", "profileId": "p1", "tabId": "t1", "metrics": {"systemPreloads": 0, "toolCalls": 0}}
            startup_chat = {"id": "c-t32-start", "messages": [], "traces": []}
            startup_ctx = RunContext(
                startup_run,
                startup_chat,
                {"contextWindow": 8000},
                "k",
                reg,
                SimpleNamespace(),
                skill=skill_def,
                user_text="启动加载大型技能",
            )
            await rt._load_startup_skill(startup_ctx)
            self.assertEqual(len(explore_calls), 2)
            tool_msg = startup_chat["messages"][-1]
            parsed = json.loads(tool_msg["content"])
            self.assertFalse(parsed["fullFileLoaded"])
            self.assertTrue(parsed["summaryGenerated"])

    async def test_t33_skill_reference_file_over_budget_reads_full_file_in_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "ref-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Entry\n", encoding="utf-8")
            ref_text = "# Reference Spec\n" + ("Spec line with exact values.\n" * 600)
            (skill_dir / "spec.md").write_text(ref_text, encoding="utf-8")
            ver = hashlib.sha256(ref_text.encode("utf-8")).hexdigest()[:16]

            reg = ToolRegistry()
            worker_read_contents: list[str] = []

            async def mock_explore(payload):
                # Simulate Worker reading the full file via skill_read in its own independent run
                worker_run = {"runId": "r-t33:worker:1", "parentRunId": "r-t33", "exploration": True, "metrics": {"toolCalls": 0}}
                worker_ctx = SimpleNamespace(chat={"messages": [], "traces": []}, model={"contextWindow": 128000}, user_text="")
                worker_reg = ToolRegistry()
                register_workspace_tools(
                    worker_reg,
                    SimpleNamespace(
                        context=worker_ctx,
                        checkpoint=lambda: asyncio.sleep(0),
                        allowed_skills={"s-ref"},
                        explore_catalog=lambda: {"s-ref": {"id": "s-ref", "name": "ref", "directory": str(skill_dir), "enabled": True}},
                    ),
                    worker_run,
                    lambda *_a, **_k: {},
                    SimpleNamespace(settings={"skills": [{"id": "s-ref", "name": "ref", "directory": str(skill_dir), "enabled": True}]}),
                )
                full_doc = await worker_reg.call("skill_read", {"id": "s-ref", "file": "spec.md"})
                worker_read_contents.append(full_doc)
                return {
                    "results": [
                        {
                            "id": payload["tasks"][0]["id"],
                            "status": "complete",
                            "findings": [f"完整读取 spec.md 共 {len(full_doc)} 字符"],
                            "sourceRefs": ["skill:s-ref:spec.md"],
                            "verifiedReads": [{"skillId": "s-ref", "path": "spec.md", "version": ver}],
                            "gaps": [],
                        }
                    ]
                }

            reg.register(
                {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            run: dict = {
                "runId": "r-t33",
                "profileId": "p1",
                "metrics": {"toolCalls": 0},
                "_refReadTracker": {"profileId": "p1", "totalChars": 45000},
            }
            ctx = SimpleNamespace(chat={"messages": [], "traces": []}, model={"contextWindow": 128000}, user_text="分析参考规范")
            register_workspace_tools(
                reg,
                SimpleNamespace(context=ctx, checkpoint=lambda: asyncio.sleep(0)),
                run,
                lambda *_a, **_k: {},
                SimpleNamespace(settings={"skills": [{"id": "s-ref", "name": "ref", "directory": str(skill_dir), "enabled": True}]}),
            )

            out = await reg.call("skill_read", {"id": "s-ref", "file": "spec.md"})
            self.assertIsInstance(out, dict)
            self.assertTrue(out.get("budgetLimited"))
            self.assertFalse(out.get("fullFileLoaded"))
            self.assertEqual(len(worker_read_contents), 1, msg=f"out={out}")
            self.assertEqual(worker_read_contents[0], ref_text)
            self.assertTrue(out.get("summaryGenerated"))

    async def test_t34_skill_range_and_query_params_rejected_and_tool_result_read_blocks_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "slice-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Slice Skill\nLine 1\nLine 2\n", encoding="utf-8")

            reg = ToolRegistry()
            run: dict = {"runId": "r-t34", "profileId": "p1", "metrics": {"toolCalls": 0}}
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-slice", "name": "slice", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, SimpleNamespace(context=None), run, lambda *_a, **_k: {}, config)

            # Schema no longer exposes offset/limit/query
            schema_props = reg.entries["skill_read"][0]["function"]["parameters"]["properties"]
            for forbidden_key in ("offset", "limit", "query"):
                self.assertNotIn(forbidden_key, schema_props)

            # Legacy slicing calls return clear compatibility error and never return a slice
            for bad_args in (
                {"id": "s-slice", "file": "SKILL.md", "offset": 0, "limit": 10},
                {"id": "s-slice", "file": "SKILL.md", "limit": 5},
                {"id": "s-slice", "file": "SKILL.md", "query": "Line"},
            ):
                with self.assertRaises(AppError) as ctx_err:
                    await reg.call("skill_read", bad_args)
                self.assertEqual(ctx_err.exception.code, "INVALID_TOOL_ARGS")
                self.assertIn("完整文件", str(ctx_err.exception))

            # tool_result_read cannot be used to bypass Skill completeness
            async def fake_host(method, _payload, **_kw):
                if method == "toolResult.read":
                    return {"tool": "skill_read", "content": "partial skill text", "hasMore": True}
                return {}

            register_tool_result_read(reg, run, fake_host)
            with self.assertRaises(AppError) as ctx_bypass:
                await reg.call("tool_result_read", {"ref": "ref-skill-bypass", "offset": 0, "limit": 100})
            self.assertEqual(ctx_bypass.exception.code, "INVALID_ARGUMENT")

    async def test_t35_multi_file_over_budget_allocates_whole_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "multi-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Entry\n", encoding="utf-8")
            a_text = "# A\n" + ("A" * 10000)
            b_text = "# B\n" + ("B" * 10000)
            (skill_dir / "a.md").write_text(a_text, encoding="utf-8")
            (skill_dir / "b.md").write_text(b_text, encoding="utf-8")

            reg = ToolRegistry()
            run: dict = {"runId": "r-t35", "profileId": "p1", "metrics": {"toolCalls": 0}}
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-multi", "name": "multi", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, SimpleNamespace(context=None), run, lambda *_a, **_k: {}, config)

            out = await reg.call("skill_read", {"id": "s-multi", "files": ["a.md", "b.md"]})
            # a.md fits within 16K per-call limit in full; b.md is deferred as a whole file (never truncated)
            self.assertEqual(out["files"]["a.md"], a_text)
            self.assertNotIn("b.md", out["files"])
            self.assertEqual(out["deferredFiles"], ["b.md"])

            # ToolExecutor serialization never truncates or offloads skill_read results
            executor = ToolExecutionService()
            ledger = ExecutionLedger(run, {"executionLimits": {}})
            serialized = await executor._serialize_and_offload_result(
                tool_name="skill_read",
                args={"id": "s-multi", "file": "a.md"},
                result=a_text,
                failed=False,
                desc=reg.descriptor("skill_read"),
                rt=SimpleNamespace(host=AsyncMock()),
                run=run,
                trace={"id": "t-35"},
                ledger=ledger,
                model_messages=[],
                budget={"input_budget": 1000},  # Tight budget: skill_read must NOT be truncated here
            )
            self.assertEqual(serialized, a_text)

    async def test_t36_worker_oversized_single_file_fails_explicitly_without_truncation_or_recursion(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "huge-skill"
            skill_dir.mkdir()
            huge_text = "# Huge Skill\n" + ("H" * 30000)
            (skill_dir / "SKILL.md").write_text(huge_text, encoding="utf-8")

            # Case 1: Worker calling skill_read on oversized file fails with SKILL_CAPACITY_EXCEEDED
            reg = ToolRegistry()
            explore_calls = 0

            async def mock_explore(_payload):
                nonlocal explore_calls
                explore_calls += 1
                return {"results": []}

            reg.register(
                {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            worker_run: dict = {"runId": "r-t36:worker:1", "parentRunId": "r-t36", "metrics": {"toolCalls": 0}}
            worker_ctx = SimpleNamespace(chat={"messages": [], "traces": []}, model={"contextWindow": 8000}, user_text="")
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-huge", "name": "huge", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, SimpleNamespace(context=worker_ctx), worker_run, lambda *_a, **_k: {}, config)

            with self.assertRaises(AppError) as ctx_cap:
                await reg.call("skill_read", {"id": "s-huge", "file": "SKILL.md"})
            self.assertEqual(ctx_cap.exception.code, "SKILL_CAPACITY_EXCEEDED")
            self.assertEqual(explore_calls, 0)

            # Case 2: Parallel worker loading oversized skillRefs fails explicitly with unresolved
            settings = {
                "skills": [{"id": "s-huge", "name": "huge", "directory": str(skill_dir), "enabled": True}],
                "executionLimits": {"maxModelRequests": 20},
            }
            parent_run = {"runId": "r-t36-p", "profileId": "p1", "tabId": "t1"}
            ledger = ExecutionLedger(parent_run, settings)
            parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
            parent_ctx = RunContext(
                parent_run,
                {"id": "c-t36", "messages": [], "traces": []},
                {"id": "m1", "contextWindow": 8000},
                "k",
                ToolRegistry(),
                parent_rt,
            )

            class NeverRun:
                async def execute(self, _child):
                    raise AssertionError("Worker must not run when skill exceeds its context capacity")

            res = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "analyze", "skillRefs": ["s-huge"]}]},
                executor_cls=NeverRun,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            item = res["results"][0]
            self.assertFalse(item["ok"])
            self.assertEqual(item["stopReason"], "capacity_exceeded")
            self.assertTrue(item.get("unresolved"))

            # Case 3: Missing/corrupted Skill file in skillRefs fails explicitly (never silently skipped)
            (skill_dir / "SKILL.md").unlink()
            res_missing = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w2", "prompt": "analyze", "skillRefs": ["s-huge"]}]},
                executor_cls=NeverRun,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            self.assertFalse(res_missing["results"][0]["ok"])
            self.assertIn("失败", res_missing["results"][0]["error"])

    async def test_t37_and_t38_same_version_skill_reuses_and_version_change_invalidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "ver-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Versioned Skill\nCore guide.", encoding="utf-8")
            (skill_dir / "ref.md").write_text("v1 reference content", encoding="utf-8")

            settings = {
                "skills": [{"id": "s-ver", "name": "ver", "directory": str(skill_dir), "enabled": True}],
                "executionLimits": {"maxModelRequests": 20},
            }
            parent_run = {"runId": "r-t37", "profileId": "p1", "workspaceId": "ws1", "tabId": "t1"}
            ledger = ExecutionLedger(parent_run, settings)
            parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
            parent_ctx = RunContext(
                parent_run,
                {"id": "c-t37", "messages": [], "traces": []},
                {"id": "m1", "contextWindow": 128000},
                "k",
                ToolRegistry(),
                parent_rt,
            )

            exec_count = 0

            class CountingExecutor:
                async def execute(self, child):
                    nonlocal exec_count
                    exec_count += 1
                    child.run["executionOutcome"] = "completed"
                    child.chat["messages"].append({"role": "assistant", "content": f"analysis-run-{exec_count}"})

            # Initial run_scoped worker analysis
            res1 = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "analyze skill", "skillRefs": ["s-ver"], "lifecycle": "run_scoped"}]},
                executor_cls=CountingExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            self.assertTrue(res1["results"][0]["ok"])
            worker_id = res1["results"][0]["workerId"]
            self.assertEqual(exec_count, 1)

            # T37: Same version + same objective -> Resume reuses cached receipt with 0 model calls
            res2 = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "analyze skill", "resumeWorkerId": worker_id}]},
                executor_cls=CountingExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            self.assertTrue(res2["results"][0]["cached"])
            self.assertEqual(res2["results"][0]["output"], "analysis-run-1")
            self.assertEqual(exec_count, 1)

            # T38: Modify a reference file inside the Skill directory -> version changes -> must NOT reuse old receipt
            (skill_dir / "ref.md").write_text("v2 updated reference content", encoding="utf-8")
            res3 = await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w1", "prompt": "analyze skill", "resumeWorkerId": worker_id}]},
                executor_cls=CountingExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
            self.assertFalse(res3["results"][0].get("cached", False))
            self.assertEqual(res3["results"][0]["output"], "analysis-run-2")
            self.assertEqual(exec_count, 2)

    async def test_t39_execution_contracts_remain_active_after_worker_analyzes_large_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "contract-skill"
            skill_dir.mkdir()
            skill_md = (
                "---\n"
                "name: contract-demo\n"
                "capabilityContracts:\n"
                "  - id: verify-visual\n"
                "    capability: visual_check\n"
                "    summary: 修改后必须核验\n"
                "    preferredTools: [browser_take_screenshot]\n"
                "---\n"
                "# Contract Skill\n"
                + ("Long documentation body.\n" * 1000)
            )
            (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
            ver = hashlib.sha256(skill_md.encode("utf-8")).hexdigest()[:16]

            reg = ToolRegistry()

            async def mock_explore(payload):
                return {
                    "results": [
                        {
                            "id": payload["tasks"][0]["id"],
                            "status": "complete",
                            "findings": ["已提炼契约技能关键步骤"],
                            "sourceRefs": ["skill:s-contract:SKILL.md"],
                            "verifiedReads": [{"skillId": "s-contract", "path": "SKILL.md", "version": ver}],
                            "gaps": [],
                        }
                    ]
                }

            reg.register(
                {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            run: dict = {"runId": "r-t39", "profileId": "p1", "metrics": {"toolCalls": 0}}
            ctx = SimpleNamespace(chat={"messages": [], "traces": []}, model={"contextWindow": 8000}, user_text="执行契约技能")
            config = SimpleNamespace(
                settings={"skills": [{"id": "s-contract", "name": "contract", "directory": str(skill_dir), "enabled": True}]}
            )
            register_workspace_tools(reg, SimpleNamespace(context=ctx), run, lambda *_a, **_k: {}, config)

            out = await reg.call("skill_read", {"id": "s-contract", "file": "SKILL.md"})
            self.assertFalse(out["fullFileLoaded"])
            self.assertTrue(out["summaryGenerated"])
            self.assertTrue(out["executionContractsLoaded"])
            # Runtime preserved active capability contracts on main run
            self.assertTrue(run.get("activeCapabilityContracts"))

    async def test_t40_ordinary_tool_offload_preserves_structure_metadata_and_checkpoint_access(self):
        big_json = {
            "meta": {"version": "2.1"},
            "items": [{"id": f"node-{i}", "label": f"Item {i}", "payload": "x" * 200} for i in range(100)],
        }
        saved_store: dict[str, dict] = {}

        async def fake_host(method, payload, **_kw):
            if method == "toolResult.save":
                ref = "ref-big-json-1"
                saved_store[ref] = {"content": payload["content"], "tool": payload["tool"]}
                return {
                    "ref": ref,
                    "totalChars": len(payload["content"]),
                    "resource": {"resourceId": "res-big-1", "version": "v42"},
                }
            if method == "toolResult.read":
                rec = saved_store[payload["ref"]]
                return {"content": rec["content"], "tool": rec["tool"], "hasMore": False}
            if method == "run.checkpoint":
                # Must be strictly JSON-serializable!
                json.dumps(payload, ensure_ascii=False)
                return {"sequence": payload["sequence"]}
            return {}

        reg = ToolRegistry()
        run: dict = {"runId": "r-t40", "profileId": "p1", "tabId": "t1", "status": "running", "metrics": {"toolCalls": 1}}
        chat: dict = {"id": "c-t40", "messages": [], "traces": []}
        register_tool_result_read(reg, run, fake_host)
        ledger = ExecutionLedger(run, {"executionLimits": {}})
        executor = ToolExecutionService()
        rt = SimpleNamespace(host=fake_host)

        out_str = await executor._serialize_and_offload_result(
            tool_name="mcp_data_query",
            args={"q": "all"},
            result=big_json,
            failed=False,
            desc=None,
            rt=rt,
            run=run,
            trace={"id": "call-t40"},
            ledger=ledger,
            model_messages=[],
            budget={"input_budget": 12000},
        )
        outline = json.loads(out_str)
        self.assertEqual(outline["resultRef"], "ref-big-json-1")
        self.assertEqual(outline["resource"]["version"], "v42")
        self.assertEqual(outline["topLevelType"], "object")
        self.assertIn("items", outline["structure"])
        self.assertIn("items[0]", outline["firstItemKeys"])
        self.assertIn("tool_result_read", outline["queryHint"])

        # _ownResultRefs is JSON-serializable and survives checkpoint save/restore
        self.assertIsInstance(run["_ownResultRefs"], list)
        self.assertIn("ref-big-json-1", run["_ownResultRefs"])
        dumped_run = json.loads(json.dumps(run, ensure_ascii=False))
        self.assertIn("ref-big-json-1", collect_trusted_parent_refs(dumped_run))

        # Checkpoint serialization succeeds even if a legacy set somehow exists on run
        run["_authorizedRefs"] = {"ref-big-json-1"}
        fake_rt = TaskRuntime(
            SimpleNamespace(settings={"executionLimits": {}}, secret=AsyncMock()),
            None,
            None,
            fake_host,
            AsyncMock(),
            AsyncMock(),
            None,
        )
        session = RunSession(fake_rt, run)
        session.context = RunContext(run, chat, {}, "", reg, session)
        await session.checkpoint()

        # Restored run can still access the offloaded ref via tool_result_read
        restored_reg = ToolRegistry()
        register_tool_result_read(restored_reg, dumped_run, fake_host)
        expr_res = await restored_reg.call("tool_result_read", {"ref": "ref-big-json-1", "expr": "len(data['items'])"})
        self.assertEqual(expr_res["result"], 100)


class Stage1RegressionFixTests(unittest.IsolatedAsyncioTestCase):
    """Verify Section 4 (1-10) Stage-1 regression fixes."""

    def test_historical_traces_not_auto_authorized(self):
        parent_run = {"runId": "r-trace"}
        parent_chat = {
            "traces": [
                {"id": "old-t1", "status": "已完成", "resultRef": "historical-trace-ref"},
            ]
        }
        trusted = collect_trusted_parent_refs(parent_run, parent_chat)
        self.assertNotIn("historical-trace-ref", trusted)

    async def test_explore_result_cache_removed(self):
        reg = ToolRegistry()
        run = {"runId": "r-exp", "profileId": "p1", "metrics": {"toolCalls": 0}}
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}))
        ctx = SimpleNamespace(run=run, runtime=rt)
        session = SimpleNamespace(context=ctx, execution=ExecutionLedger(run, {"executionLimits": {}}))
        calls = 0

        async def runner(_ctx, _tasks, **_kw):
            nonlocal calls
            calls += 1
            return {"results": [{"id": "t1", "status": "complete", "findings": [f"run-{calls}"], "sources": [{"ref": "x"}], "gaps": []}]}

        register_explore(reg, session, runner)
        r1 = await reg.call("explore", {"tasks": [{"id": "t1", "prompt": "check"}]})
        r2 = await reg.call("explore", {"tasks": [{"id": "t1", "prompt": "check"}]})
        self.assertEqual(calls, 2)
        self.assertNotIn("_exploreResultCache", run)
        self.assertEqual(r1["results"][0]["findings"], ["run-1"])
        self.assertEqual(r2["results"][0]["findings"], ["run-2"])

    async def test_unknown_version_never_marked_covered(self):
        reg = ToolRegistry()

        async def mock_explore(_payload):
            return {
                "results": [
                    {
                        "id": "auto-explore-refs",
                        "status": "complete",
                        "findings": ["Substantive finding from unknown version read"],
                        "sourceRefs": ["skill:s1:doc.md"],
                        # read_ver is None (unknown version)
                        "sources": [{"tool": "skill_read", "location": {"id": "s1", "file": "doc.md"}}],
                        "gaps": [],
                    }
                ]
            }

        reg.register({"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}}, mock_explore)
        run: dict = {"runId": "r-unk", "profileId": "p1", "v3Metrics": {}}
        exploration, _ = await maybe_auto_explore_references(
            run=run,
            registry=reg,
            skill_id="s1",
            deferred_files=["doc.md"],
            deferred_versions={"doc.md": "v-known"},
        )
        self.assertEqual(exploration["coveredFiles"], [])

    async def test_ephemeral_4_and_run_scoped_8_and_consecutive_recreate_budget(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 30}}
        parent_run = {"runId": "r-caps", "profileId": "p1", "workspaceId": "ws1", "tabId": "t1"}
        ledger = ExecutionLedger(parent_run, settings)
        parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
        parent_ctx = RunContext(parent_run, {"id": "c-caps", "messages": [], "traces": []}, {"id": "m1"}, "k", ToolRegistry(), parent_rt)

        observed_caps: list[int] = []

        class SpendAndComplete:
            def __init__(self, spend: int):
                self.spend = spend

            async def execute(self, child):
                observed_caps.append(child.runtime.execution.limits["maxModelRequests"])
                for _ in range(self.spend):
                    child.runtime.execution.check(model=True)
                    rec = child.runtime.execution.model_record()
                    child.runtime.execution.begin(rec, "model")
                    child.runtime.execution.finish(rec, "succeeded")
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": "ok"})

        # Ephemeral worker gets max 4
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "e1", "prompt": "eph", "lifecycle": "ephemeral"}]},
            executor_cls=lambda: SpendAndComplete(1),
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(observed_caps[-1], 4)

        # Run-scoped worker gets max 8; spend 3 -> recreate #1 gets 5; spend 2 -> recreate #2 gets 3 (no recovery!)
        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "rs1", "prompt": "run scoped", "lifecycle": "run_scoped", "role": "r1"}]},
            executor_cls=lambda: SpendAndComplete(3),
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid1 = r1["results"][0]["workerId"]
        self.assertEqual(observed_caps[-1], 8)

        r2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "rs1", "prompt": "run scoped", "resumeWorkerId": wid1, "role": "r2"}]},
            executor_cls=lambda: SpendAndComplete(2),
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid2 = r2["results"][0]["workerId"]
        self.assertEqual(observed_caps[-1], 5)

        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "rs1", "prompt": "run scoped", "resumeWorkerId": wid2, "role": "r3"}]},
            executor_cls=lambda: SpendAndComplete(1),
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(observed_caps[-1], 3)

    async def test_resume_cache_check_precedes_quota_deduction_and_blocks_cache_miss_before_model(self):
        settings = {"skills": [], "executionLimits": {"maxModelRequests": 30}}
        parent_run = {"runId": "r-quota", "profileId": "p1", "workspaceId": "ws1", "tabId": "t1"}
        ledger = ExecutionLedger(parent_run, settings)
        parent_rt = SimpleNamespace(config=SimpleNamespace(settings=settings), execution=ledger, model=None, checkpoint=None)
        parent_ctx = RunContext(parent_run, {"id": "c-quota", "messages": [], "traces": []}, {"id": "m1"}, "k", ToolRegistry(), parent_rt)
        session = SimpleNamespace(context=parent_ctx, execution=ledger)

        exec_count = 0

        class OneShot:
            async def execute(self, child):
                nonlocal exec_count
                exec_count += 1
                child.run["executionOutcome"] = "completed"
                child.chat["messages"].append({"role": "assistant", "content": f"out-{exec_count}"})

        reg = ToolRegistry()
        register_parallel_tool(
            reg,
            session,
            lambda ctx, a: run_parallel_tasks(ctx, a, executor_cls=OneShot, registry_cls=ToolRegistry, context_cls=RunContext),
        )

        # Create a run_scoped worker (parallel_calls: 0 -> 1)
        r1 = await reg.call("parallel_tasks", {"tasks": [{"id": "w1", "prompt": "p1", "lifecycle": "run_scoped"}]})
        wid = r1["results"][0]["workerId"]
        self.assertEqual(exec_count, 1)

        # Exhaust parallel dispatch quota
        ledger.parallel_calls = ledger.max_parallel_calls

        # Cache hit on Resume succeeds even when quota is exhausted (0 model calls, quota not incremented)
        r_hit = await reg.call("parallel_tasks", {"tasks": [{"id": "w1", "prompt": "p1", "resumeWorkerId": wid}]})
        self.assertTrue(r_hit.get("allCached"))
        self.assertEqual(exec_count, 1)
        self.assertEqual(ledger.parallel_calls, ledger.max_parallel_calls)

        # Cache miss on Resume is rejected by quota BEFORE executing the model
        with self.assertRaises(AppError) as ctx_q:
            await reg.call("parallel_tasks", {"tasks": [{"id": "w1", "prompt": "changed objective", "resumeWorkerId": wid}]})
        self.assertEqual(ctx_q.exception.code, "QUOTA_EXCEEDED")
        self.assertEqual(exec_count, 1)


if __name__ == "__main__":
    unittest.main()
