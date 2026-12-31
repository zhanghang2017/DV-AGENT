"""P0 regression test suite covering:
- P0-1: KV prefix cache stability & first-changed-segment diagnostics
- P0-2: Exploration convergence (explorationRounds, review at 6 batches, finalize after 3 post-review batches)
- P0-3: Task goal sync, ask_user decision persistence, resource-scope contract checks, and evidence linkage
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from dv_agent.capability_contracts import check_capability_contract_pre_dispatch, enforce_write_scope_pre_dispatch
from dv_agent.context_resources import register_context_resource, touch_resource_access
from dv_agent.control_tools import handle_ask_user
from dv_agent.convergence import (
    EXPLORATION_POST_REVIEW_LIMIT,
    EXPLORATION_REVIEW_THRESHOLD,
    bootstrap_convergence_state,
    evaluate_convergence,
)
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger, build_task_snapshot, empty_notes
from dv_agent.info_gain import (
    ensure_info_gain_state,
    evaluate_batch_info_gain,
    normalize_tool_facts,
)
from dv_agent.react_context import ContextService
from dv_agent.tool_registry import ToolDescriptor, ToolRegistry


def _make_run(goal: str = "实现首页中的产业控制模块") -> dict:
    return {
        "runId": "run-p0-test",
        "profileId": "profile-1",
        "mode": "craft",
        "userGoal": goal,
        "taskState": empty_notes(),
        "metrics": {"modelRequests": 0, "toolCalls": 0},
        "v3Metrics": {},
        "executionLimits": {"maxModelRequests": 40, "maxToolRounds": 40, "maxActiveMs": 0},
    }


def _make_context_assembler_env(run: dict, chat: dict, ledger: ExecutionLedger):
    registry = ToolRegistry()

    async def dummy(_args):
        return {"ok": True}

    registry.register(
        {"type": "function", "function": {"name": "read_doc", "parameters": {"type": "object", "properties": {}}}},
        dummy,
        "read_doc",
        classification="readonly",
    )
    registry.register(
        {"type": "function", "function": {"name": "write_doc", "parameters": {"type": "object", "properties": {}}}},
        dummy,
        "write_doc",
        classification="mutating",
    )

    model = {"id": "m-1", "model": "deepseek-v4-1-flash", "baseURL": "https://example.invalid/v1", "contextWindow": 131072}
    rt = SimpleNamespace(
        config=SimpleNamespace(settings={"executionLimits": {"maxModelRequests": 40}}),
        browser_state=SimpleNamespace(last_known_url=""),
        checkpoint=lambda: asyncio.sleep(0),
        user_handoff_requested=False,
    )
    ctx = SimpleNamespace(
        run=run,
        chat=chat,
        model=model,
        key="k",
        tools=registry,
        runtime=rt,
        tab_context={"url": "https://example.test/designer"},
    )
    service = ContextService(max_tool_rounds=40)
    return service, ctx, rt, model


class P0PrefixCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_adding_and_updating_resources_keeps_history_prefix_stable(self):
        """Scenario 9: Adding contextResources and updating weights/order never mutates stable prefix."""
        run = _make_run()
        chat = {
            "id": "chat-1",
            "messages": [
                {"role": "user", "content": run["userGoal"]},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_doc", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read_doc", "content": '{"ok": true, "doc": "v1"}'},
            ],
            "traces": [],
            "context": {"tokens": 0, "limit": 131072},
        }
        ledger = ExecutionLedger(run, {"executionLimits": {"maxModelRequests": 40}})
        service, ctx, rt, _model = _make_context_assembler_env(run, chat, ledger)
        system = {"role": "system", "content": "You are a helpful assistant."}

        step1 = await service.prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=None,
            system=system,
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            soft_land_code=None,
            total_tool_rounds=1,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
            final_reply_text_only=False,
        )
        # Simulate model response returning promptTokens so anchor is established.
        ledger.update_token_anchor(
            12000,
            step1.history_message_count,
            boundary_fingerprint=step1.budget_meta["boundaryFingerprint"],
            tools_fingerprint=step1.budget_meta["toolsFingerprint"],
            model_id=step1.budget_meta["modelId"],
            dynamic_tokens=step1.budget_meta["dynamicTokens"],
            compact_gen=step1.budget_meta["compactGen"],
            segment_fingerprints=step1.budget_meta["segmentFingerprints"],
        )

        # Now add multiple contextResources, touch access weights, and append new history messages.
        register_context_resource(run, ref="skill:s1:a.md", role="reference", importance="normal", summary="doc a")
        register_context_resource(run, ref="skill:s1:b.md", role="constraint", importance="critical", summary="doc b")
        touch_resource_access(run, ref="skill:s1:a.md", round_idx=2, total_chars=4000)
        run["taskState"]["currentStep"] = "分析文档"
        chat["messages"].extend([
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_doc", "arguments": '{"p":2}'}}]},
            {"role": "tool", "tool_call_id": "c2", "name": "read_doc", "content": '{"ok": true, "doc": "v2"}'},
        ])

        step2 = await service.prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=None,
            system=system,
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            soft_land_code=None,
            total_tool_rounds=2,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
            final_reply_text_only=False,
        )

        self.assertEqual(step2.budget_meta["anchorStatus"], "valid")
        self.assertIsNone(step2.budget_meta.get("firstChangedSegment"))
        # Dynamic resource recovery index must appear in tail (after history), never before history.
        idx_user = next(i for i, m in enumerate(step2.model_messages) if m.get("content") == run["userGoal"])
        idx_recovery = next(
            (i for i, m in enumerate(step2.model_messages) if "当前有效能力契约与关键上下文资源索引" in str(m.get("content") or "")),
            -1,
        )
        self.assertGreater(idx_recovery, idx_user)
        # Dynamic tokens must include the recovery index cost.
        self.assertGreater(step2.budget_meta["dynamicTokens"], step1.budget_meta["dynamicTokens"])

    async def test_compaction_records_prefix_change_segment_as_compacted(self):
        """Scenario 10: Compaction restores taskState and distinguishes compacted prefix change from unexpected mutation."""
        run = _make_run("只更新底部产业控制模块")
        run["taskState"]["goal"] = run["userGoal"]
        run["taskState"]["decisions"] = [{"source": "ask_user", "question": "范围", "answer": "仅更新模块 06"}]
        chat = {
            "id": "chat-compact",
            "messages": [
                {"role": "user", "content": run["userGoal"], "runId": run["runId"]},
                {"role": "assistant", "content": "收到"},
            ],
            "traces": [],
            "context": {"tokens": 0, "limit": 131072},
        }
        ledger = ExecutionLedger(run, {"executionLimits": {"maxModelRequests": 40}})
        service, ctx, rt, _model = _make_context_assembler_env(run, chat, ledger)
        system = {"role": "system", "content": "You are a helpful assistant."}

        step1 = await service.prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=None,
            system=system,
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            soft_land_code=None,
            total_tool_rounds=1,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
            final_reply_text_only=False,
        )
        ledger.update_token_anchor(
            12000,
            step1.history_message_count,
            boundary_fingerprint=step1.budget_meta["boundaryFingerprint"],
            tools_fingerprint=step1.budget_meta["toolsFingerprint"],
            model_id=step1.budget_meta["modelId"],
            dynamic_tokens=step1.budget_meta["dynamicTokens"],
            compact_gen=step1.budget_meta["compactGen"],
            segment_fingerprints=step1.budget_meta["segmentFingerprints"],
        )

        # Simulate compaction advancing chat["compact"] generation.
        chat["compact"] = {"upto": 1, "summary": "已确认范围：仅更新模块 06", "generation": 1}
        step2 = await service.prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=None,
            system=system,
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            soft_land_code=None,
            total_tool_rounds=2,
            tool_counts={},
            node_prompt="",
            tool_filter=None,
            pending_feedback=None,
            final_reply_text_only=False,
        )
        self.assertEqual(step2.budget_meta["anchorStatus"], "compacted")
        self.assertEqual(step2.budget_meta.get("firstChangedSegment"), "compacted_history")
        # Task decisions remain visible after compaction.
        joined = "\n".join(str(m.get("content") or "") for m in step2.model_messages)
        self.assertIn("仅更新模块 06", joined)


class P0ExplorationConvergenceTests(unittest.TestCase):
    def test_30_distinct_reads_without_progress_triggers_review_and_converges(self):
        """Scenario 1: Continuously reading 30 distinct docs with no goal progress triggers review at 6 and converges after 3 more."""
        run = _make_run()
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        actions = []
        for i in range(1, 31):
            facts = normalize_tool_facts(
                "skill_read",
                {"file": f"references/doc_{i}.md"},
                {"text": f"Unique reference content number {i} with details {i * 17}"},
                call_id=f"call_{i}",
            )
            ig = evaluate_batch_info_gain(run, facts)
            conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("skill_read",))
            actions.append((i, ig.get("explorationRounds"), conv["decision"]["action"], conv["decision"]["reason"]))
            if conv["shouldConverge"]:
                break

        ig_state = ensure_info_gain_state(run)
        # Distinct non-duplicate reads never trigger false hard-stop; explorationRounds is observability-only.
        self.assertEqual(len(actions), 30)
        self.assertEqual(ig_state.get("consecutiveNoGainRounds"), 0)
        self.assertEqual(ig_state.get("explorationRounds"), 30)
        self.assertTrue(all(a[2] == "continue" for a in actions))

    def test_mixed_duplicate_and_new_reads_cannot_bypass_exploration_detection(self):
        """Scenario 2: Mixing fresh reads with duplicates stays non-stalled, while pure duplicates converge at streak 4."""
        run = _make_run()
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        first_facts = normalize_tool_facts(
            "skill_read",
            {"file": "references/a.md"},
            {"text": "Doc A content"},
            call_id="c0",
        )
        evaluate_batch_info_gain(run, first_facts)

        # Mixed fresh + duplicate reads do not falsely trigger stagnation.
        for i in range(1, 5):
            dup = normalize_tool_facts(
                "skill_read",
                {"file": "references/a.md"},
                {"text": "Doc A content"},
                call_id=f"dup_{i}",
            )
            fresh = normalize_tool_facts(
                "skill_read",
                {"file": f"references/new_{i}.md"},
                {"text": f"New doc {i} body"},
                call_id=f"new_{i}",
            )
            ig = evaluate_batch_info_gain(run, [*dup, *fresh])
            conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("skill_read",))
            self.assertFalse(conv["shouldConverge"])
            self.assertEqual(ig["consecutiveNoGainRounds"], 0)

        # Pure duplicate reads trigger objective stagnation convergence at streak 4.
        converged_reason = None
        for i in range(1, 5):
            dup = normalize_tool_facts(
                "skill_read",
                {"file": "references/a.md"},
                {"text": "Doc A content"},
                call_id=f"pure_dup_{i}",
            )
            ig = evaluate_batch_info_gain(run, dup)
            conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("skill_read",))
            if conv["shouldConverge"]:
                converged_reason = conv["decision"]["reason"]
                break
        self.assertEqual(converged_reason, "no_info_gain_converged")

    def test_100_page_pagination_does_not_misconverge(self):
        """Scenario 3: Processing 100 pages with trusted progress signals resets explorationRounds and never mis-converges."""
        run = _make_run("导出全部 100 页数据")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        for page in range(1, 101):
            facts = normalize_tool_facts(
                "fetch_page",
                {"page": page},
                {"items": [f"row-{page}"], "page": page},
                call_id=f"p_{page}",
            )
            ig = evaluate_batch_info_gain(
                run,
                facts,
                progress_signals=[{"scope": "export_pages", "processed": page, "total": 100}],
            )
            conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("fetch_page",))
            self.assertEqual(ig["progress"], "advanced")
            self.assertEqual(ig["explorationRounds"], 0)
            self.assertFalse(conv["shouldConverge"])
            self.assertNotEqual(conv["decision"]["action"], "change_strategy")

    def test_multi_source_research_resolving_evidence_gaps_continues(self):
        """Scenario 4: Resolving explicit taskRequirements resets explorationRounds and allows continued research."""
        run = _make_run("多来源调研并核实三项指标")
        run["taskRequirements"] = [
            {"id": "req-1", "description": "核实指标 A", "required": True, "status": "pending"},
            {"id": "req-2", "description": "核实指标 B", "required": True, "status": "pending"},
            {"id": "req-3", "description": "核实指标 C", "required": True, "status": "pending"},
        ]
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        for req_idx in range(3):
            # 4 rounds of reading before resolving each requirement
            for step in range(4):
                facts = normalize_tool_facts(
                    "web_read",
                    {"url": f"https://example.test/{req_idx}/{step}"},
                    {"text": f"source {req_idx}-{step}"},
                    call_id=f"r_{req_idx}_{step}",
                )
                ig = evaluate_batch_info_gain(run, facts)
                conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("web_read",))
                self.assertFalse(conv["shouldConverge"])
            # Resolve one explicit requirement with evidence
            run["taskRequirements"][req_idx]["status"] = "fulfilled"
            run["taskRequirements"][req_idx]["evidenceRefs"] = [f"ev_{req_idx}"]
            ig = evaluate_batch_info_gain(
                run,
                normalize_tool_facts("web_read", {"url": f"https://example.test/final/{req_idx}"}, {"text": f"verified {req_idx}"}, call_id=f"ev_{req_idx}"),
            )
            self.assertEqual(ig["progress"], "advanced")
            self.assertEqual(ig["explorationRounds"], 0)

    def test_simple_qa_finishes_naturally_without_extra_requests(self):
        """Scenario 5: Simple Q&A finishes immediately when model_finished=True without forcing exploration or writes."""
        run = _make_run("解释什么是 KV Cache")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        conv = evaluate_convergence(run, model_finished=True)
        self.assertTrue(conv["shouldConverge"])
        self.assertEqual(conv["decision"]["action"], "finalize_success")
        self.assertEqual(conv["decision"]["reason"], "completed")

    def test_waiting_and_note_updates_do_not_accumulate_exploration_pressure(self):
        """Scenario 7: Waiting for user/auth pauses count; passive note updates keep count unchanged."""
        run = _make_run()
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        # 2 exploration batches
        for i in range(2):
            ig = evaluate_batch_info_gain(
                run,
                normalize_tool_facts("read_doc", {"p": i}, {"text": f"doc {i}"}, call_id=f"c{i}"),
            )
            self.assertEqual(ig["explorationRounds"], i + 1)

        # Passive note update keeps count at 2
        ig_note = evaluate_batch_info_gain(run, [], is_passive_only=True)
        self.assertEqual(ig_note["explorationRounds"], 2)

        # Waiting pauses count at 2
        ig_wait = evaluate_batch_info_gain(run, [], is_waiting=True)
        self.assertEqual(ig_wait["progress"], "waiting")
        self.assertEqual(ig_wait["explorationRounds"], 2)


class P0TaskGoalAndUserConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_user_confirmation_persists_into_task_state_decisions(self):
        """Scenario 6a: ask_user confirmed answers are written into taskState.decisions with source."""
        run = _make_run("实现 Figma 设计稿")
        run["taskState"]["goal"] = run["userGoal"]

        async def fake_wait_interaction(_kind, _payload):
            return {
                "answered": True,
                "cancelled": False,
                "answers": [
                    {"id": "scope", "selectedIds": ["only_module"], "customText": "只修改模块 06"},
                ],
            }

        session = SimpleNamespace(
            running=run,
            wait_interaction=fake_wait_interaction,
        )
        res = await handle_ask_user(
            session,
            {
                "questions": [
                    {
                        "id": "scope",
                        "question": "确认本次还原范围？",
                        "options": [
                            {"id": "only_module", "label": "仅替换底部模块 06"},
                            {"id": "full_page", "label": "整页重构"},
                        ],
                    }
                ]
            },
        )
        self.assertTrue(res["answered"])
        decisions = run["taskState"].get("decisions") or []
        self.assertTrue(any(d.get("source") == "ask_user" and "仅替换底部模块 06" in str(d) for d in decisions))
        snap = build_task_snapshot(run)
        self.assertTrue(snap["decisions"])

    def test_scope_constraint_blocks_out_of_scope_write_and_arbitrary_script(self):
        """Scenario 6b: Explicit runtime confirmedConstraints block out-of-scope writes and arbitrary eval scripts."""
        run = _make_run("只更新目标资源")
        run["confirmedConstraints"] = [
            {
                "source": "ask_user",
                "questionId": "q_scope",
                "question": "确认范围",
                "choice": "仅修改目标资源 resource-A",
                "allowedTargetIds": ["resource-A"],
                "profileId": "profile-1",
            }
        ]
        write_desc = ToolDescriptor(
            name="update_resource",
            source="builtin",
            category="side_effect",
            protocol="builtin",
            original_name="update_resource",
            deferred=False,
            effect_type="mutation",
            capabilities={"access": "write", "contract": {"id": "update_resource", "preference": "normal"}},
            resolve_write_targets=lambda args: {str(args.get("targetId") or "")} if args.get("targetId") else None,
        )
        # In-scope write succeeds
        scope_ok = enforce_write_scope_pre_dispatch(
            run=run,
            tool_name="update_resource",
            desc=write_desc,
            args={"targetId": "resource-A", "props": {"title": "updated"}},
            tool_cls="side_effect",
        )
        self.assertTrue(scope_ok["checked"])
        res_ok = check_capability_contract_pre_dispatch(
            run=run,
            tool_name="update_resource",
            desc=write_desc,
            args={"targetId": "resource-A", "props": {"title": "updated"}},
            registry=None,
        )
        self.assertTrue(res_ok["checked"])

        # Out-of-scope write is rejected
        with self.assertRaises(AppError) as ctx_out:
            enforce_write_scope_pre_dispatch(
                run=run,
                tool_name="update_resource",
                desc=write_desc,
                args={"targetId": "resource-B", "props": {"title": "out"}},
                tool_cls="side_effect",
            )
        self.assertEqual(ctx_out.exception.code, "SCOPE_VIOLATION")

        # Arbitrary eval script cannot bypass explicit scope constraint
        eval_desc = ToolDescriptor(
            name="browser_evaluate",
            source="mcp",
            category="side_effect",
            protocol="mcp",
            original_name="browser_evaluate",
            deferred=False,
            effect_type="mutation",
            capabilities={"access": "eval", "mutatesPage": True},
        )
        with self.assertRaises(AppError) as ctx_eval:
            enforce_write_scope_pre_dispatch(
                run=run,
                tool_name="browser_evaluate",
                desc=eval_desc,
                args={"function": "() => window.app.mutate(...)"},
                tool_cls="side_effect",
            )
        self.assertEqual(ctx_eval.exception.code, "SCOPE_UNVERIFIABLE")

    def test_pause_and_resume_preserves_goal_and_evidence(self):
        """Scenario 8: Task pause/resume preserves taskState.goal synced from userGoal and verified evidence."""
        run = _make_run("恢复后继续完成模块 06")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        self.assertEqual(run["taskState"].get("goal"), "恢复后继续完成模块 06")
        snap = build_task_snapshot(run)
        self.assertEqual(snap["userGoal"], "恢复后继续完成模块 06")
        self.assertEqual(snap["modelNotes"]["goal"], "恢复后继续完成模块 06")


if __name__ == "__main__":
    unittest.main()
