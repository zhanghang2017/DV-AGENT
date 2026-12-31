"""Generic Task Convergence & Four-State Info Gain Regression Suite.

Covers all 13 universal mechanism regression scenarios from the architecture
simplification plan, plus default-enabled convergence integration tests and
unified termination reason checks.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.browser_state import RunBrowserState
from dv_agent.convergence import (
    CONVERGENCE_STATE_VERSION,
    bootstrap_convergence_state,
    build_convergence_snapshot,
    ensure_convergence_state,
    evaluate_convergence,
)
from dv_agent.execution import ExecutionLedger, build_task_snapshot
from dv_agent.info_gain import (
    INFO_GAIN_STATE_VERSION,
    ensure_info_gain_state,
    evaluate_batch_info_gain,
    extract_execution_progress,
    normalize_tool_facts,
)
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.state_machine import PlanExecuteStateMachine, ensure_task_requirement, fulfill_task_requirement
from dv_agent.tool_registry import ToolRegistry


def _make_run(user_text: str, *, mode: str = "craft", extra: dict | None = None) -> dict:
    return {
        "runId": "r_generic_conv",
        "tabId": "t1",
        "profileId": "p1",
        "status": "running",
        "mode": mode,
        "graphNode": "craft_node",
        "userGoal": user_text,
        "metrics": {},
        **(extra or {}),
    }


def _make_sm_env(reg: ToolRegistry, model_obj, *, user_text: str, settings: dict | None = None, mode: str = "craft"):
    run = _make_run(user_text, mode=mode)
    chat = {
        "id": "chat_generic",
        "messages": [{"role": "user", "content": user_text, "runId": run["runId"]}],
        "traces": [],
        "context": {"tokens": 0, "limit": 128000},
    }
    cfg_settings = settings or {}
    ledger = ExecutionLedger(run, cfg_settings)
    rt = SimpleNamespace(
        model=model_obj,
        config=SimpleNamespace(settings=cfg_settings),
        checkpoint=AsyncMock(),
        event=AsyncMock(),
        emit=AsyncMock(),
        delta=AsyncMock(),
        active_tool_call_id="",
        browser_state=RunBrowserState(),
    )
    ctx = SimpleNamespace(
        runtime=rt,
        run=run,
        chat=chat,
        tools=reg,
        model={"id": "m1", "model": "m1", "contextWindow": 128000, "reasoningEffort": "high"},
        key="k",
        text=user_text,
        tab_url="https://app.test/editor",
        deferred_tool_names=(),
    )
    runner = ReactLoopRunner(ctx, ledger, system={"role": "system", "content": "sys"})
    sm = PlanExecuteStateMachine(ctx, runner.run)
    return run, chat, ledger, rt, ctx, runner, sm


class UniversalConvergenceMechanismTests(unittest.TestCase):
    """Covers all 13 universal convergence mechanism scenarios."""

    # 1. 用户输入包含 URL、文件路径及特殊字符 -> 不生成错误的强制目标
    def test_01_urls_filepaths_and_special_chars_never_create_inferred_targets(self):
        prompts = [
            "实现 https://www.figma.com/design/J91jXmBXEsNDzrwNe2lPxP/%E9%A6%96%E9%A1%B5?node-id=101-62&m=dev 效果",
            r"请检查 C:\Users\alice\repo\src\app.config.ts 和 #not-a-target 以及 .env.local 为什么报错",
            "id cfg 和 id=sources 以及 class card-box 没有居中，分析一下原因",
        ]
        for text in prompts:
            run = _make_run(text)
            state = bootstrap_convergence_state(
                run,
                user_text=text,
                first_tool_calls=[
                    {"function": {"name": "browser_inspect", "arguments": json.dumps({"selector": "#cfg"})}},
                ],
            )
            self.assertEqual(state["goal"], text)
            self.assertEqual(state["targets"], [], f"Should not infer targets for: {text}")
            self.assertEqual(state["completionCriteria"], [], f"Should not infer criteria for: {text}")
            self.assertNotIn("needsCausalEvidence", state)

    # 2. 完全未知的垂直领域任务 -> Runtime 能正常执行
    def test_02_unknown_vertical_domain_executes_normally_without_runtime_rules(self):
        reg = ToolRegistry()

        async def quantum_query(args):
            return {"qubit": args.get("q", "q0"), "coherenceUs": 142.5, "fidelity": 0.994}

        reg.register(
            {"type": "function", "function": {"name": "quantum_bench_read", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}},
            quantum_query,
            classification="readonly",
        )

        step = 0

        class VerticalModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step == 1:
                    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "quantum_bench_read", "arguments": '{"q":"q0"}'}}]}
                if step == 2:
                    return {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "quantum_bench_read", "arguments": '{"q":"q1"}'}}]}
                return {"content": "已完成未知垂直领域的量子比特相干时间分析。", "tool_calls": []}

        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(
            reg,
            VerticalModel(),
            user_text="评估 q0 和 q1 量子比特的相干时间与保真度",
        )
        asyncio.run(sm.run())
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertEqual(run.get("finalStopReason"), "completed")
        self.assertEqual(run.get("stopReason"), "completed")
        self.assertEqual(run["infoGainState"]["consecutiveNoGainRounds"], 0)

    # 3. 连续多次读取不同有效内容 -> 不因未知语义误判停滞，且前 5 批保持 continue、第 6 批仅触发重新决策不提前终止
    def test_03_consecutive_reads_of_different_content_never_prematurely_terminate(self):
        run = _make_run("还原 Figma 首页布局并核对样式")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        for i in range(1, 7):
            facts = normalize_tool_facts(
                "mcp_figma_get_node",
                {"nodeId": f"101-{i}"},
                {"nodeId": f"101-{i}", "layout": f"flex-row-{i}", "width": 100 + i},
                call_id=f"c_{i}",
                page_version=1,
            )
            rep = evaluate_batch_info_gain(run, facts, page_version=1)
            self.assertEqual(rep["progress"], "unknown")
            self.assertEqual(rep["consecutiveNoGainRounds"], 0)
            self.assertIsNone(rep["action"])
            ev = evaluate_convergence(run, info_gain_report=rep, batch_tool_names=("mcp_figma_get_node",))
            self.assertFalse(ev["shouldConverge"])
            self.assertEqual(ev["decision"]["action"], "continue")

        # Opaque arbitrary JS outputs across multiple rounds also stay unknown and never falsely trigger stagnation.
        run_js = _make_run("还原 Figma 首页布局并核对样式")
        bootstrap_convergence_state(run_js, user_text=run_js["userGoal"])
        for i in range(1, 6):
            facts = normalize_tool_facts(
                "browser_evaluate",
                {"function": f"() => dump({i})"},
                f"unstructured-js-output-{i}",
                call_id=f"js_{i}",
                page_version=1,
            )
            rep = evaluate_batch_info_gain(run_js, facts, page_version=1)
            self.assertEqual(rep["progress"], "unknown")
            self.assertEqual(rep["consecutiveNoGainRounds"], 0)
            ev = evaluate_convergence(run_js, info_gain_report=rep, batch_tool_names=("browser_evaluate",))
            self.assertFalse(ev["shouldConverge"])

    # 4. 相同操作持续返回相同结果 -> 触发渐进式收敛 (1记录 / 2复用 / 3切换路径 / 4结束)
    def test_04_repeated_same_operation_and_result_triggers_progressive_convergence(self):
        run = _make_run("排查面板渲染异常")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        payload = {"selector": "#panel", "computedStyles": {"display": "none"}}

        # Round 0: initial observation -> unknown (streak=0)
        r0 = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#panel"}, payload, call_id="c0", page_version=1),
            page_version=1,
        )
        self.assertEqual(r0["progress"], "unknown")
        self.assertEqual(r0["consecutiveNoGainRounds"], 0)

        # Stall 1: record only
        r1 = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#panel"}, payload, call_id="c1", page_version=1),
            page_version=1,
        )
        self.assertEqual(r1["progress"], "stalled")
        self.assertEqual(r1["consecutiveNoGainRounds"], 1)
        self.assertIsNone(r1["action"])
        ev1 = evaluate_convergence(run, info_gain_report=r1)
        self.assertEqual(ev1["decision"]["action"], "continue")

        # Stall 2: reuse_evidence feedback
        r2 = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#panel"}, payload, call_id="c2", page_version=1),
            page_version=1,
        )
        self.assertEqual(r2["progress"], "stalled")
        self.assertEqual(r2["consecutiveNoGainRounds"], 2)
        self.assertEqual(r2["action"], "reuse_evidence")
        ev2 = evaluate_convergence(run, info_gain_report=r2)
        self.assertEqual(ev2["decision"]["action"], "continue")
        self.assertTrue(ev2.get("feedback"))

        # Stall 3: change_strategy
        r3 = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#panel"}, payload, call_id="c3", page_version=1),
            page_version=1,
        )
        self.assertEqual(r3["progress"], "stalled")
        self.assertEqual(r3["consecutiveNoGainRounds"], 3)
        self.assertEqual(r3["action"], "switch_path")
        ev3 = evaluate_convergence(run, info_gain_report=r3)
        self.assertEqual(ev3["decision"]["action"], "change_strategy")

        # Unknown batch between stall 3 and stall 4 MUST NOT re-trigger change_strategy or finalize_partial!
        r_unk = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#other"}, {"selector": "#other", "computedStyles": {"color": "red"}}, call_id="c_u", page_version=1),
            page_version=1,
        )
        self.assertEqual(r_unk["progress"], "unknown")
        self.assertEqual(r_unk["consecutiveNoGainRounds"], 3)
        self.assertIsNone(r_unk["action"])
        ev_unk = evaluate_convergence(run, info_gain_report=r_unk)
        self.assertEqual(ev_unk["decision"]["action"], "continue")
        self.assertFalse(ev_unk["shouldConverge"])

        # Stall 4: confirmed stagnation -> finalize_partial(no_info_gain_converged)
        r4 = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_evaluate", {"selector": "#panel"}, payload, call_id="c4", page_version=1),
            page_version=1,
        )
        self.assertEqual(r4["progress"], "stalled")
        self.assertEqual(r4["consecutiveNoGainRounds"], 4)
        self.assertEqual(r4["action"], "force_convergence_eval")
        ev4 = evaluate_convergence(run, info_gain_report=r4)
        self.assertTrue(ev4["shouldConverge"])
        self.assertEqual(ev4["decision"]["action"], "finalize_partial")
        self.assertEqual(ev4["reason"], "no_info_gain_converged")

    # 5. 不同工具重复产生相同客观状态 -> 能识别无效循环
    def test_05_different_tools_producing_same_objective_state_detected_as_stalled(self):
        run = _make_run("核对按钮状态")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        # Tool A observes #btn style.display=none
        f_a = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#btn"},
            {"selector": "#btn", "computedStyles": {"display": "none"}},
            call_id="c_a",
            page_version=1,
        )
        r0 = evaluate_batch_info_gain(run, f_a, page_version=1)
        self.assertEqual(r0["progress"], "unknown")
        self.assertEqual(r0["consecutiveNoGainRounds"], 0)

        # Tool B, C, D, E (different tools!) all produce the exact same objective state (#btn style.display=none)
        for idx, tool_name in enumerate(("custom_probe_1", "custom_probe_2", "custom_probe_3", "custom_probe_4"), start=1):
            same_state_fact = [{
                "target": "#btn",
                "targetId": "#btn",
                "operation": tool_name,
                "attribute": "style.display",
                "value": "none",
                "valueHash": r0["classifiedFacts"][0]["valueHash"],
                "source": tool_name,
                "pageVersion": "1",
                "observationScope": {"pageVersion": "1"},
                "callId": f"c_{idx}",
                "opaque": False,
                "confidence": "medium",
                "evidenceRole": "cause",
            }]
            rep = evaluate_batch_info_gain(run, same_state_fact, page_version=1)
            self.assertEqual(rep["progress"], "stalled")
            self.assertTrue(rep["oscillating"])
            self.assertEqual(rep["consecutiveNoGainRounds"], idx)
            ev = evaluate_convergence(run, info_gain_report=rep)
            if idx == 4:
                self.assertTrue(ev["shouldConverge"])
                self.assertEqual(ev["reason"], "no_info_gain_converged")

    # 6. 状态 A -> B -> A -> B -> 能识别振荡
    def test_06_state_oscillation_a_b_a_b_detected_and_converges(self):
        run = _make_run("处理弹窗")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        def _modal_fact(open_state: bool, pv: int, cid: str):
            return normalize_tool_facts(
                "browser_evaluate",
                {"selector": "#modal"},
                {"selector": "#modal", "visible": open_state},
                call_id=cid,
                page_version=pv,
            )

        # A (new), B (new) -> unknown
        ra1 = evaluate_batch_info_gain(run, _modal_fact(True, 1, "c1"), mutated_page=True, page_version=1)
        rb1 = evaluate_batch_info_gain(run, _modal_fact(False, 2, "c2"), mutated_page=True, page_version=2)
        self.assertEqual(ra1["progress"], "unknown")
        self.assertEqual(rb1["progress"], "unknown")
        self.assertEqual(rb1["consecutiveNoGainRounds"], 0)

        # A -> B -> A -> B -> oscillating -> stalled 1, 2, 3, 4
        for idx, state_val in enumerate((True, False, True, False), start=1):
            rep = evaluate_batch_info_gain(run, _modal_fact(state_val, idx + 2, f"osc_{idx}"), mutated_page=True, page_version=idx + 2)
            self.assertEqual(rep["progress"], "stalled")
            self.assertTrue(rep["oscillating"])
            self.assertEqual(rep["consecutiveNoGainRounds"], idx)
            ev = evaluate_convergence(run, info_gain_report=rep)
            if idx == 4:
                self.assertTrue(ev["shouldConverge"])
                self.assertEqual(ev["reason"], "no_info_gain_converged")

    # 7 & 8. 明确工作进度持续推进不受固定轮次限制；已验证进度出现后再次停滞重新累计；高水位防回退
    def test_07_and_08_trusted_work_progress_advances_high_water_mark_and_restarts_stall(self):
        run = _make_run("批量处理 200 条记录")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        # Advance 10 rounds continuously -> never stalled, never forced to stop
        for i in range(1, 11):
            sig = extract_execution_progress(
                {"executionProgress": {"scope": "batch-job", "processed": i * 10, "total": 200}},
                trusted=True,
            )
            rep = evaluate_batch_info_gain(run, [], progress_signals=[sig], page_version=1)
            self.assertEqual(rep["progress"], "advanced")
            self.assertEqual(rep["consecutiveNoGainRounds"], 0)
            ev = evaluate_convergence(run, info_gain_report=rep)
            self.assertFalse(ev["shouldConverge"])

        # Progress regresses (100 -> 50) then returns to 100: high-water mark prevents fake advance -> stalled!
        sig_reg1 = extract_execution_progress({"executionProgress": {"scope": "batch-job", "processed": 50, "total": 200}}, trusted=True)
        r_s1 = evaluate_batch_info_gain(run, [], progress_signals=[sig_reg1], page_version=1)
        self.assertEqual(r_s1["progress"], "stalled")
        self.assertEqual(r_s1["consecutiveNoGainRounds"], 1)

        sig_reg2 = extract_execution_progress({"executionProgress": {"scope": "batch-job", "processed": 100, "total": 200}}, trusted=True)
        r_s2 = evaluate_batch_info_gain(run, [], progress_signals=[sig_reg2], page_version=1)
        self.assertEqual(r_s2["progress"], "stalled")
        self.assertEqual(r_s2["consecutiveNoGainRounds"], 2)

        # Genuine new high-water mark (110) resets stagnation counter to 0
        sig_adv = extract_execution_progress({"executionProgress": {"scope": "batch-job", "processed": 110, "total": 200}}, trusted=True)
        r_adv = evaluate_batch_info_gain(run, [], progress_signals=[sig_adv], page_version=1)
        self.assertEqual(r_adv["progress"], "advanced")
        self.assertEqual(r_adv["consecutiveNoGainRounds"], 0)

        # Stagnating again restarts count from 1
        sig_stagnant = extract_execution_progress({"executionProgress": {"scope": "batch-job", "processed": 110, "total": 200}}, trusted=True)
        r_again = evaluate_batch_info_gain(run, [], progress_signals=[sig_stagnant], page_version=1)
        self.assertEqual(r_again["progress"], "stalled")
        self.assertEqual(r_again["consecutiveNoGainRounds"], 1)

    # 9. 外部等待与用户授权 -> 不计入停滞，不重复触发历史干预
    def test_09_external_waiting_pauses_stagnation_without_retriggering(self):
        run = _make_run("等待后台导出完成")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        payload = {"selector": "#status", "text": "running"}
        evaluate_batch_info_gain(run, normalize_tool_facts("browser_evaluate", {"selector": "#status"}, payload, call_id="c0", page_version=1), page_version=1)
        # Build up streak=2
        for cid in ("c1", "c2"):
            evaluate_batch_info_gain(run, normalize_tool_facts("browser_evaluate", {"selector": "#status"}, payload, call_id=cid, page_version=1), page_version=1)
        self.assertEqual(run["infoGainState"]["consecutiveNoGainRounds"], 2)

        # Waiting rounds must pause counter at 2 and emit wait action without re-triggering reuse_evidence
        for _ in range(3):
            r_w = evaluate_batch_info_gain(run, [], is_waiting=True, page_version=1)
            self.assertEqual(r_w["progress"], "waiting")
            self.assertEqual(r_w["consecutiveNoGainRounds"], 2)
            self.assertIsNone(r_w["action"])
            ev_w = evaluate_convergence(run, info_gain_report=r_w, waiting=True)
            self.assertEqual(ev_w["decision"]["action"], "wait")
            self.assertFalse(ev_w["shouldConverge"])

    # 10. 显式要求尚未满足（含运行中途新增）-> 不允许虚假成功
    def test_10_explicit_requirements_added_mid_run_prevent_false_success(self):
        run = _make_run("导出报表并核实")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        # No criteria initially
        self.assertEqual(run["convergenceState"]["completionCriteria"], [])

        # Model declares an explicit requirement mid-run via task_state_update
        ensure_task_requirement(
            run,
            req_id="req-export-csv",
            kind="artifact",
            description="生成并校验 sales.csv",
            required=True,
        )

        # Model tries to finish before fulfilling req-export-csv -> MUST NOT finalize_success
        ev_block = evaluate_convergence(run, model_finished=True)
        self.assertFalse(ev_block["shouldConverge"])
        self.assertEqual(ev_block["decision"]["action"], "continue")
        self.assertIn("生成并校验 sales.csv", ev_block["decision"]["openItems"])

        # Once fulfilled with evidenceRef -> advances and allows finalize_success
        fulfill_task_requirement(run, "artifact", req_id="req-export-csv", evidence_ref="call_artifact_1")
        rep = evaluate_batch_info_gain(run, [], page_version=1)
        self.assertEqual(rep["progress"], "advanced")
        ev_ok = evaluate_convergence(run, info_gain_report=rep, model_finished=True)
        self.assertTrue(ev_ok["shouldConverge"])
        self.assertEqual(ev_ok["decision"]["action"], "finalize_success")
        self.assertEqual(ev_ok["reason"], "completed")

    # 11. 纯问答、分析任务 -> 不强制执行写入
    def test_11_pure_qa_and_analysis_never_forces_writes(self):
        reg = ToolRegistry()
        writes = 0

        async def read_doc(_args):
            return {"summary": "Q3 revenue grew 18% YoY."}

        async def write_doc(_args):
            nonlocal writes
            writes += 1
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "read_doc", "parameters": {"type": "object", "properties": {}}}}, read_doc, classification="readonly")
        reg.register({"type": "function", "function": {"name": "write_doc", "parameters": {"type": "object", "properties": {}}}}, write_doc, classification="mutating")

        step = 0

        class AnalysisModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step == 1:
                    return {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_doc", "arguments": "{}"}}]}
                return {"content": "根据文档分析，Q3 营收同比增长 18%。", "tool_calls": []}

        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(
            reg,
            AnalysisModel(),
            user_text="分析一下 Q3 营收增长原因",
        )
        asyncio.run(sm.run())
        self.assertEqual(writes, 0)
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertEqual(run.get("finalStopReason"), "completed")

    # 12. 未知结果持续产生 -> 保留全局安全上限
    def test_12_continuous_unknown_results_still_bounded_by_global_budget_limit(self):
        reg = ToolRegistry()
        counter = 0

        async def opaque_tool(_args):
            nonlocal counter
            counter += 1
            return f"opaque-payload-{counter}"

        reg.register({"type": "function", "function": {"name": "opaque_probe", "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}}}}, opaque_tool, classification="readonly")

        step = 0

        class EndlessUnknownModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if not tools:
                    return {"content": "达到全局上限，已汇总当前观察。", "tool_calls": []}
                return {"content": "", "tool_calls": [{"id": f"c_{step}", "type": "function", "function": {"name": "opaque_probe", "arguments": json.dumps({"n": step})}}]}

        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(
            reg,
            EndlessUnknownModel(),
            user_text="持续探测未知接口",
            settings={"executionLimits": {"maxModelRequests": 4, "maxActiveMs": 60000}},
        )
        asyncio.run(sm.run())
        self.assertEqual(run.get("executionOutcome"), "incomplete")
        self.assertEqual(run.get("finalStopReason"), "budget_requests")
        self.assertEqual(run.get("stopReason"), "budget_requests")
        self.assertNotEqual(run.get("stopReason"), "budget_soft_land")
        self.assertEqual(run["infoGainState"]["consecutiveNoGainRounds"], 0)

    # 13. 历史任务恢复 -> 不继承错误语义判断，保留已验证证据和已执行记录
    def test_13_legacy_run_recovery_discards_inferred_state_but_preserves_evidence(self):
        legacy_run = {
            "runId": "r_legacy_resume",
            "userGoal": "实现 https://www.figma.com/design/abc?node-id=1-2 效果",
            "factLedger": {
                "page::url": {
                    "target": "page",
                    "targetId": "page",
                    "attribute": "url",
                    "value": "https://www.figma.com/design/abc",
                    "valueHash": "abc123",
                    "sources": ["browser_inspect"],
                    "status": "active",
                    "evidenceRefs": ["call_prev_1"],
                    "evidenceRole": "environment",
                },
            },
            "evidenceRecords": [{"id": "ev_1", "sourceCallId": "call_prev_1", "method": "state"}],
            "executionFacts": {"appliedMutations": [{"callId": "call_mut_1", "verified": True}]},
            "taskRequirements": [
                {"id": "req-explicit", "kind": "artifact", "description": "生成页面代码", "required": True, "status": "pending", "evidenceRefs": []},
            ],
            "convergenceState": {
                "version": 3,
                "goal": "实现 https://www.figma.com/design/abc?node-id=1-2 效果",
                "bootstrapped": True,
                "needsCausalEvidence": True,
                "targets": [".figma", ".com"],
                "resolvedTargets": [],
                "unmatchedTargets": [".figma"],
                "completionCriteria": [
                    {"id": "locate:.figma", "kind": "locate", "target": ".figma", "required": True, "status": "pending"},
                    {"id": "confirm_cause", "kind": "cause", "target": "*", "required": True, "status": "pending"},
                ],
                "convergenceReason": "strategy_exhausted",
            },
            "infoGainState": {
                "consecutiveNoGainRounds": 4,
                "opaqueGraceUsed": True,
                "openDiscoveryDone": True,
                "progressByScope": {"job": {"processed": 20, "seenCursors": ["p2"]}},
                "verifiedRequirements": ["req-prev"],
            },
        }

        conv = ensure_convergence_state(legacy_run)
        ig = ensure_info_gain_state(legacy_run)

        self.assertEqual(conv["version"], CONVERGENCE_STATE_VERSION)
        self.assertFalse(conv.get("needsCausalEvidence"))
        self.assertEqual(conv["targets"], [])
        self.assertEqual([c["id"] for c in conv["completionCriteria"]], ["req-explicit"])
        self.assertIsNone(conv["convergenceReason"])

        self.assertEqual(ig["version"], INFO_GAIN_STATE_VERSION)
        self.assertEqual(ig["consecutiveNoGainRounds"], 0)
        self.assertNotIn("opaqueGraceUsed", ig)
        self.assertNotIn("openDiscoveryDone", ig)
        # Verified evidence, progress history, and executed actions are preserved
        self.assertIn("page::url", legacy_run["factLedger"])
        self.assertEqual(len(legacy_run["evidenceRecords"]), 1)
        self.assertEqual(len(legacy_run["executionFacts"]["appliedMutations"]), 1)
        self.assertEqual(ig["progressByScope"]["job"]["processed"], 20)
        self.assertEqual(ig["verifiedRequirements"], ["req-prev"])

    # Additional invariant checks: mixed batch, strategySwitchCount downgraded, repeated failure
    def test_14_mixed_batch_with_new_observation_not_marked_stalled(self):
        run = _make_run("检查多组件状态")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        f_a = normalize_tool_facts("browser_evaluate", {"selector": "#a"}, {"selector": "#a", "visible": True}, call_id="c1", page_version=1)
        evaluate_batch_info_gain(run, f_a, page_version=1)

        # Mixed batch: repeats #a (duplicate) AND adds #b (new_fact) -> must be unknown, NOT stalled
        f_a_dup = normalize_tool_facts("browser_evaluate", {"selector": "#a"}, {"selector": "#a", "visible": True}, call_id="c2a", page_version=1)
        f_b_new = normalize_tool_facts("browser_evaluate", {"selector": "#b"}, {"selector": "#b", "visible": False}, call_id="c2b", page_version=1)
        rep = evaluate_batch_info_gain(run, [*f_a_dup, *f_b_new], page_version=1)
        self.assertGreater(rep["counts"]["duplicate_observation"], 0)
        self.assertGreater(rep["counts"]["new_fact"], 0)
        self.assertEqual(rep["progress"], "unknown")
        self.assertEqual(rep["consecutiveNoGainRounds"], 0)

    def test_15_strategy_switch_count_is_observational_only_and_never_forces_stop(self):
        run = _make_run("多路径调试")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        ig = ensure_info_gain_state(run)
        ig["strategySwitchCount"] = 5  # High observational count must not force termination on streak=3

        payload = {"selector": "#x", "visible": False}
        evaluate_batch_info_gain(run, normalize_tool_facts("browser_evaluate", {"selector": "#x"}, payload, call_id="c0", page_version=1), page_version=1)
        for cid in ("c1", "c2"):
            evaluate_batch_info_gain(run, normalize_tool_facts("browser_evaluate", {"selector": "#x"}, payload, call_id=cid, page_version=1), page_version=1)
        r3 = evaluate_batch_info_gain(run, normalize_tool_facts("browser_evaluate", {"selector": "#x"}, payload, call_id="c3", page_version=1), page_version=1)
        ev3 = evaluate_convergence(run, info_gain_report=r3)
        self.assertFalse(ev3["shouldConverge"])
        self.assertEqual(ev3["decision"]["action"], "change_strategy")
        self.assertNotEqual(ev3.get("reason"), "strategy_exhausted")

    def test_16_default_enabled_convergence_integration_on_repeated_identical_failures(self):
        """End-to-end integration test with taskConvergence enabled by default (not disabled)."""
        reg = ToolRegistry()

        async def broken_tool(_args):
            raise RuntimeError("remote endpoint 503")

        async def other_tool(_args):
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "broken_api", "parameters": {"type": "object", "properties": {}}}}, broken_tool, classification="readonly")
        reg.register({"type": "function", "function": {"name": "other_api", "parameters": {"type": "object", "properties": {}}}}, other_tool, classification="readonly")

        step = 0

        class RepeatingFailureModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if not tools:
                    return {"content": "接口持续 503，已停止无效重试并汇报缺口。", "tool_calls": []}
                return {"content": "", "tool_calls": [{"id": f"fail_{step}", "type": "function", "function": {"name": "broken_api", "arguments": "{}"}}]}

        # Note: v3Flags NOT overridden -> taskConvergence is enabled by default!
        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(
            reg,
            RepeatingFailureModel(),
            user_text="查询远程接口状态",
        )
        asyncio.run(sm.run())
        self.assertEqual(run.get("executionOutcome"), "incomplete")
        self.assertIn(run.get("finalStopReason"), {"no_info_gain_converged", "blocker_unrecoverable"})
        self.assertEqual(run.get("stopReason"), run.get("finalStopReason"))
        self.assertNotEqual(run.get("stopReason"), "budget_soft_land")
        self.assertLessEqual(run["metrics"]["modelRequests"], 8)

    def test_17_convergence_snapshot_exposes_ambient_context_without_inferred_fields(self):
        run = _make_run("核对报表")
        ensure_task_requirement(run, req_id="req-1", kind="answer", description="输出核对结论", required=True)
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        snap = build_convergence_snapshot(run)
        self.assertIsInstance(snap, dict)
        self.assertEqual(snap["goal"], "核对报表")
        self.assertEqual(len(snap["unsatisfiedCriteria"]), 1)
        task_snap = build_task_snapshot(run)
        self.assertIn("convergence", task_snap)


if __name__ == "__main__":
    unittest.main()
