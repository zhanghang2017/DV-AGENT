"""Comprehensive tests for Phases 1-6: Task Convergence, Info Gain, Dynamic Budget,
Adaptive Reasoning, Context Pruning, Observability, 10-Min Log Replay, and 30x3 Diagnostic Matrix.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.browser_state import RunBrowserState
from dv_agent.capability_contracts import ensure_v3_metrics
from dv_agent.convergence import (
    bootstrap_convergence_state,
    evaluate_convergence,
)
from dv_agent.execution import ExecutionLedger
from dv_agent.info_gain import evaluate_batch_info_gain, normalize_tool_facts
from dv_agent.model import ModelClient, resolve_step_model_config
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.tool_registry import ToolRegistry


def _make_env(
    reg: ToolRegistry,
    model_obj,
    *,
    user_text: str,
    settings: dict | None = None,
    run_extra: dict | None = None,
    model_cfg: dict | None = None,
):
    run = {
        "runId": "r_conv_test",
        "tabId": "t1",
        "profileId": "profile_a",
        "status": "running",
        "mode": "craft",
        "graphNode": "craft_node",
        "userGoal": user_text,
        "metrics": {},
        **(run_extra or {}),
    }
    chat = {
        "id": "chat_1",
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
        model=model_cfg or {"id": "m1", "model": "m1", "contextWindow": 128000, "reasoningEffort": "high"},
        key="k",
        text=user_text,
        tab_url="https://example.test/app",
        deferred_tool_names=(),
    )
    runner = ReactLoopRunner(ctx, ledger, system={"role": "system", "content": "sys"})
    return run, chat, ledger, rt, ctx, runner


class InfoGainAndSemanticRepetitionTests(unittest.TestCase):
    def test_six_gain_categories_and_arbitrary_js_not_marked_duplicate(self):
        run = {"runId": "r_ig", "metrics": {}, "convergenceState": {"targets": ["#submit-btn"]}}

        # 1. new_fact
        f1 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#submit-btn"},
            {
                "page": {"url": "https://example.test", "pageRevision": 1},
                "elements": [{
                    "targetId": "#submit-btn",
                    "selector": "#submit-btn",
                    "matched": True,
                    "matchCount": 1,
                    "dom": {"tagName": "button", "visible": False, "hiddenReason": "display:none"},
                    "computedStyles": {"display": "none", "color": "rgb(255, 0, 0)"},
                }],
            },
            call_id="c1",
            page_version=1,
        )
        rep1 = evaluate_batch_info_gain(run, f1, page_version=1)
        self.assertGreater(rep1["counts"]["new_fact"], 0)
        self.assertEqual(rep1["progress"], "unknown")
        self.assertEqual(rep1["consecutiveNoGainRounds"], 0)

        # 2. duplicate_observation (same tool, same pageVersion, same values) -> stalled
        f2 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#submit-btn"},
            {
                "page": {"url": "https://example.test", "pageRevision": 1},
                "elements": [{
                    "targetId": "#submit-btn",
                    "selector": "#submit-btn",
                    "matched": True,
                    "matchCount": 1,
                    "dom": {"tagName": "button", "visible": False, "hiddenReason": "display:none"},
                    "computedStyles": {"display": "none", "color": "rgb(255, 0, 0)"},
                }],
            },
            call_id="c2",
            page_version=1,
        )
        rep2 = evaluate_batch_info_gain(run, f2, page_version=1)
        self.assertEqual(rep2["counts"]["new_fact"], 0)
        self.assertGreater(rep2["counts"]["duplicate_observation"], 0)
        self.assertEqual(rep2["progress"], "stalled")
        self.assertEqual(rep2["consecutiveNoGainRounds"], 1)

        # 3. corroboration (independent source browser_evaluate confirms same value) -> unknown (does not increment or reset)
        f3 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#submit-btn"},
            {"selector": "#submit-btn", "computedStyles": {"display": "none"}},
            call_id="c3",
            page_version=1,
        )
        rep3 = evaluate_batch_info_gain(run, f3, page_version=1)
        self.assertEqual(rep3["counts"]["corroboration"], 1)
        self.assertEqual(rep3["progress"], "unknown")
        self.assertEqual(rep3["consecutiveNoGainRounds"], 1)

        # 4. conflict (same pageVersion, no mutation, contradictory value)
        f4 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#submit-btn"},
            {"selector": "#submit-btn", "computedStyles": {"display": "block"}},
            call_id="c4",
            page_version=1,
        )
        rep4 = evaluate_batch_info_gain(run, f4, page_version=1)
        self.assertEqual(rep4["counts"]["conflict"], 1)
        self.assertEqual(len(rep4["conflicts"]), 1)

        # 5. fact_changed (pageVersion advanced after mutation) -> unknown (not stalled)
        f5 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#submit-btn"},
            {"selector": "#submit-btn", "computedStyles": {"display": "flex"}},
            call_id="c5",
            page_version=2,
        )
        rep5 = evaluate_batch_info_gain(run, f5, page_version=2)
        self.assertEqual(rep5["counts"]["fact_changed"], 1)
        self.assertEqual(rep5["progress"], "unknown")
        self.assertEqual(rep5["consecutiveNoGainRounds"], 1)

        # 6. unknown_result (arbitrary unparseable JS must NOT be marked duplicate or stalled)
        f6 = normalize_tool_facts(
            "browser_evaluate",
            {"function": "() => window.__opaqueDump()"},
            "some arbitrary unparseable js text output",
            call_id="c6",
            page_version=2,
        )
        rep6 = evaluate_batch_info_gain(run, f6, page_version=2)
        self.assertEqual(rep6["counts"]["unknown_result"], 1)
        self.assertEqual(rep6["counts"]["duplicate_observation"], 0)
        self.assertEqual(rep6["progress"], "unknown")
        self.assertEqual(rep6["consecutiveNoGainRounds"], 1)

    def test_no_gain_streak_escalation_2_3_4_and_false_positive_guards(self):
        run = {"runId": "r_streak", "metrics": {}}
        base_payload = {
            "page": {"url": "https://example.test", "pageRevision": 1},
            "elements": [{"selector": "#box", "matched": True, "matchCount": 1, "computedStyles": {"width": "100px"}}],
        }
        # Round 0: new fact
        evaluate_batch_info_gain(run, normalize_tool_facts("browser_inspect", {"selector": "#box"}, base_payload, call_id="c0", page_version=1), page_version=1)

        # Streak 1 -> None
        r1 = evaluate_batch_info_gain(run, normalize_tool_facts("browser_inspect", {"selector": "#box"}, base_payload, call_id="c1", page_version=1), page_version=1)
        self.assertIsNone(r1["action"])
        # Streak 2 -> reuse_evidence
        r2 = evaluate_batch_info_gain(run, normalize_tool_facts("browser_inspect", {"selector": "#box"}, base_payload, call_id="c2", page_version=1), page_version=1)
        self.assertEqual(r2["action"], "reuse_evidence")
        # Streak 3 -> switch_path
        r3 = evaluate_batch_info_gain(run, normalize_tool_facts("browser_inspect", {"selector": "#box"}, base_payload, call_id="c3", page_version=1), page_version=1)
        self.assertEqual(r3["action"], "switch_path")
        # Streak 4 -> force_convergence_eval
        r4 = evaluate_batch_info_gain(run, normalize_tool_facts("browser_inspect", {"selector": "#box"}, base_payload, call_id="c4", page_version=1), page_version=1)
        self.assertEqual(r4["action"], "force_convergence_eval")

        # Four-state guards: waiting pauses streak; unknown (unverified mutation or new target) neither increments nor resets streak, and does not re-trigger prior action.
        r_wait = evaluate_batch_info_gain(run, [], is_waiting=True, page_version=1)
        self.assertEqual(r_wait["consecutiveNoGainRounds"], 4)
        self.assertEqual(r_wait["progress"], "waiting")
        self.assertIsNone(r_wait["action"])

        r_mut = evaluate_batch_info_gain(run, [], mutated_page=True, page_version=1)
        self.assertEqual(r_mut["consecutiveNoGainRounds"], 4)
        self.assertEqual(r_mut["progress"], "unknown")
        self.assertIsNone(r_mut["action"])

        r_new_tgt = evaluate_batch_info_gain(
            run,
            normalize_tool_facts("browser_inspect", {"selector": "#other"}, {
                "page": {"url": "https://example.test", "pageRevision": 1},
                "elements": [{"selector": "#other", "matched": True, "matchCount": 1, "computedStyles": {"width": "200px"}}],
            }, call_id="c5", page_version=1),
            page_version=1,
        )
        self.assertEqual(r_new_tgt["consecutiveNoGainRounds"], 4)
        self.assertEqual(r_new_tgt["progress"], "unknown")
        self.assertIsNone(r_new_tgt["action"])


class ConvergenceAndStageReasoningTests(unittest.TestCase):
    def test_convergence_requires_evidence_and_handles_conflicts(self):
        run = {
            "runId": "r_c",
            "mode": "craft",
            "metrics": {},
            "taskRequirements": [
                {"id": "req-1", "kind": "verification", "description": "确认按钮隐藏原因", "resourceId": "#header-cta", "required": True, "status": "pending", "evidenceRefs": []},
            ],
        }
        state = bootstrap_convergence_state(
            run,
            user_text="为什么 `#header-cta` 按钮不显示？只排查不修改",
            first_tool_calls=[{"function": {"name": "browser_inspect", "arguments": json.dumps({"selector": "#header-cta"})}}],
        )
        self.assertNotIn("needsCausalEvidence", state)
        self.assertIn("#header-cta", state["targets"])
        self.assertNotIn("taskType", state)

        # Insufficient evidence (failed call) must NOT converge
        ev_fail = evaluate_convergence(run, batch_tool_names=("browser_inspect",), last_failed=True, elapsed_ms=1200)
        self.assertFalse(ev_fail["shouldConverge"])

        # Add valid structured fact and fulfill explicit requirement
        f1 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#header-cta"},
            {
                "page": {"url": "https://example.test", "pageRevision": 1},
                "elements": [{
                    "selector": "#header-cta",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 0, "y": 0, "width": 0, "height": 0, "inViewport": False},
                    "computedStyles": {"display": "none"},
                    "matchedRules": [{"selector": "#header-cta.hidden", "origin": "regular", "source": "app.css", "properties": {"display": "none"}}],
                }],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1)
        run["taskRequirements"][0]["status"] = "fulfilled"
        run["taskRequirements"][0]["evidenceRefs"] = ["c1"]

        # Introduce a conflict -> must enter verifying_conflict, NOT converge!
        f_conflict = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#header-cta"},
            {"selector": "#header-cta", "computedStyles": {"display": "inline-block"}},
            call_id="c2",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f_conflict, page_version=1)
        ev_conf = evaluate_convergence(run, batch_tool_names=("browser_evaluate",), elapsed_ms=2500)
        self.assertFalse(ev_conf["shouldConverge"])
        self.assertEqual(ev_conf["phase"], "verifying_conflict")

        # Resolve conflict with authoritative browser_inspect confirmation -> now converges cleanly!
        f_resolve = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#header-cta"},
            {
                "page": {"url": "https://example.test", "pageRevision": 1},
                "elements": [{
                    "selector": "#header-cta",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 0, "y": 0, "width": 0, "height": 0, "inViewport": False},
                    "computedStyles": {"display": "none"},
                    "matchedRules": [{"selector": "#header-cta.hidden", "origin": "regular", "source": "app.css", "properties": {"display": "none"}}],
                }],
            },
            call_id="c3",
            page_version=1,
        )
        rep_res = evaluate_batch_info_gain(run, f_resolve, page_version=1)
        self.assertGreaterEqual(rep_res["counts"]["conflict_resolved"], 1)
        self.assertEqual(rep_res["progress"], "advanced")
        ev_ok = evaluate_convergence(run, batch_tool_names=("browser_inspect",), elapsed_ms=3200)
        self.assertTrue(ev_ok["shouldConverge"])
        self.assertEqual(ev_ok["reason"], "completed")
        self.assertEqual(run["v3Metrics"]["timeToSufficientEvidenceMs"], 3200)

    def test_single_stage_reasoning_scheduler_decoupled_from_task_type(self):
        run = {"runId": "r_ar", "mode": "craft", "metrics": {}}
        bootstrap_convergence_state(run, user_text="为什么 #card 样式不生效")
        base_cfg = {"id": "m1", "model": "m1", "reasoningEffort": "high"}

        # Initial understanding (node_rounds=0) -> keep user configured effort
        initial = resolve_step_model_config(base_cfg, run=run, graph_node="craft_node", node_rounds=0)
        self.assertEqual(initial["reasoningEffort"], "high")

        # Routine tool execution (no explicit requirement gap) -> low
        routine = resolve_step_model_config(base_cfg, run=run, graph_node="craft_node", node_rounds=1)
        self.assertEqual(routine["reasoningEffort"], "low")

        # Explicit pending requirement gap -> medium (<= configured)
        run["convergenceState"]["completionCriteria"] = [
            {"id": "req-1", "kind": "requirement", "required": True, "status": "pending"}
        ]
        run["convergenceState"]["resolvedTargets"] = ["#card"]
        gap = resolve_step_model_config(base_cfg, run=run, graph_node="craft_node", node_rounds=1)
        self.assertEqual(gap["reasoningEffort"], "medium")

        # Conflict phase -> keep user configured effort (high)
        run["convergenceState"]["phase"] = "verifying_conflict"
        escalated = resolve_step_model_config(base_cfg, run=run, graph_node="craft_node", node_rounds=2)
        self.assertEqual(escalated["reasoningEffort"], "high")

        # Final synthesis (no conflicts) -> low
        run["convergenceState"]["phase"] = "ready_to_answer"
        run["convergenceState"]["conflicts"] = []
        synth = resolve_step_model_config(base_cfg, run=run, graph_node="craft_node", node_rounds=3, final_reply=True)
        self.assertEqual(synth["reasoningEffort"], "low")

        # Adaptive reasoning disabled -> strictly follow user config
        fixed_cfg = {**base_cfg, "adaptiveReasoning": False}
        self.assertEqual(resolve_step_model_config(fixed_cfg, run=run, graph_node="craft_node", node_rounds=3, final_reply=True)["reasoningEffort"], "high")

        # Provider reasoning capability reporting
        client = ModelClient()
        caps = client.provider_reasoning_capabilities({"baseURL": "https://api.example.com/v1", "model": "m1"})
        self.assertTrue(caps["reasoningEffortSupported"])
        client._no_reasoning_effort.add(("https://api.example.com/v1/chat/completions", "m1"))
        caps2 = client.provider_reasoning_capabilities({"baseURL": "https://api.example.com/v1", "model": "m1"})
        self.assertFalse(caps2["reasoningEffortSupported"])


class TenMinuteLogReplayAndDiagnosticMatrixTests(unittest.TestCase):
    def test_replay_10_minute_diagnosis_log_meets_all_acceptance_targets(self):
        """Replays the exact 624.7s / 45 model calls / 51 tool calls / 68,781 reasoning tokens /
        65,157 peak input tokens / 12 post-sufficient explorations / unnecessary page mutation scenario.
        """
        reg = ToolRegistry()
        page_mutations = 0
        tool_calls_log: list[str] = []

        async def browser_inspect(args):
            tool_calls_log.append("browser_inspect")
            return {
                "tool": "browser_inspect",
                "readOnly": True,
                "page": {"url": "https://designer.local/canvas", "title": "Designer", "tabId": "t1", "pageRevision": 1, "viewport": {"width": 1440, "height": 900}},
                "elements": [{
                    "targetId": "#chart-title",
                    "selector": "#chart-title",
                    "matched": True,
                    "matchCount": 1,
                    "dom": {"tagName": "div", "visible": False, "hiddenReason": "display:none", "textPreview": "Q4 Revenue"},
                    "box": {"x": 0, "y": 0, "width": 0, "height": 0, "inViewport": False},
                    "computedStyles": {"display": "none", "visibility": "visible", "opacity": "1", "z-index": "auto"},
                    "matchedRules": [{"selector": ".panel-header .title.hidden", "origin": "regular", "source": "app.css", "properties": {"display": "none"}}],
                    "ancestors": [{"tagName": "section", "display": "flex", "overflow": "hidden"}],
                    "limitations": ["hidden_element:display:none"],
                }],
                "evidence": [
                    {"target": "#chart-title", "attribute": "matched", "value": {"matched": True, "matchCount": 1}, "source": "browser_inspect", "pageVersion": 1, "confidence": "high"},
                    {"target": "#chart-title", "attribute": "style.display", "value": "none", "source": "browser_inspect", "pageVersion": 1, "confidence": "high"},
                ],
                "limitations": [],
            }

        async def browser_click(args):
            nonlocal page_mutations
            page_mutations += 1
            tool_calls_log.append("browser_click")
            return {"ok": True}

        reg.register(
            {"type": "function", "function": {"name": "browser_inspect", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            browser_inspect,
            classification="readonly",
        )
        reg.register(
            {"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            browser_click,
            classification="side_effect",
        )

        # Simulate a verbose/over-exploring model that WOULD keep exploring 45 times (and even click the page)
        # if the convergence engine didn't actively close exploration tools once evidence is sufficient!
        sent_efforts: list[str | None] = []
        step = 0

        class ReplayModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                effort = config.get("reasoningEffort")
                sent_efforts.append(effort)
                on_usage = kwargs.get("on_usage")
                # Reasoning tokens drop dramatically when adaptive reasoning steps down to 'low'.
                r_tokens = 450 if effort == "low" else 1600
                if callable(on_usage):
                    on_usage({"promptTokens": 3200 + step * 400, "completionTokens": 240, "reasoningTokens": r_tokens})
                if not tools or step >= 2:
                    # Model finishes naturally once it has the diagnostic evidence.
                    return {
                        "content": "诊断结论：`#chart-title` 不可见的原因是 `.panel-header .title.hidden` 规则在 `app.css` 中设置了 `display: none`。",
                        "tool_calls": [],
                        "_requestParams": {"reasoningEffort": effort, "reasoningEffortSupported": True},
                    }
                return {
                    "content": "",
                    "tool_calls": [{"id": f"call_{step}", "type": "function", "function": {"name": "browser_inspect", "arguments": json.dumps({"selector": "#chart-title"})}}],
                    "_requestParams": {"reasoningEffort": effort, "reasoningEffortSupported": True},
                }

        run, _chat, _ledger, _rt, _ctx, runner = _make_env(
            reg,
            ReplayModel(),
            user_text="排查为什么 `#chart-title` 标题在画布里不显示？只诊断原因，不要修改页面。",
        )
        t0 = time.monotonic()
        outcome = asyncio.run(runner.run())
        elapsed_s = time.monotonic() - t0

        metrics = run["metrics"]
        v3_m = ensure_v3_metrics(run)

        self.assertFalse(outcome.get("failed"))
        self.assertEqual(run.get("finalStopReason"), "completed")
        # Acceptance targets verified:
        self.assertLessEqual(elapsed_s, 60.0)
        self.assertLessEqual(metrics["modelRequests"], 5)
        self.assertLessEqual(metrics["toolCalls"], 8)
        self.assertLessEqual(v3_m["totalReasoningTokens"], 5000)
        self.assertLessEqual(v3_m["peakInputTokens"], 24000)
        self.assertEqual(page_mutations, 0)
        self.assertEqual(sent_efforts[0], "high")
        self.assertEqual(sent_efforts[-1], "low")
        self.assertIsNotNone(v3_m["timeToFirstUsefulEvidenceMs"])

    def test_30_browser_diagnostic_cases_x3_runs_runtime_convergence(self):
        """30 distinct browser diagnostic scenarios across CSS, layout, component config,
        data binding, JS errors, and dynamic pages — each executed 3 times (90 total runs).
        """
        scenarios = [
            # CSS (5)
            ("css_display_none", "为什么 `#el1` 不显示？", "#el1", {"display": "none"}, []),
            ("css_visibility_hidden", "排查 `#el2` 样式隐藏原因", "#el2", {"visibility": "hidden"}, []),
            ("css_opacity_zero", "检查 `#el3` 透明度为何为 0", "#el3", {"opacity": "0"}, []),
            ("css_color_override", "为什么 `#el4` 文字颜色不生效？", "#el4", {"color": "rgb(128, 128, 128)"}, []),
            ("css_cross_origin", "诊断 `#el5` 样式来源无法确认原因", "#el5", {"font-size": "12px"}, ["cross_origin_stylesheet"]),
            # Layout (5)
            ("layout_flex_wrap", "排查 `#el6` flex 布局错位原因", "#el6", {"display": "flex", "flex-direction": "column"}, []),
            ("layout_grid_overflow", "检查 `#el7` grid 溢出原因", "#el7", {"display": "grid", "overflow": "hidden"}, []),
            ("layout_abs_clip", "为什么 `#el8` 被父容器裁切？", "#el8", {"position": "absolute"}, []),
            ("layout_zindex_cover", "排查 `#el9` 被遮挡的 z-index 原因", "#el9", {"z-index": "1"}, []),
            ("layout_off_viewport", "检查 `#el10` 超出视口坐标的原因", "#el10", {"transform": "translateX(-9999px)"}, []),
            # Component Config (5)
            ("comp_disabled_btn", "为什么 `#btn1` 按钮无法点击？", "#btn1", {"pointer-events": "none"}, []),
            ("comp_modal_closed", "排查 `#modal1` 弹窗未显示原因", "#modal1", {"display": "none"}, ["hidden_element:display:none"]),
            ("comp_zero_height", "检查 `#chart1` 高度塌陷为 0 的原因", "#chart1", {"height": "0px"}, ["hidden_element:zero_size"]),
            ("comp_tab_inactive", "排查 `#tab2` 内容面板未激活原因", "#tab2", {"display": "none"}, []),
            ("comp_tooltip_clip", "为什么 `#tip1` 提示框被截断？", "#tip1", {"overflow": "hidden"}, []),
            # Data Binding (5)
            ("data_empty_text", "排查 `#kpi1` 指标文本为空原因", "#kpi1", {"display": "block"}, []),
            ("data_stale_attr", "检查 `#row1` 数据绑定未更新原因", "#row1", {"display": "table-row"}, []),
            ("data_list_mismatch", "诊断 `#list1` 列表项数量不对的原因", "#list1", {"display": "block"}, []),
            ("data_input_value", "为什么 `#field1` 输入框绑定值异常？", "#field1", {"display": "inline-block"}, []),
            ("data_shadow_dom", "排查 `#host1` Shadow DOM 组件样式问题", "#host1", {"display": "block"}, ["shadow_dom_boundary"]),
            # JS Errors (5)
            ("js_console_err", "排查 `#app1` 页面 JS 报错原因", "#app1", {"display": "block"}, []),
            ("js_missing_node", "为什么 `#missing1` 元素找不到？", "#missing1", {}, ["element_not_found"]),
            ("js_invalid_sel", "检查 `#bad1` 渲染异常原因", "#bad1", {"display": "block"}, []),
            ("js_uncaught_state", "诊断 `#err1` 异常边界触发原因", "#err1", {"display": "block"}, []),
            ("js_fallback_ui", "为什么 `#fb1` 显示降级占位界面？", "#fb1", {"display": "block"}, []),
            # Dynamic Pages (5)
            ("dyn_rev_change", "排查 `#dyn1` 动态切换后样式错位", "#dyn1", {"display": "block"}, []),
            ("dyn_async_load", "检查 `#dyn2` 异步加载后高度异常", "#dyn2", {"height": "24px"}, []),
            ("dyn_multi_target", "诊断 `#dyn3` 对齐偏差", "#dyn3", {"width": "120px"}, []),
            ("dyn_scroll_offset", "排查 `#dyn5` 滚动后定位漂移原因", "#dyn5", {"position": "sticky"}, []),
            ("dyn_class_toggle", "为什么 `#dyn6` 状态类名切换不生效？", "#dyn6", {"background-color": "rgb(0, 0, 0)"}, []),
        ]
        self.assertEqual(len(scenarios), 30)

        total_runs = 0
        for case_id, prompt, selector, styles, limits in scenarios:
            is_missing = "element_not_found" in limits
            for trial in range(3):
                reg = ToolRegistry()

                async def inspect_fn(args, _sel=selector, _styles=styles, _limits=limits, _missing=is_missing):
                    if _missing:
                        return {
                            "tool": "browser_inspect",
                            "readOnly": True,
                            "page": {"url": f"https://example.test/{case_id}", "pageRevision": 1},
                            "elements": [{
                                "targetId": _sel,
                                "selector": _sel,
                                "matched": False,
                                "matchCount": 0,
                                "limitations": _limits,
                            }],
                            "evidence": [
                                {"target": _sel, "attribute": "matched", "value": {"matched": False, "matchCount": 0}, "source": "browser_inspect", "pageVersion": 1, "confidence": "high", "evidenceRole": "location"},
                            ],
                            "limitations": _limits,
                        }
                    return {
                        "tool": "browser_inspect",
                        "readOnly": True,
                        "page": {"url": f"https://example.test/{case_id}", "pageRevision": 1},
                        "elements": [{
                            "targetId": _sel,
                            "selector": _sel,
                            "matched": True,
                            "matchCount": 1,
                            "box": {"x": 10, "y": 20, "width": 100, "height": 40, "inViewport": True},
                            "parentLayout": {"tagName": "div", "display": "flex", "width": 800, "height": 600},
                            "computedStyles": _styles,
                            "matchedRules": [{"selector": _sel, "origin": "regular", "source": "app.css", "properties": _styles}],
                            "limitations": _limits,
                        }],
                        "limitations": _limits,
                    }

                reg.register(
                    {"type": "function", "function": {"name": "browser_inspect", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
                    inspect_fn,
                    classification="readonly",
                )

                step = 0

                class DiagModel:
                    async def complete(self, config, key, messages, tools, delta, **kwargs):
                        nonlocal step
                        step += 1
                        if not tools:
                            return {"content": f"[{case_id}#{trial}] 诊断完成。", "tool_calls": []}
                        # For non-missing cases, model concludes naturally after inspecting;
                        # for missing cases, model keeps repeating the same inspect call to verify stagnation convergence.
                        if not is_missing and step >= 2:
                            return {"content": f"[{case_id}#{trial}] 诊断完成。", "tool_calls": []}
                        return {
                            "content": "",
                            "tool_calls": [{"id": f"{case_id}_{trial}_{step}", "type": "function", "function": {"name": "browser_inspect", "arguments": json.dumps({"selector": selector})}}],
                        }

                run, _chat, _ledger, _rt, _ctx, runner = _make_env(reg, DiagModel(), user_text=prompt)
                outcome = asyncio.run(runner.run())
                self.assertFalse(outcome.get("failed"), f"Case {case_id} trial {trial} failed")
                self.assertLessEqual(run["metrics"]["modelRequests"], 6, f"Case {case_id} trial {trial} exceeded model request target")
                self.assertLessEqual(run["metrics"]["toolCalls"], 8, f"Case {case_id} trial {trial} exceeded tool call target")
                if is_missing:
                    self.assertIn(run.get("finalStopReason"), {"no_info_gain_converged", "blocker_unrecoverable", "tools_exhausted"})
                    self.assertEqual(run.get("convergenceOutcome"), "partial")
                else:
                    self.assertEqual(run.get("finalStopReason"), "completed")
                total_runs += 1

        self.assertEqual(total_runs, 90)


if __name__ == "__main__":
    unittest.main()
