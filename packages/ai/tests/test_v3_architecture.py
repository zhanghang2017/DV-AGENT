"""DV-AGENT V3 generic decision quality, context resources, reference budgets, completion credibility, and provider-agnostic decoupling tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from dv_agent.capability_contracts import (
    check_capability_contract_pre_dispatch,
    extract_skill_capability_contracts,
    record_capability_decision,
    register_active_capability_contracts,
)
from dv_agent.compact import _micro_compact_slice
from dv_agent.context_resources import (
    build_compact_recovery_index,
    record_post_compact_reread,
    register_context_resource,
    touch_resource_access,
)
from dv_agent.errors import AppError
from dv_agent.explore import guard_reads, handoff, prepare
from dv_agent.reliability import completion_record, evidence_supports_dimension, record_evidence
from dv_agent.state_machine import get_verification_policy, register_task_requirements
from dv_agent.tool_registry import ToolRegistry
from dv_agent.workspace_tools import register_workspace_tools


class V3CapabilityContractsTests(unittest.TestCase):
    def _build_provider_registry(
        self,
        *,
        preferred_tool: str,
        fallback_tool: str,
        cap_name: str,
        fallback_cap_id: str,
        limitation: str,
        required_ev: str,
    ) -> ToolRegistry:
        reg = ToolRegistry()
        reg.register(
            {
                "type": "function",
                "function": {
                    "name": preferred_tool,
                    "description": "Preferred structured tool",
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            },
            lambda args: {"ok": True},
            capabilities={
                "contract": {
                    "id": f"{preferred_tool}-cap",
                    "provides": [cap_name],
                    "preference": "preferred",
                }
            },
        )
        reg.register(
            {
                "type": "function",
                "function": {
                    "name": fallback_tool,
                    "description": "Fallback tool",
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            },
            lambda args: {"ok": True},
            capabilities={
                "contract": {
                    "id": fallback_cap_id,
                    "provides": ["custom-fallback"],
                    "preference": "fallback",
                    "fallbackFor": [cap_name],
                    "limitations": [limitation],
                    "requiredEvidence": [required_ev],
                },
                "affectsRequiredConstraint": True,
            },
        )
        return reg

    def test_fallback_rejected_without_verifiable_evidence_and_allowed_with_real_evidence(self):
        reg = self._build_provider_registry(
            preferred_tool="structured_render",
            fallback_tool="fallback_render",
            cap_name="structured-rendering",
            fallback_cap_id="alt-renderer",
            limitation="no-native-data-binding",
            required_ev="probe-or-error",
        )
        run: dict = {"runId": "r1"}
        desc = reg.descriptor("fallback_render")

        # 1. Bare call without evidence is rejected pre-dispatch.
        with self.assertRaises(AppError) as ctx:
            check_capability_contract_pre_dispatch(
                run=run, tool_name="fallback_render", desc=desc, args={"id": "t1"}, registry=reg
            )
        self.assertEqual(ctx.exception.code, "FALLBACK_EVIDENCE_REQUIRED")
        self.assertEqual(run["v3Metrics"]["unsupportedFallbackCount"], 1)

        # 2. Model's own bare claim "unsupported" without verifiable evidence ref still fails requiredEvidence.
        record_capability_decision(
            run,
            {
                "selected": "alt-renderer",
                "reason": "unsupported",
                "evidenceRefs": ["fake-nonexistent-ref"],
            },
        )
        with self.assertRaises(AppError) as ctx2:
            check_capability_contract_pre_dispatch(
                run=run, tool_name="fallback_render", desc=desc, args={"id": "t1"}, registry=reg
            )
        self.assertEqual(ctx2.exception.code, "FALLBACK_EVIDENCE_REQUIRED")

        # 3. Once real verifiable evidence exists (e.g., prior tool error), fallback succeeds and records degraded delivery.
        run["toolErrorEvidence"] = ["call-err-1"]
        record_capability_decision(
            run,
            {
                "selected": "alt-renderer",
                "reason": "preferred tool returned unsupported feature",
                "evidenceRefs": ["call-err-1"],
                "tradeoffs": ["reduced editability"],
            },
        )
        res = check_capability_contract_pre_dispatch(
            run=run, tool_name="fallback_render", desc=desc, args={"id": "t1"}, registry=reg
        )
        self.assertTrue(res["checked"])
        self.assertEqual(run["v3Metrics"]["capabilityFallbackCount"], 1)
        self.assertEqual(len(run["degradedDeliveries"]), 1)
        self.assertIn("no-native-data-binding", run["degradedDeliveries"][0]["limitations"])

    def test_arbitrary_script_tool_never_marked_contract_verified(self):
        reg = ToolRegistry()
        reg.register(
            {
                "type": "function",
                "function": {"name": "script_eval", "description": "eval", "parameters": {"type": "object"}},
            },
            lambda args: {"ok": True},
            capabilities={"access": "eval", "contract": {"id": "eval-cap", "preference": "normal"}},
        )
        run: dict = {"runId": "r2"}
        res = check_capability_contract_pre_dispatch(
            run=run, tool_name="script_eval", desc=reg.descriptor("script_eval"), args={}, registry=reg
        )
        self.assertFalse(res["checked"])
        self.assertEqual(res["reason"], "arbitrary_script_boundary")

    def test_skill_contract_extraction_and_legacy_compatibility(self):
        skill_with_contract = (
            "---\n"
            "name: demo-skill\n"
            "capabilityContracts:\n"
            "  - id: native-chart\n"
            "    provides: [chart-rendering]\n"
            "    preference: preferred\n"
            "  - id: raw-canvas\n"
            "    preference: fallback\n"
            "    fallbackFor: [chart-rendering]\n"
            "    limitations: [static-only]\n"
            "---\n"
            "# Guide\n"
        )
        contracts = extract_skill_capability_contracts(skill_with_contract, skill_id="s1")
        self.assertEqual(len(contracts), 2)
        run: dict = {}
        register_active_capability_contracts(run, contracts, source="skill:s1")
        recovery = build_compact_recovery_index(run)
        self.assertIn("native-chart", recovery["contracts"])
        self.assertIn("static-only", recovery["contracts"])

        # Legacy skill without contracts remains completely compatible.
        legacy_contracts = extract_skill_capability_contracts("# Plain legacy skill\nNo frontmatter.", skill_id="s0")
        self.assertEqual(legacy_contracts, [])

    def test_three_distinct_virtual_providers_behave_identically(self):
        providers = [
            ("alpha_structured", "alpha_fallback", "alpha-core", "alpha-fb", "alpha-limit", "alpha-ev"),
            ("beta_native", "beta_legacy", "beta-engine", "beta-fb", "beta-limit", "beta-ev"),
            ("gamma_primary", "gamma_escape", "gamma-ops", "gamma-fb", "gamma-limit", "gamma-ev"),
        ]
        outcomes = []
        for pref, fb, cap, fb_id, lim, req_ev in providers:
            reg = self._build_provider_registry(
                preferred_tool=pref,
                fallback_tool=fb,
                cap_name=cap,
                fallback_cap_id=fb_id,
                limitation=lim,
                required_ev=req_ev,
            )
            run: dict = {"runId": f"run-{pref}"}
            desc = reg.descriptor(fb)
            blocked_code = None
            try:
                check_capability_contract_pre_dispatch(run=run, tool_name=fb, desc=desc, args={"id": "x"}, registry=reg)
            except AppError as err:
                blocked_code = err.code
            run["toolErrorEvidence"] = ["ev-real-1"]
            record_capability_decision(run, {"selected": fb_id, "reason": "verified error", "evidenceRefs": ["ev-real-1"]})
            ok_res = check_capability_contract_pre_dispatch(run=run, tool_name=fb, desc=desc, args={"id": "x"}, registry=reg)
            outcomes.append((blocked_code, ok_res["checked"], run["v3Metrics"]["unsupportedFallbackCount"], run["v3Metrics"]["capabilityFallbackCount"]))
        self.assertEqual(len(set(outcomes)), 1)
        self.assertEqual(outcomes[0], ("FALLBACK_EVIDENCE_REQUIRED", True, 1, 1))


class V3ContextResourcesAndCompactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_critical_resource_survives_micro_compact_and_recovery_index(self):
        run: dict = {"runId": "r-res", "metrics": {"modelRequests": 5}}
        register_context_resource(
            run,
            ref="ref:core-spec",
            role="source",
            importance="critical",
            version="v1",
            last_accessed_round=1,
            summary="Core input specification with exact parameters",
            source_call_id="c1",
        )
        register_context_resource(
            run,
            ref="ref:stale-obs",
            role="observation",
            importance="normal",
            version="v1",
            last_accessed_round=1,
            summary="Old observation",
            source_call_id="c2",
        )
        messages = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "fetch_data", "arguments": '{"id":"core"}'}},
                {"id": "c2", "type": "function", "function": {"name": "fetch_data", "arguments": '{"id":"stale"}'}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "name": "fetch_data", "content": json.dumps({"resultRef": "ref:core-spec", "body": "A" * 3000})},
            {"role": "tool", "tool_call_id": "c2", "name": "fetch_data", "content": json.dumps({"resultRef": "ref:stale-obs", "body": "B" * 3000})},
        ]
        compacted, evicted = await _micro_compact_slice(
            messages,
            target_tokens_to_save=500,
            active_resource_token_cap=5000,
            context_resources=run["contextResources"],
            current_round=10,
        )
        evicted_ids = {e["callId"] for e in evicted}
        self.assertIn("c2", evicted_ids)
        self.assertNotIn("c1", evicted_ids)

        # Even across two compactions, recovery index preserves critical resource within 4K token budget.
        idx1 = build_compact_recovery_index(run)
        idx2 = build_compact_recovery_index(run)
        self.assertEqual(idx1["resources"][0]["ref"], "ref:core-spec")
        self.assertEqual(idx2["resources"][0]["ref"], "ref:core-spec")
        self.assertLessEqual(idx2["estimatedTokens"], 4000)
        self.assertEqual(run["v3Metrics"]["criticalResourceRetentionRate"], 1.0)

    def test_post_compact_reread_distinguishes_folded_vs_ordinary_pagination_and_version_invalidation(self):
        run: dict = {
            "runId": "r-reread",
            "metrics": {"modelRequests": 10},
            "compactEvents": [{"mode": "micro", "afterModelRequests": 8, "foldedRefs": ["ref:folded-1"], "foldedCallIds": ["c-folded"]}],
        }
        # Ordinary pagination of an unfolded ref does NOT count as post-compact reread.
        self.assertFalse(record_post_compact_reread(run, ref_or_call_id="ref:unfolded-2", round_idx=10))
        self.assertEqual((run.get("v3Metrics") or {}).get("postCompactRereads", 0), 0)

        # Reading an actually folded ref counts and boosts retention weight.
        self.assertTrue(record_post_compact_reread(run, ref_or_call_id="ref:folded-1", round_idx=10))
        self.assertTrue(record_post_compact_reread(run, ref_or_call_id="ref:folded-1", round_idx=11))
        self.assertEqual(run["v3Metrics"]["postCompactRereads"], 2)
        cres = next(r for r in run["contextResources"] if r["ref"] == "ref:folded-1")
        self.assertEqual(cres["importance"], "critical")

        # ResourceAccess tracks ranges and auto-invalidates on version change.
        acc1 = touch_resource_access(run, ref="doc:1", version="v1", range_pair=(0, 1000), query="foo", round_idx=1, total_chars=3000)
        self.assertFalse(acc1["rangeAlreadyRead"])
        self.assertEqual(acc1["uncoveredRanges"], [[1000, 3000]])
        acc2 = touch_resource_access(run, ref="doc:1", version="v1", range_pair=(0, 1000), query="foo", round_idx=2, total_chars=3000)
        self.assertTrue(acc2["rangeAlreadyRead"])
        self.assertTrue(acc2["queryAlreadyRun"])
        acc3 = touch_resource_access(run, ref="doc:1", version="v2", range_pair=(0, 1000), query="foo", round_idx=3, total_chars=3000)
        self.assertTrue(acc3["versionChanged"])
        self.assertFalse(acc3["rangeAlreadyRead"])
        self.assertFalse(acc3["queryAlreadyRun"])


class V3CompletionAndEvidenceTests(unittest.TestCase):
    def test_empty_requirements_distinguishes_plain_qa_from_unverified_mutation(self):
        # 1. Plain Q&A with no mutations -> completed / not_required.
        qa_run: dict = {"runId": "r-qa"}
        qa_rec = completion_record(qa_run, [], [])
        self.assertEqual(qa_rec["outcome"], "completed")
        self.assertEqual(qa_rec["verificationStatus"], "not_required")
        self.assertFalse(qa_rec["unverified"])

        # 2. Mutation with no verification planned and untrusted receipt -> unverified / not_planned.
        mut_run: dict = {
            "runId": "r-mut",
            "executionFacts": {
                "appliedMutations": [{"callId": "c1", "tool": "mutate_x", "trustLevel": "tool_reported", "verified": False}],
                "blockers": [],
                "verifiedRefs": [],
            },
        }
        mut_rec = completion_record(mut_run, [], [])
        self.assertEqual(mut_rec["outcome"], "unverified")
        self.assertEqual(mut_rec["verificationStatus"], "not_planned")
        self.assertTrue(mut_rec["unverified"])

        # 3. Trusted self-verified mutation receipt -> completed / verified.
        verified_run: dict = {
            "runId": "r-ver",
            "executionFacts": {
                "appliedMutations": [{"callId": "c1", "tool": "mutate_x", "trustLevel": "host_verified", "verified": True}],
                "blockers": [],
                "verifiedRefs": ["c1"],
            },
        }
        ver_rec = completion_record(verified_run, [], [])
        self.assertEqual(ver_rec["outcome"], "completed")
        self.assertEqual(ver_rec["verificationStatus"], "verified")
        self.assertFalse(ver_rec["unverified"])

    def test_evidence_dimensions_cannot_auto_substitute_and_degraded_delivery_visible(self):
        run: dict = {"runId": "r-ev"}
        ev_exec = record_evidence(run, evidence_id="ev-1", resource_id="res-1", method="execution", claims=["applied"], source_call_id="c1")
        ev_vis = record_evidence(run, evidence_id="ev-2", resource_id="res-1", method="visual", claims=["layout"], source_call_id="c2")
        self.assertTrue(evidence_supports_dimension(ev_exec, "execution"))
        self.assertFalse(evidence_supports_dimension(ev_exec, "visual"))
        self.assertFalse(evidence_supports_dimension(ev_exec, "state"))
        self.assertTrue(evidence_supports_dimension(ev_vis, "visual"))

        # Degraded delivery affecting required constraint blocks completed.
        run["degradedDeliveries"] = [
            {"capabilityId": "fallback-x", "limitations": ["no-native-binding"], "affectsRequired": True}
        ]
        rec = completion_record(run, [], [])
        self.assertFalse(rec["canComplete"])
        self.assertEqual(rec["outcome"], "partial")
        self.assertTrue(any("no-native-binding" in issue for issue in rec["remainingIssues"]))

    def test_verification_without_todo_and_research_without_visual(self):
        run: dict = {"runId": "r-no-todo"}
        # Research requirement (citation) does not trigger visual verification.
        register_task_requirements(
            run,
            [{"id": "req-1", "kind": "verification", "description": "核实来源引用", "verification": {"method": "citation"}}],
        )
        self.assertEqual(get_verification_policy(run)["mode"], "none")
        # Visual requirement without Todo activates visual verification cleanly.
        register_task_requirements(
            run,
            [{"id": "req-2", "kind": "verification", "description": "核对视觉布局", "verification": {"method": "visual", "targetId": "target-1"}}],
        )
        pol = get_verification_policy(run)
        self.assertEqual(pol["mode"], "visual")
        self.assertIn("target-1", pol["requiredTargetIds"])


class V3ReferenceBudgetAndExploreTests(unittest.IsolatedAsyncioTestCase):
    async def test_hard_reference_budget_enforces_outline_and_targeted_read_even_without_explore(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "demo-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Demo Skill\nEntry guide.", encoding="utf-8")
            (skill_dir / "large.md").write_text("# Large Doc\n" + ("keyword-match line\n" + "x" * 200 + "\n") * 60, encoding="utf-8")

            reg = ToolRegistry()
            run: dict = {"runId": "r-ref", "_refReadTracker": {"totalChars": 50000}}
            chat: dict = {"messages": [], "traces": []}
            session = SimpleNamespace(context=SimpleNamespace(chat=chat), checkpoint=lambda: asyncio.sleep(0))
            config = SimpleNamespace(settings={"skills": [{"id": "s1", "name": "demo", "directory": str(skill_dir), "enabled": True}]})

            async def dummy_host(_method, _params):
                return {}

            register_workspace_tools(reg, session, run, dummy_host, config)

            # Without explore registered, over-48K single large file returns outline instead of dumping full text.
            out = await reg.call("skill_read", {"id": "s1", "file": "large.md"})
            self.assertIsInstance(out, dict)
            self.assertTrue(out.get("budgetLimited"))
            self.assertNotIn("exploreSuggestion", out)

            # Targeted query/offset read still works when explore is disabled and respects 4K cap.
            targeted = await reg.call("skill_read", {"id": "s1", "file": "large.md", "offset": 0, "limit": 8000})
            self.assertEqual(targeted["limit"], 4000)
            self.assertLessEqual(len(targeted["text"]), 4000)
            self.assertTrue(targeted["exceptionBudgetApplied"])

            queried = await reg.call("skill_read", {"id": "s1", "file": "large.md", "query": "keyword-match"})
            self.assertGreater(queried["matchCount"], 0)
            self.assertLessEqual(len(queried["excerpt"]), 4000)

    async def test_explore_contract_fields_and_permission_isolation(self):
        # Permission isolation: write/eval/explore tools are stripped by guard_reads.
        reg = ToolRegistry()
        reg.register(
            {"type": "function", "function": {"name": "read_doc", "parameters": {"type": "object"}}},
            lambda args: {"ok": True},
            classification="readonly",
            capabilities={"exploreEligible": True},
        )
        reg.register(
            {"type": "function", "function": {"name": "write_doc", "parameters": {"type": "object"}}},
            lambda args: {"ok": True},
            classification="side_effect",
            capabilities={"exploreEligible": True, "access": "write"},
        )
        reg.register(
            {"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}},
            lambda args: {"ok": True},
            classification="readonly",
            capabilities={"exploreEligible": True},
        )
        sources: list[dict] = []
        child_reg = guard_reads(reg, sources)
        self.assertIn("read_doc", child_reg.entries)
        self.assertNotIn("write_doc", child_reg.entries)
        self.assertNotIn("explore", child_reg.entries)

        # Handoff emits canonical ExplorationResult fields (findings, constraints, alternatives, sourceRefs, unresolved).
        parent = SimpleNamespace(run={"runId": "r-p"}, runtime=SimpleNamespace(host=None))
        entry: dict = {}
        res = await handoff(
            {
                "id": "t1",
                "output": json.dumps({
                    "findings": ["fact A"],
                    "constraints": ["must use v2 schema"],
                    "alternatives": ["option B"],
                    "sources": [1],
                    "gaps": [],
                }),
            },
            [{"tool": "read_doc", "origin": "builtin", "method": "read_doc", "location": {"file": "a.md"}}],
            parent,
            entry,
        )
        self.assertEqual(res["status"], "complete")
        self.assertEqual(res["findings"], ["fact A"])
        self.assertEqual(res["constraints"], ["must use v2 schema"])
        self.assertEqual(res["alternatives"], ["option B"])
        self.assertEqual(len(res["sourceRefs"]), 1)
        self.assertEqual(res["unresolved"], [])
        self.assertGreater(parent.run["v3Metrics"]["exploreTotalTokens"], 0)


class V41ReferenceRouterAndConvergenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_predictive_48k_budget_blocks_47k_plus_15k_and_3k_and_fake_targeted_read(self):
        from dv_agent.reference_router import (
            HARD_BUDGET_CHARS,
            is_genuine_targeted_read,
            release_inline_budget,
            reserve_inline_budget,
        )

        # offset=0 without limit or empty query must NOT count as genuine targeted read
        self.assertFalse(is_genuine_targeted_read({"id": "s1", "file": "a.md", "offset": 0}))
        self.assertFalse(is_genuine_targeted_read({"id": "s1", "file": "a.md", "query": "   "}))
        self.assertTrue(is_genuine_targeted_read({"id": "s1", "file": "a.md", "offset": 4000, "limit": 2000}))
        self.assertTrue(is_genuine_targeted_read({"id": "s1", "file": "a.md", "query": "schema"}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SKILL.md").write_text("# Entry\n", encoding="utf-8")
            (root / "f15k.md").write_text("# Big\n" + ("X" * 15000), encoding="utf-8")
            (root / "f3k.md").write_text("# Med\n" + ("Y" * 3000), encoding="utf-8")
            (root / "f500.md").write_text("# Small\n" + ("Z" * 500), encoding="utf-8")

            reg = ToolRegistry()
            run: dict = {
                "runId": "r-pred",
                "profileId": "p1",
                "_refReadTracker": {"profileId": "p1", "totalChars": 47000},
            }
            session = SimpleNamespace(context=None, execution=None, media=None)
            config = SimpleNamespace(settings={"skills": [{"id": "s1", "name": "s1", "enabled": True, "directory": str(root)}]})
            register_workspace_tools(reg, session, run, lambda *a, **k: {}, config)

            # 47K + 15K -> predictively blocked before inlining
            res15 = await reg.call("skill_read", {"id": "s1", "file": "f15k.md"})
            self.assertIsInstance(res15, dict)
            self.assertTrue(res15.get("budgetLimited"))
            self.assertEqual(res15.get("remainingReferenceChars"), 1000)

            # 47K + 3K -> predictively blocked before inlining
            res3 = await reg.call("skill_read", {"id": "s1", "file": "f3k.md"})
            self.assertIsInstance(res3, dict)
            self.assertTrue(res3.get("budgetLimited"))

            # Fake targeted read (offset=0, no limit) still blocked predictively
            res_fake = await reg.call("skill_read", {"id": "s1", "file": "f3k.md", "offset": 0})
            self.assertIsInstance(res_fake, dict)
            self.assertTrue(res_fake.get("budgetLimited"))

            # 47K + 500 -> fits within remaining 1000 chars and settles cleanly
            res_small = await reg.call("skill_read", {"id": "s1", "file": "f500.md"})
            self.assertIsInstance(res_small, str)
            self.assertIn("Z" * 500, res_small)

            # Concurrent reservation prevents exceeding HARD_BUDGET_CHARS
            run_conc: dict = {"runId": "r-conc", "profileId": "p1", "_refReadTracker": {"profileId": "p1", "totalChars": 40000}}
            ok1, tok1, _ = reserve_inline_budget(run_conc, 6000, per_call_limit=HARD_BUDGET_CHARS)
            ok2, tok2, _ = reserve_inline_budget(run_conc, 6000, per_call_limit=HARD_BUDGET_CHARS)
            self.assertTrue(ok1)
            self.assertFalse(ok2)
            release_inline_budget(run_conc, tok1)
            ok3, _tok3, _ = reserve_inline_budget(run_conc, 6000, per_call_limit=HARD_BUDGET_CHARS)
            self.assertTrue(ok3)

    async def test_real_runtime_auto_explore_separation_anti_recursion_and_degradation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SKILL.md").write_text("# Entry\n", encoding="utf-8")
            (root / "a.md").write_text("# Doc A\n" + ("A" * 10000), encoding="utf-8")
            (root / "b.md").write_text("# Doc B\n" + ("B" * 10000), encoding="utf-8")
            (root / "c.md").write_text("# Doc C\n" + ("C" * 10000), encoding="utf-8")
            (root / "huge.md").write_text("# Huge\n" + ("H" * 18000), encoding="utf-8")

            explore_calls: list[dict] = []

            async def mock_explore(payload):
                explore_calls.append(payload)
                return {
                    "results": [
                        {
                            "id": "auto-explore-refs",
                            "status": "complete",
                            "findings": ["Doc B supports mode X", "Doc C requires field Y"],
                            "constraints": ["max 5 items"],
                            "sourceRefs": ["skill_read:{\"file\":\"b.md\"}"],
                            "unresolved": [],
                        }
                    ]
                }

            reg = ToolRegistry()
            reg.register(
                {"type": "function", "function": {"name": "explore", "description": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            run: dict = {"runId": "r-auto", "profileId": "p1"}
            session = SimpleNamespace(context=None, execution=None, media=None)
            config = SimpleNamespace(settings={"skills": [{"id": "s-auto", "name": "s-auto", "enabled": True, "directory": str(root)}]})
            register_workspace_tools(reg, session, run, lambda *a, **k: {}, config)

            # 1. Batch exceeding 16K triggers REAL runtime auto-Explore; files contains ONLY raw text, exploration holds summary.
            res = await reg.call("skill_read", {"id": "s-auto", "files": ["a.md", "b.md", "c.md"]})
            self.assertEqual(len(explore_calls), 1)
            self.assertEqual(list(res["files"].keys()), ["a.md"])
            self.assertIn("A" * 10000, res["files"]["a.md"])
            self.assertEqual(res["deferredFiles"], ["b.md", "c.md"])
            self.assertEqual(res["exploration"]["status"], "completed")
            self.assertIn("Doc B supports mode X", res["exploration"]["findings"])
            self.assertEqual(run["v3Metrics"]["routedToExploreCount"], 1)

            # 2. First file exceeding 16K batch budget is deferred cleanly (never penetrates batch limit).
            res_first = await reg.call("skill_read", {"id": "s-auto", "files": ["huge.md", "b.md"]})
            self.assertNotIn("huge.md", res_first["files"])
            self.assertIn("huge.md", res_first["deferredFiles"])
            self.assertEqual(len(explore_calls), 2)

            # 3. Anti-recursion: inside exploration/child run, auto-Explore NEVER triggers.
            child_run: dict = {"runId": "r-child", "parentRunId": "r-auto", "exploration": True, "profileId": "p1"}
            reg_child = ToolRegistry()
            reg_child.register(
                {"type": "function", "function": {"name": "explore", "description": "explore", "parameters": {"type": "object"}}},
                mock_explore,
            )
            child_session = SimpleNamespace(
                context=None,
                execution=None,
                media=None,
                allowed_skills={"s-auto"},
                explore_catalog=lambda: {"s-auto": {"id": "s-auto", "name": "s-auto", "enabled": True, "directory": str(root)}},
            )
            register_workspace_tools(reg_child, child_session, child_run, lambda *a, **k: {}, config)
            before_calls = len(explore_calls)
            child_res = await reg_child.call("skill_read", {"id": "s-auto", "files": ["a.md", "b.md"]})
            self.assertEqual(len(explore_calls), before_calls)
            self.assertNotIn("exploration", child_res)

            # 4. Error degradation: explore failure degrades cleanly without crashing skill_read.
            async def failing_explore(_payload):
                raise RuntimeError("backend unavailable")

            reg_fail = ToolRegistry()
            reg_fail.register(
                {"type": "function", "function": {"name": "explore", "description": "explore", "parameters": {"type": "object"}}},
                failing_explore,
            )
            run_fail: dict = {"runId": "r-fail", "profileId": "p1"}
            register_workspace_tools(reg_fail, session, run_fail, lambda *a, **k: {}, config)
            res_fail = await reg_fail.call("skill_read", {"id": "s-auto", "files": ["a.md", "b.md", "c.md"]})
            self.assertIn("a.md", res_fail["files"])
            self.assertEqual(res_fail["exploration"]["status"], "degraded")
            self.assertIn("auto_explore_error", res_fail["exploration"]["reason"])

    def test_exploration_stalled_summary_without_forcing_write(self):
        from dv_agent.execution import build_exploration_stalled_summary

        run = {
            "taskState": {"knownFacts": ["API v2 confirmed"], "openQuestions": ["Which pagination cursor?"]},
        }
        summary = build_exploration_stalled_summary(run, repeated_resources=["doc:api.md"])
        self.assertEqual(summary["type"], "exploration_stalled")
        self.assertEqual(summary["knownFacts"], ["API v2 confirmed"])
        self.assertEqual(summary["openQuestions"], ["Which pagination cursor?"])
        self.assertEqual(summary["repeatedResources"], ["doc:api.md"])
        self.assertIn("delegate-research", summary["availableActions"])
        self.assertIn("narrow-scope", summary["availableActions"])


if __name__ == "__main__":
    unittest.main()
