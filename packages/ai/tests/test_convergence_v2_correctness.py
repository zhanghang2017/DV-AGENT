"""V2 Convergence Correctness (Layer 1: 12 scenarios) & Historical Log Replay (Layer 2: 4338b96c)."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent import deliverables
from dv_agent.browser_state import RunBrowserState
from dv_agent.convergence import (
    bootstrap_convergence_state,
    build_convergence_snapshot,
    evaluate_convergence,
    extract_initial_targets,
)
from dv_agent.execution import ExecutionLedger, build_task_snapshot
from dv_agent.info_gain import evaluate_batch_info_gain, extract_execution_progress, normalize_target_id, normalize_tool_facts
from dv_agent.model import resolve_step_model_config
from dv_agent.react_loop import ReactLoopRunner
from dv_agent.state_machine import PlanExecuteStateMachine
from dv_agent.tool_registry import ToolRegistry


def _make_run(user_text: str, *, mode: str = "craft", extra: dict | None = None) -> dict:
    return {
        "runId": "r_v2_test",
        "tabId": "t1",
        "profileId": "p1",
        "status": "running",
        "mode": mode,
        "graphNode": "craft_node",
        "userGoal": user_text,
        "metrics": {},
        **(extra or {}),
    }


def _make_sm_env(reg: ToolRegistry, model_obj, *, user_text: str, settings: dict | None = None):
    run = _make_run(user_text)
    chat = {
        "id": "chat_v2",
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


class Layer1ConvergenceCorrectnessTests(unittest.TestCase):
    """Layer 1: All 12 convergence correctness scenarios from V2 Section 5."""

    def test_01_snapshot_and_skill_only_cannot_converge_success(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        state = bootstrap_convergence_state(
            run,
            user_text=run["userGoal"],
            first_tool_calls=[
                {"function": {"name": "skill_read", "arguments": json.dumps({"name": "css-debug"})}},
                {"function": {"name": "browser_snapshot", "arguments": "{}"}},
            ],
        )
        self.assertTrue(state["needsCausalEvidence"])
        self.assertEqual(state["targets"], ["#cfg", "#sources"])

        f_skill = normalize_tool_facts("skill_read", {"name": "css-debug"}, {"content": "check flex"}, call_id="c1", page_version=1)
        f_snap = normalize_tool_facts("browser_snapshot", {}, {"text": "page tree #cfg #sources"}, call_id="c2", page_version=1)
        rep = evaluate_batch_info_gain(run, [*f_skill, *f_snap], page_version=1)
        ev = evaluate_convergence(run, info_gain_report=rep, batch_tool_names=("skill_read", "browser_snapshot"), elapsed_ms=1500)

        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")
        self.assertFalse(ev["decision"]["evidenceSufficient"])

    def test_02_browser_inspect_unmatched_cannot_converge_success(self):
        run = _make_run("id cfg 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        facts = normalize_tool_facts(
            "browser_inspect",
            {"targets": ["#cfg"]},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{"targetId": "#cfg", "selector": "#cfg", "matched": False, "matchCount": 0, "limitations": ["element_not_found"]}],
            },
            call_id="c1",
            page_version=1,
        )
        rep = evaluate_batch_info_gain(run, facts, page_version=1)
        ev = evaluate_convergence(run, info_gain_report=rep, batch_tool_names=("browser_inspect",), elapsed_ms=1000)

        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")
        self.assertIn("#cfg", run["convergenceState"]["unmatchedTargets"])
        self.assertEqual(run["convergenceState"]["resolvedTargets"], [])

    def test_03_two_targets_only_one_found_cannot_converge_success(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        facts = normalize_tool_facts(
            "browser_inspect",
            {"targets": ["#cfg", "#sources"]},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [
                    {
                        "targetId": "#cfg",
                        "selector": "#cfg",
                        "matched": True,
                        "matchCount": 1,
                        "box": {"x": 10, "y": 20, "width": 300, "height": 100},
                        "computedStyles": {"margin-left": "0px"},
                        "matchedRules": [{"selector": "#cfg", "origin": "regular", "source": "a.css", "properties": {"margin-left": "0"}}],
                    },
                    {
                        "targetId": "#sources",
                        "selector": "#sources",
                        "matched": False,
                        "matchCount": 0,
                        "limitations": ["element_not_found"],
                    },
                ],
            },
            call_id="c1",
            page_version=1,
        )
        rep = evaluate_batch_info_gain(run, facts, page_version=1)
        ev = evaluate_convergence(run, info_gain_report=rep, batch_tool_names=("browser_inspect",), elapsed_ms=1200)

        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")
        self.assertEqual(run["convergenceState"]["resolvedTargets"], ["#cfg"])
        self.assertEqual(run["convergenceState"]["unmatchedTargets"], ["#sources"])

    def test_04_found_element_without_root_cause_continues(self):
        run = _make_run("id cfg 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        facts = normalize_tool_facts(
            "browser_inspect",
            {"targets": ["#cfg"]},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{
                    "targetId": "#cfg",
                    "selector": "#cfg",
                    "matched": True,
                    "matchCount": 1,
                    "dom": {"tagName": "div", "id": "cfg", "visible": True},
                    "box": {"x": 0, "y": 20, "width": 300, "height": 100},
                }],
            },
            call_id="c1",
            page_version=1,
        )
        rep = evaluate_batch_info_gain(run, facts, page_version=1)
        ev = evaluate_convergence(run, info_gain_report=rep, batch_tool_names=("browser_inspect",), elapsed_ms=1200)

        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")
        self.assertTrue(any("根因" in item for item in ev["decision"]["openItems"]))

    def test_05_two_targets_sharing_verified_root_cause_converges_success(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        # Locate + symptom for both elements
        f1 = normalize_tool_facts(
            "browser_inspect",
            {"targets": ["#cfg", "#sources"]},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [
                    {"targetId": "#cfg", "selector": "#cfg", "matched": True, "matchCount": 1, "box": {"x": 0, "y": 10, "width": 400, "height": 80}},
                    {"targetId": "#sources", "selector": "#sources", "matched": True, "matchCount": 1, "box": {"x": 0, "y": 100, "width": 400, "height": 80}},
                ],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1)

        # Shared root-cause + verification covering both #cfg and #sources
        f2 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": ".panel-container"},
            {
                "selector": ".panel-container",
                "coveredTargets": ["#cfg", "#sources"],
                "computedStyles": {"display": "flex", "justify-content": "flex-start"},
                "matchedRules": [{"selector": ".panel-container", "source": "layout.css", "properties": {"justify-content": "flex-start"}}],
                "verification": {"leftOffset": 0, "expectedCenterOffset": 200, "confirmed": True},
            },
            call_id="c2",
            page_version=1,
        )
        rep2 = evaluate_batch_info_gain(run, f2, page_version=1)
        ev = evaluate_convergence(run, info_gain_report=rep2, batch_tool_names=("browser_evaluate",), elapsed_ms=2400)

        self.assertTrue(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "finalize_success")
        self.assertTrue(ev["decision"]["evidenceSufficient"])
        self.assertEqual(ev["reason"], "evidence_sufficient")

    def test_06_four_no_gain_rounds_insufficient_evidence_is_partial_incomplete(self):
        reg = ToolRegistry()

        async def inspect_unmatched(args):
            return {
                "tool": "browser_inspect",
                "readOnly": True,
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{"targetId": "#cfg", "selector": "#cfg", "matched": False, "matchCount": 0, "limitations": ["element_not_found"]}],
            }

        reg.register(
            {"type": "function", "function": {"name": "browser_inspect", "parameters": {"type": "object", "properties": {"selector": {"type": "string"}}}}},
            inspect_unmatched,
            classification="readonly",
        )

        step = 0
        # Vary arguments slightly each round (semantic repetition rather than identical-arg circuit break)
        # so info_gain reaches 4 consecutive no-gain rounds and triggers no_info_gain_converged.
        arg_variants = [
            {"selector": "#cfg", "include": ["dom"]},
            {"selector": "#cfg", "include": ["box"]},
            {"selector": "#cfg", "include": ["styles"]},
            {"selector": "#cfg", "include": ["rules"]},
            {"selector": "#cfg", "include": ["ancestors"]},
        ]

        class RepeatModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if not tools:
                    return {"content": "未能找到 #cfg 元素，以下为已确认信息与缺口。", "tool_calls": []}
                args_obj = arg_variants[(step - 1) % len(arg_variants)]
                return {
                    "content": "",
                    "tool_calls": [{"id": f"c_{step}", "type": "function", "function": {"name": "browser_inspect", "arguments": json.dumps(args_obj)}}],
                }

        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(reg, RepeatModel(), user_text="为什么 #cfg 没有居中？")
        asyncio.run(sm.run())

        self.assertEqual(run.get("finalStopReason"), "no_info_gain_converged")
        self.assertEqual(run.get("convergenceOutcome"), "partial")
        self.assertEqual(run["convergenceDecision"]["action"], "finalize_partial")
        # P0-2: Must NOT be falsely marked completed!
        self.assertEqual(run.get("executionOutcome"), "incomplete")

    def test_07_budget_exhausted_insufficient_evidence_is_partial_incomplete(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        ev = evaluate_convergence(
            run,
            elapsed_ms=61_000,
            budget_exhausted=True,
            budget_reason_code="dynamic_budget_time",
            budget_reason_text="simple_diagnosis 任务已到达软时限",
        )
        self.assertTrue(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "finalize_partial")
        self.assertFalse(ev["decision"]["evidenceSufficient"])
        self.assertEqual(run["convergenceState"]["completionOutcome"], "partial")

    def test_08_and_09_conflict_blocks_success_and_authoritative_resolution_allows_success(self):
        run = _make_run("为什么 #cfg 没有居中？")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        f1 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#cfg"},
            {
                "selector": "#cfg",
                "box": {"x": 0, "y": 10, "width": 300, "height": 50},
                "computedStyles": {"margin-left": "auto"},
                "matchedRules": [{"selector": "#cfg", "source": "app.css", "properties": {"margin-left": "auto"}}],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1)

        # Contradictory observation on same pageVersion -> disputed!
        f2 = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#cfg"},
            {"selector": "#cfg", "computedStyles": {"margin-left": "0px"}},
            call_id="c2",
            page_version=1,
        )
        rep2 = evaluate_batch_info_gain(run, f2, page_version=1)
        self.assertEqual(rep2["counts"]["conflict"], 1)
        self.assertEqual(run["factLedger"]["#cfg::style.margin-left"]["status"], "disputed")

        ev_conflict = evaluate_convergence(run, info_gain_report=rep2, batch_tool_names=("browser_evaluate",), elapsed_ms=2000)
        self.assertFalse(ev_conflict["shouldConverge"])
        self.assertEqual(ev_conflict["phase"], "verifying_conflict")

        # Authoritative browser_inspect resolves the margin-left conflict -> now allowed to succeed!
        f3 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#cfg"},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{
                    "selector": "#cfg",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 0, "y": 10, "width": 300, "height": 50},
                    "computedStyles": {"margin-left": "0px"},
                }],
            },
            call_id="c3",
            page_version=1,
        )
        rep3 = evaluate_batch_info_gain(run, f3, page_version=1)
        self.assertGreaterEqual(rep3["counts"]["conflict_resolved"], 1)
        self.assertEqual(run["factLedger"]["#cfg::style.margin-left"]["status"], "active")
        self.assertTrue(all(c["resolved"] for c in run["factConflicts"]))

        ev_ok = evaluate_convergence(run, info_gain_report=rep3, batch_tool_names=("browser_inspect",), elapsed_ms=3000)
        self.assertTrue(ev_ok["shouldConverge"])
        self.assertEqual(ev_ok["decision"]["action"], "finalize_success")

    def test_10_page_reload_invalidates_old_evidence_and_blocks_stale_convergence(self):
        run = _make_run("为什么 #cfg 没有居中？")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        # Collect complete evidence on pageVersion=1
        f1 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#cfg"},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{
                    "selector": "#cfg",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 0, "y": 10, "width": 300, "height": 50},
                    "computedStyles": {"margin-left": "0px"},
                    "matchedRules": [{"selector": "#cfg", "source": "app.css", "properties": {"margin-left": "0px"}}],
                }],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1, page_url="https://app.test/v1")

        # Page reloads (pageVersion=2) with only an environment snapshot -> old facts MUST be superseded!
        f2 = normalize_tool_facts("browser_snapshot", {}, {"text": "reloaded page"}, call_id="c2", page_version=2)
        rep2 = evaluate_batch_info_gain(run, f2, page_version=2, page_url="https://app.test/v1")
        self.assertGreater(rep2["invalidatedFacts"], 0)
        self.assertEqual(run["factLedger"]["#cfg::style.margin-left"]["status"], "superseded")

        ev = evaluate_convergence(run, info_gain_report=rep2, batch_tool_names=("browser_snapshot",), elapsed_ms=4000)
        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")

    def test_11_post_compaction_snapshot_retains_facts_gaps_conflicts_and_budget(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        f1 = normalize_tool_facts(
            "browser_inspect",
            {"targets": ["#cfg"]},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{"selector": "#cfg", "matched": True, "matchCount": 1, "box": {"x": 0, "y": 0, "width": 200, "height": 40}}],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1)
        evaluate_convergence(run, batch_tool_names=("browser_inspect",), elapsed_ms=1500)

        snap = build_convergence_snapshot(run, remaining_budget={"remainingRequests": 4, "remainingTimeMs": 45000})
        self.assertIsNotNone(snap)
        self.assertEqual(snap["goal"], run["userGoal"])
        self.assertTrue(len(snap["satisfiedCriteria"]) >= 1)
        self.assertTrue(len(snap["unsatisfiedCriteria"]) >= 1)
        self.assertTrue(len(snap["activeFacts"]) >= 1)
        self.assertEqual(snap["remainingBudget"]["remainingRequests"], 4)

        task_snap = build_task_snapshot(run)
        self.assertIn("convergence", task_snap)
        self.assertIn("unsatisfiedCriteria", task_snap["convergence"])

    def test_12_edit_task_unverified_deliverables_cannot_converge_success(self):
        run = _make_run("帮我修改 #cfg 的样式并导出报告")
        run["deliverables"] = [{"id": "d1", "requirement": "report.md", "required": True}]
        bootstrap_convergence_state(run, user_text=run["userGoal"])

        ev = evaluate_convergence(run, batch_tool_names=("browser_inspect",), elapsed_ms=3000)
        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(ev["decision"]["action"], "continue")

    def test_target_normalization_no_substring_match_and_declared_vs_computed_separation(self):
        # Natural expressions
        targets = extract_initial_targets("id cfg 和 id=sources 以及 class card-box 没有居中")
        self.assertEqual(targets, ["#cfg", "#sources", ".card-box"])
        self.assertEqual(normalize_target_id('id="cfg"'), "#cfg")

        # No bidirectional substring matching: #cfg-wrapper must NOT satisfy #cfg!
        run = _make_run("id cfg 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        f_wrap = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#cfg-wrapper"},
            {
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{
                    "selector": "#cfg-wrapper",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 0, "y": 0, "width": 800, "height": 400},
                    "computedStyles": {"display": "block"},
                    "matchedRules": [{"selector": "#cfg-wrapper", "source": "a.css", "properties": {"display": "block"}}],
                }],
            },
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f_wrap, page_version=1)
        ev = evaluate_convergence(run, batch_tool_names=("browser_inspect",), elapsed_ms=1000)
        self.assertFalse(ev["shouldConverge"])
        self.assertEqual(run["convergenceState"]["resolvedTargets"], [])

        # Declared vs computed styles stored separately -> never conflict
        f_both = normalize_tool_facts(
            "browser_evaluate",
            {"selector": "#cfg"},
            {"selector": "#cfg", "declaredStyles": {"margin-left": "auto"}, "computedStyles": {"margin-left": "0px"}},
            call_id="c2",
            page_version=1,
        )
        rep = evaluate_batch_info_gain(run, f_both, page_version=1)
        self.assertEqual(rep["counts"]["conflict"], 0)
        self.assertIn("#cfg::declared.margin-left", run["factLedger"])
        self.assertIn("#cfg::style.margin-left", run["factLedger"])

    def test_single_stage_reasoning_schedule(self):
        run = _make_run("为什么 #cfg 没有居中？")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        cfg = {"id": "m1", "model": "m1", "reasoningEffort": "high"}

        # Initial task understanding -> keep user configured effort
        self.assertEqual(resolve_step_model_config(cfg, run=run, graph_node="craft_node", node_rounds=0)["reasoningEffort"], "high")
        # Routine tool execution (before target resolved) -> low
        self.assertEqual(resolve_step_model_config(cfg, run=run, graph_node="craft_node", node_rounds=1)["reasoningEffort"], "low")
        # Reasoning gap after target resolved (cause pending) -> medium (<= configured)
        run["convergenceState"]["resolvedTargets"] = ["#cfg"]
        self.assertEqual(resolve_step_model_config(cfg, run=run, graph_node="craft_node", node_rounds=1)["reasoningEffort"], "medium")
        # Conflict analysis -> keep user configured effort
        run["convergenceState"]["phase"] = "verifying_conflict"
        self.assertEqual(resolve_step_model_config(cfg, run=run, graph_node="craft_node", node_rounds=2)["reasoningEffort"], "high")
        # Final synthesis (no conflicts) -> low
        run["convergenceState"]["phase"] = "ready_to_answer"
        run["convergenceState"]["conflicts"] = []
        self.assertEqual(resolve_step_model_config(cfg, run=run, graph_node="craft_node", node_rounds=3, final_reply=True)["reasoningEffort"], "low")


class Layer2HistoricalLogReplayTests(unittest.TestCase):
    """Layer 2: Batch-by-batch replay of run 4338b96c-bb35-483c-a477-49a84a4721bc
    ('id cfg 和 id sources 没有居中，分析一下原因').
    """

    def test_replay_4338b96c_batch_by_batch_no_false_early_convergence_and_instance_invalidation(self):
        reg = ToolRegistry()
        page_mutations = 0
        inspect_calls = 0

        async def skill_read(args):
            return {"name": "css-layout-debug", "content": "Inspect computed styles, parent flex/grid, and matched rules."}

        async def browser_snapshot(args):
            return {"text": "RootWebArea\n  section#cfg\n  section#sources", "pageRevision": 1}

        async def browser_inspect(args):
            nonlocal inspect_calls
            inspect_calls += 1
            if inspect_calls == 1:
                # Batch 2: Wrong candidate / only #cfg located on rev 1 (instance A), #sources unmatched
                return {
                    "tool": "browser_inspect",
                    "readOnly": True,
                    "page": {"url": "https://app.local/settings", "pageRevision": 1},
                    "elements": [
                        {
                            "targetId": "#cfg",
                            "selector": "#cfg",
                            "matched": True,
                            "matchCount": 1,
                            "elementInstance": "div#cfg@#cfg#0@rev1",
                            "box": {"x": 16, "y": 80, "width": 600, "height": 220},
                            "computedStyles": {"margin-left": "0px"},
                        },
                        {
                            "targetId": "#sources",
                            "selector": "#sources",
                            "matched": False,
                            "matchCount": 0,
                            "limitations": ["element_not_found"],
                        },
                    ],
                }
            # Batch 3: Modal reopened / pageRevision=2, new element instances, BOTH #cfg and #sources matched with full cause + matchedRules
            return {
                "tool": "browser_inspect",
                "readOnly": True,
                "page": {"url": "https://app.local/settings", "pageRevision": 2},
                "elements": [
                    {
                        "targetId": "#cfg",
                        "selector": "#cfg",
                        "matched": True,
                        "matchCount": 1,
                        "elementInstance": "div#cfg@#cfg#0@rev2",
                        "box": {"x": 16, "y": 80, "width": 600, "height": 220},
                        "parentLayout": {"tagName": "main", "display": "flex", "justifyContent": "flex-start", "width": 1200},
                        "computedStyles": {"margin-left": "0px", "margin-right": "0px", "align-self": "auto"},
                        "matchedRules": [{"selector": ".modal-body > section", "origin": "regular", "source": "settings.css", "properties": {"margin": "0"}}],
                    },
                    {
                        "targetId": "#sources",
                        "selector": "#sources",
                        "matched": True,
                        "matchCount": 1,
                        "elementInstance": "div#sources@#sources#1@rev2",
                        "box": {"x": 16, "y": 320, "width": 600, "height": 220},
                        "parentLayout": {"tagName": "main", "display": "flex", "justifyContent": "flex-start", "width": 1200},
                        "computedStyles": {"margin-left": "0px", "margin-right": "0px", "align-self": "auto"},
                        "matchedRules": [{"selector": ".modal-body > section", "origin": "regular", "source": "settings.css", "properties": {"margin": "0"}}],
                    },
                ],
            }

        async def browser_click(args):
            nonlocal page_mutations
            page_mutations += 1
            return {"ok": True}

        reg.register({"type": "function", "function": {"name": "skill_read", "parameters": {"type": "object"}}}, skill_read, classification="readonly")
        reg.register({"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object"}}}, browser_snapshot, classification="readonly")
        reg.register({"type": "function", "function": {"name": "browser_inspect", "parameters": {"type": "object"}}}, browser_inspect, classification="readonly")
        reg.register({"type": "function", "function": {"name": "browser_click", "parameters": {"type": "object"}}}, browser_click, classification="side_effect")

        step = 0
        early_tools_closed = False

        class Replay4338Model:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step, early_tools_closed
                step += 1
                on_usage = kwargs.get("on_usage")
                if callable(on_usage):
                    on_usage({"promptTokens": 4000 + step * 500, "cachedTokens": 3000, "completionTokens": 200, "reasoningTokens": 500})
                if step == 1:
                    # Batch 1: skill_read + browser_snapshot (MUST NOT trigger early convergence!)
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "b1_skill", "type": "function", "function": {"name": "skill_read", "arguments": json.dumps({"name": "css-layout-debug"})}},
                            {"id": "b1_snap", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}},
                        ],
                    }
                if step == 2:
                    if not tools:
                        early_tools_closed = True
                        return {"content": "错误提前收敛！", "tool_calls": []}
                    # Batch 2: partial match on rev 1
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "b2_insp", "type": "function", "function": {"name": "browser_inspect", "arguments": json.dumps({"targets": ["#cfg", "#sources"]})}},
                        ],
                    }
                if step == 3:
                    if not tools:
                        early_tools_closed = True
                        return {"content": "错误提前收敛！", "tool_calls": []}
                    # Batch 3: full match on rev 2 after modal reopen
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "b3_insp", "type": "function", "function": {"name": "browser_inspect", "arguments": json.dumps({"targets": ["#cfg", "#sources"], "include": ["geometry", "parentLayout", "computedStyles", "matchedRules", "styleSources"]})}},
                        ],
                    }
                if not tools:
                    # Step 4: Convergence engine closed tools after full evidence -> final answer!
                    return {
                        "content": "诊断结论：`#cfg` 和 `#sources` 未居中的共同根因是父容器 `<main>` 为 `display: flex; justify-content: flex-start`，且 `settings.css` 中 `.modal-body > section` 规则将两者的 `margin` 设为 `0`。",
                        "tool_calls": [],
                    }
                # Would have kept exploring / mutating if not stopped
                return {
                    "content": "",
                    "tool_calls": [{"id": f"extra_{step}", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}],
                }

        run, _chat, _ledger, _rt, _ctx, _runner, sm = _make_sm_env(
            reg,
            Replay4338Model(),
            user_text="id cfg 和 id sources 没有居中，分析一下原因",
        )
        asyncio.run(sm.run())

        self.assertFalse(early_tools_closed, "Batch 1 (skill_read+snapshot) and Batch 2 (partial) MUST NOT converge early")
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertEqual(run.get("finalStopReason"), "evidence_sufficient")
        self.assertEqual(run.get("convergenceOutcome"), "complete")
        self.assertEqual(page_mutations, 0)
        self.assertLessEqual(run["metrics"]["modelRequests"], 5)
        self.assertLessEqual(run["metrics"]["toolCalls"], 8)
        # Verify rev 1 fact history recorded supersession when rev 2 arrived
        cfg_box = run["factLedger"].get("#cfg::box")
        self.assertIsNotNone(cfg_box)
        self.assertEqual(cfg_box["pageVersion"], "2")
        self.assertEqual(cfg_box["status"], "active")
        self.assertTrue(len(cfg_box.get("history") or []) >= 1)
        # Verify cache hit telemetry recorded in actualReasoningParams
        params_log = run["v3Metrics"]["actualReasoningParams"]
        self.assertTrue(any(p.get("cachedTokens") == 3000 and p.get("cacheHitRatio", 0) > 0 for p in params_log))


class V3ArchitectureSimplificationRegressionTests(unittest.TestCase):
    """V3 Section 6: All architecture simplification & domain-agnostic convergence regression cases."""

    def test_v3_01_same_task_different_phrasing_identical_resource_limits(self):
        prompts = [
            "query all records",
            "请帮我把当前系统里所有记录全部查询出来并整理一下" + "，详细说明每一项" * 60,
        ]
        snapshots = []
        for p in prompts:
            run = _make_run(p, mode="craft")
            bootstrap_convergence_state(run, user_text=p)
            ledger = ExecutionLedger(run, {})
            snapshots.append(ledger.budget_snapshot())
        self.assertEqual(snapshots[0]["maxRequests"], snapshots[1]["maxRequests"])
        self.assertEqual(snapshots[0]["maxActiveMs"], snapshots[1]["maxActiveMs"])

    def test_v3_02_ask_and_craft_modes_identical_resource_limits(self):
        run_ask = _make_run("query all records", mode="ask", extra={"metrics": {"modelRequests": 3}})
        run_craft = _make_run("query all records", mode="craft", extra={"metrics": {"modelRequests": 3}})
        bootstrap_convergence_state(run_ask, user_text="query all records")
        bootstrap_convergence_state(run_craft, user_text="query all records")
        ledger_ask = ExecutionLedger(run_ask, {})
        ledger_craft = ExecutionLedger(run_craft, {})
        self.assertEqual(ledger_ask.budget_snapshot()["maxRequests"], ledger_craft.budget_snapshot()["maxRequests"])
        self.assertEqual(ledger_ask.soft_land_info(), (None, None))
        self.assertEqual(ledger_craft.soft_land_info(), (None, None))

    def test_v3_03_calling_tool_search_does_not_change_budget_or_criteria(self):
        run = _make_run("query all records", mode="ask")
        bootstrap_convergence_state(run, user_text="query all records")
        ledger = ExecutionLedger(run, {})
        before_budget = ledger.budget_snapshot()
        before_criteria = list(run["convergenceState"]["completionCriteria"])

        evaluate_convergence(run, batch_tool_names=("tool_search",), elapsed_ms=5000)
        self.assertEqual(ledger.budget_snapshot()["maxRequests"], before_budget["maxRequests"])
        self.assertEqual(run["convergenceState"]["completionCriteria"], before_criteria)
        self.assertNotIn("taskType", run["convergenceState"])

    def test_v3_04_and_05_unknown_vertical_domain_and_batch_1000_records_with_trusted_progress(self):
        run = _make_run("对账 1000 条财务订单记录并核对差异", mode="craft")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        # Ordinary untrusted tool returning business 'page'/'cursor'/'progress' MUST NOT be trusted
        self.assertIsNone(extract_execution_progress({"page": 2, "cursor": "c2", "progress": 50}, trusted=False))
        self.assertIsNone(extract_execution_progress({"executionProgress": {"scope": "orders", "processed": 200, "total": 1000}}, trusted=False))

        # Trusted tool declaring supportsExecutionProgress advances work scope monotonically across 5 batches
        for batch_idx in range(1, 6):
            ep = extract_execution_progress(
                {"executionProgress": {"scope": "orders", "processed": batch_idx * 200, "total": 1000}},
                trusted=True,
            )
            self.assertIsNotNone(ep)
            rep = evaluate_batch_info_gain(run, [], progress_signals=[ep], page_version=1)
            self.assertTrue(rep["goalAdvanced"])
            self.assertTrue(rep["workScopeAdvanced"])
            self.assertEqual(rep["consecutiveNoGainRounds"], 0)
            ev = evaluate_convergence(run, info_gain_report=rep, has_untried_valid_path=False)
            self.assertEqual(ev["decision"]["action"], "continue")
            self.assertFalse(ev["shouldConverge"])

        # Compaction snapshot preserves progressByScope and real ledger remaining budget
        ledger = ExecutionLedger(run, {"executionLimits": {"maxModelRequests": 20}})
        snap = build_convergence_snapshot(run, remaining_budget={"remainingRequests": ledger.budget_snapshot()["remainingRequests"]})
        self.assertIn("orders", snap["progressByScope"])
        self.assertEqual(snap["progressByScope"]["orders"]["processed"], 1000)
        self.assertEqual(snap["remainingBudget"]["remainingRequests"], 20)

    def test_v3_06_repeated_modal_open_close_oscillation_triggers_no_gain(self):
        run = _make_run("排查 #cfg 为什么没有居中")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        modal_open = normalize_tool_facts("browser_inspect", {"selector": "#modal"}, {"page": {"pageRevision": 1}, "elements": [{"selector": "#modal", "matched": True, "computedStyles": {"display": "block"}}]}, call_id="m1", page_version=1)
        modal_closed = normalize_tool_facts("browser_inspect", {"selector": "#modal"}, {"page": {"pageRevision": 2}, "elements": [{"selector": "#modal", "matched": True, "computedStyles": {"display": "none"}}]}, call_id="m2", page_version=2)

        # Open -> Close -> Open -> Close -> Open (oscillating back to previously seen states)
        evaluate_batch_info_gain(run, modal_open, mutated_page=True, page_version=1)
        evaluate_batch_info_gain(run, modal_closed, mutated_page=True, page_version=2)
        r3 = evaluate_batch_info_gain(run, modal_open, mutated_page=True, page_version=3)
        r4 = evaluate_batch_info_gain(run, modal_closed, mutated_page=True, page_version=4)
        r5 = evaluate_batch_info_gain(run, modal_open, mutated_page=True, page_version=5)
        self.assertTrue(r3["oscillating"])
        self.assertFalse(r3["goalAdvanced"])
        self.assertEqual(r5["consecutiveNoGainRounds"], 3)
        ev3 = evaluate_convergence(run, info_gain_report=r5, has_untried_valid_path=False)
        self.assertEqual(ev3["decision"]["action"], "change_strategy")

        r6 = evaluate_batch_info_gain(run, modal_closed, mutated_page=True, page_version=6)
        self.assertEqual(r6["consecutiveNoGainRounds"], 4)
        ev4 = evaluate_convergence(run, info_gain_report=r6, has_untried_valid_path=False)
        self.assertEqual(ev4["decision"]["action"], "finalize_partial")

    def test_v3_07_continuously_fetching_unrelated_new_facts_triggers_no_gain(self):
        run = _make_run("id cfg 和 id sources 没有居中，分析一下原因")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        for i in range(1, 5):
            unrelated = normalize_tool_facts(
                "browser_inspect",
                {"selector": f"#unrelated-{i}"},
                {"page": {"pageRevision": 1}, "elements": [{"selector": f"#unrelated-{i}", "matched": True, "computedStyles": {"color": f"rgb({i},0,0)"}}]},
                call_id=f"u{i}",
                page_version=1,
            )
            rep = evaluate_batch_info_gain(run, unrelated, page_version=1)
            self.assertTrue(rep["observationChanged"])
            self.assertFalse(rep["goalAdvanced"])
            self.assertEqual(rep["consecutiveNoGainRounds"], i)
        ev = evaluate_convergence(run, info_gain_report=rep, has_untried_valid_path=False)
        self.assertEqual(ev["decision"]["action"], "finalize_partial")
        self.assertEqual(ev["reason"], "no_info_gain_converged")

    def test_v3_08_persistent_unresolvable_conflict_terminates_partial_after_bounded_exploration(self):
        run = _make_run("为什么 #cfg 没有居中？")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        f1 = normalize_tool_facts(
            "browser_inspect",
            {"selector": "#cfg"},
            {"page": {"pageRevision": 1}, "elements": [{"selector": "#cfg", "matched": True, "computedStyles": {"margin-left": "auto"}}]},
            call_id="c1",
            page_version=1,
        )
        evaluate_batch_info_gain(run, f1, page_version=1)
        # 4 rounds of contradictory/unresolvable low-confidence observations
        for i in range(4):
            f_bad = normalize_tool_facts(
                "browser_evaluate",
                {"selector": "#cfg"},
                {"selector": "#cfg", "computedStyles": {"margin-left": f"{i + 1}px"}},
                call_id=f"bad{i}",
                page_version=1,
            )
            rep = evaluate_batch_info_gain(run, f_bad, page_version=1)
            self.assertFalse(rep["goalAdvanced"])
        self.assertGreaterEqual(rep["consecutiveNoGainRounds"], 4)
        ev = evaluate_convergence(run, info_gain_report=rep, has_untried_valid_path=False)
        self.assertEqual(ev["decision"]["action"], "finalize_partial")
        self.assertFalse(ev["decision"]["evidenceSufficient"])

    def test_v3_09_model_premature_finish_without_evidence_rejected_then_completes(self):
        reg = ToolRegistry()

        async def browser_inspect(args):
            return {
                "tool": "browser_inspect",
                "readOnly": True,
                "page": {"url": "https://app.test", "pageRevision": 1},
                "elements": [{
                    "targetId": "#cfg",
                    "selector": "#cfg",
                    "matched": True,
                    "matchCount": 1,
                    "box": {"x": 16, "y": 80, "width": 600, "height": 220},
                    "computedStyles": {"margin-left": "0px"},
                    "matchedRules": [{"selector": "#cfg", "source": "app.css", "properties": {"margin-left": "0px"}}],
                }],
            }

        async def browser_snapshot(args):
            return {"text": "RootWebArea #cfg", "pageRevision": 1}

        reg.register({"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}}, browser_snapshot, classification="readonly")
        reg.register({"type": "function", "function": {"name": "browser_inspect", "parameters": {"type": "object", "properties": {}}}}, browser_inspect, classification="readonly")

        step = 0

        class PrematureModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal step
                step += 1
                if step == 1:
                    return {"content": "", "tool_calls": [{"id": "s1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]}
                if step == 2:
                    # Prematurely claims done after only a snapshot!
                    return {"content": "已经分析完毕，应该是 flexbox 问题。", "tool_calls": []}
                if step == 3:
                    # After runtime rejects premature finish, calls browser_inspect
                    return {"content": "", "tool_calls": [{"id": "s3", "type": "function", "function": {"name": "browser_inspect", "arguments": '{"selector":"#cfg"}'}}]}
                return {"content": "实测确认：#cfg 未居中原因是 app.css 中 margin-left: 0px。", "tool_calls": []}

        run, chat, ledger, rt, ctx, runner, sm = _make_sm_env(
            reg, PrematureModel(), user_text="id cfg 没有居中，分析一下原因"
        )
        asyncio.run(sm.run())
        self.assertGreaterEqual(step, 4, "Runtime must reject premature finish on step 2 and require evidence")
        self.assertEqual(run.get("executionOutcome"), "completed")
        self.assertEqual(run.get("finalStopReason"), "evidence_sufficient")

    def test_v3_10_user_strict_execution_limits_strictly_enforced(self):
        reg = ToolRegistry()

        async def browser_snapshot(args):
            return {"text": "RootWebArea", "pageRevision": 1}

        reg.register({"type": "function", "function": {"name": "browser_snapshot", "parameters": {"type": "object", "properties": {}}}}, browser_snapshot, classification="readonly")

        calls = 0

        class SlowModel:
            async def complete(self, config, key, messages, tools, delta, **kwargs):
                nonlocal calls
                calls += 1
                if tools:
                    return {"content": "", "tool_calls": [{"id": f"c{calls}", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]}
                return {"content": "已达用户限制，输出阶段性结果。", "tool_calls": []}

        run, chat, ledger, rt, ctx, runner, sm = _make_sm_env(
            reg, SlowModel(), user_text="对未知领域系统执行深度核查", settings={"executionLimits": {"maxModelRequests": 3}}
        )
        asyncio.run(sm.run())
        self.assertLessEqual(run["metrics"]["modelRequests"], 3)
        self.assertEqual(run.get("executionOutcome"), "incomplete")
        self.assertEqual(run.get("convergenceOutcome"), "partial")


if __name__ == "__main__":
    unittest.main()
