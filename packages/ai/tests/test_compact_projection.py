import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dv_agent.compact import (
    compact_history,
    compute_projection_fingerprint,
    estimate_request_tokens,
    resolve_context_budget,
    resolve_effective_output_limit,
)
from dv_agent.context_projection import (
    compute_history_digest,
    evict_tool_bodies_lru,
    lowest_trust_level,
    validate_candidate_projection,
)
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.interaction_units import (
    default_compact_split,
    earlier_legal_split,
    message_origin,
    parse_interaction_units,
    with_origin,
)
from dv_agent.react_context import ContextService


class CompactProjectionTests(unittest.IsolatedAsyncioTestCase):
    def test_origin_metadata_orthogonal_and_ignores_text_prefixes(self):
        user_msg = with_origin({"role": "user", "content": "[当前环境日期，仅作时间参考]\n实际用户问题"}, "user")
        runtime_msg = with_origin({"role": "user", "content": "注入状态"}, "runtime")
        model_msg = with_origin({"role": "assistant", "content": "思考答复"}, "model")
        self.assertEqual(message_origin(user_msg), "user")
        self.assertEqual(message_origin(runtime_msg), "runtime")
        self.assertEqual(message_origin(model_msg), "model")
        units = parse_interaction_units([user_msg, runtime_msg, model_msg])
        self.assertEqual([u.kind for u in units], ["user", "runtime", "assistant_text"])

    def test_interaction_units_out_of_order_and_frontier_and_protocol_errors(self):
        msgs = [
            {"role": "user", "content": "u1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "a", "arguments": "{}"}},
                    {"id": "c2", "function": {"name": "b", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c3", "function": {"name": "c", "arguments": "{}"}}],
            },
        ]
        units = parse_interaction_units(msgs)
        self.assertEqual(len(units), 3)
        self.assertTrue(units[1].is_complete)
        self.assertFalse(units[1].is_frontier)
        self.assertTrue(units[2].is_frontier)
        self.assertEqual(default_compact_split(units), 0)

        # Earlier legal split never splits inside tool_batch
        msgs2 = msgs[:4] + [{"role": "user", "content": "u2"}, {"role": "assistant", "content": "a2"}]
        units2 = parse_interaction_units(msgs2)
        split = default_compact_split(units2)
        self.assertEqual(split, 4)
        self.assertEqual(earlier_legal_split(units2, split), 1)

        # Orphan tool message raises PROTOCOL_ERROR
        with self.assertRaises(AppError) as ctx:
            parse_interaction_units([{"role": "tool", "tool_call_id": "orphan", "content": "x"}])
        self.assertEqual(ctx.exception.code, "PROTOCOL_ERROR")

        # Duplicate tool_call_id result raises PROTOCOL_ERROR
        with self.assertRaises(AppError) as ctx2:
            parse_interaction_units([
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "a", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "1"},
                {"role": "tool", "tool_call_id": "c1", "content": "2"},
            ])
        self.assertEqual(ctx2.exception.code, "PROTOCOL_ERROR")

    def test_output_budget_and_no_max_tokens_contract(self):
        limit, guaranteed, reason = resolve_effective_output_limit({"contextWindow": 4096}, allow_max_tokens=True)
        self.assertEqual(limit, 1024)
        self.assertTrue(guaranteed)
        budget = resolve_context_budget({"contextWindow": 4096}, allow_max_tokens=True)
        self.assertGreater(budget["input_budget"], 0)
        self.assertEqual(budget["output_reserve"], 1024)

        limit_128k, guaranteed_128k, _ = resolve_effective_output_limit({"contextWindow": 131072}, allow_max_tokens=True)
        self.assertEqual(limit_128k, 16384)
        self.assertTrue(guaranteed_128k)

        limit_known, guaranteed_known, _ = resolve_effective_output_limit(
            {"contextWindow": 131072, "maxOutputTokens": 8192}, allow_max_tokens=True
        )
        self.assertEqual(limit_known, 8192)
        self.assertTrue(guaranteed_known)

        # no_max_tokens without maxOutputTokens explicitly reports unguaranteed
        limit2, guaranteed2, reason2 = resolve_effective_output_limit({"contextWindow": 4096}, allow_max_tokens=False)
        self.assertIsNone(limit2)
        self.assertFalse(guaranteed2)
        self.assertIn("不具备可保证的输出预算", reason2)

        # no_max_tokens with maxOutputTokens uses known cap
        budget3 = resolve_context_budget({"contextWindow": 8192, "maxOutputTokens": 2048}, allow_max_tokens=False)
        self.assertTrue(budget3["guaranteed_output_budget"])
        self.assertEqual(budget3["output_reserve"], 2048)

    def test_projection_fingerprint_invalidates_token_anchor(self):
        run = {}
        ledger = ExecutionLedger(run, {})
        msgs = [{"role": "user", "content": "hello"}]
        tools = [{"type": "function", "function": {"name": "t1", "parameters": {}}}]
        fp1 = compute_projection_fingerprint("m1", tools, msgs)
        ledger.update_token_anchor(500, 1, fingerprint=fp1)
        self.assertEqual(ledger.estimate_with_anchor(msgs, prefix_fingerprint=fp1), 500)

        # Replace content while keeping message count=1 -> fingerprint changes -> anchor bypassed
        msgs_changed = [{"role": "user", "content": "hello world much longer"}]
        fp2 = compute_projection_fingerprint("m1", tools, msgs_changed)
        self.assertNotEqual(fp1, fp2)
        self.assertLess(ledger.estimate_with_anchor(msgs_changed, prefix_fingerprint=fp2), 500)

    def test_lru_eviction_respects_usage_size_persist_failed_and_protection(self):
        def make_ref_body(rid, ver, size=3000):
            return json.dumps({"resultRef": f"ref-{rid}", "resource": {"resourceId": rid, "version": ver}, "preview": "p" * size})

        msgs = [
            {"role": "user", "content": "start"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "read_a", "arguments": "{}"}},
                    {"id": "c2", "function": {"name": "read_b", "arguments": "{}"}},
                    {"id": "c3", "function": {"name": "read_c", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": make_ref_body("r1", 1, 3000)},
            {"role": "tool", "tool_call_id": "c2", "content": make_ref_body("r2", 1, 3000)},
            {
                "role": "tool",
                "tool_call_id": "c3",
                "content": json.dumps({"ok": True, "persistFailed": True, "preview": "x" * 3000}),
            },
        ]
        usage = {
            "r1:1": {"lastUsedAt": 200, "sizeBytes": 3000},
            "r2:1": {"lastUsedAt": 100, "sizeBytes": 3000},
        }
        budget = {"input_budget": 4000, "target_tokens": 2000}
        projected, evicted, freed, changed = evict_tool_bodies_lru(
            msgs,
            budget=budget,
            current_tokens=3200,
            usage_records=usage,
            protected_refs=set(),
        )
        self.assertTrue(changed)
        self.assertGreater(freed, 0)
        # r2 (lastUsedAt=100) evicted before r1 (lastUsedAt=200); persistFailed c3 never evicted
        self.assertEqual(evicted[0]["resourceId"], "r2")
        self.assertFalse(any(e["callId"] == "c3" for e in evicted))
        self.assertIn("persistFailed", projected[4]["content"])

    def test_mixed_summary_trust_and_validation_tiers(self):
        self.assertEqual(lowest_trust_level(["user_provided", "unverified_external"]), "unverified_external")
        self.assertEqual(lowest_trust_level(["user_provided", "host_generated"]), "host_generated")

        msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
        # Historical external resource unavailable does NOT block validation
        res_ok = validate_candidate_projection(
            msgs,
            budget={"input_budget": 5000},
            resource_states={"ext-hist": "source_unavailable", "r1": "ready"},
            evicted_items=[{"resourceId": "r1", "version": 1}],
            required_resource_ids={"r1"},
        )
        self.assertTrue(res_ok.valid)

        # Required resource unavailable DOES fail validation
        res_bad = validate_candidate_projection(
            msgs,
            budget={"input_budget": 5000},
            resource_states={"req-1": "access_revoked"},
            required_resource_ids={"req-1"},
        )
        self.assertFalse(res_bad.valid)

    async def test_final_reply_runs_auto_compaction(self):
        from dv_agent.execution import SummaryModel

        calls = []

        class FakeModel:
            async def complete(self, cfg, key, messages, tools, delta, **kwargs):
                calls.append(messages)
                return {"role": "assistant", "content": "## 当前目标\n收尾摘要"}

        chat = {
            "id": "c-final",
            "messages": [
                {"role": "user", "content": "u1 " + "a" * 3000},
                {"role": "assistant", "content": "a1 " + "b" * 3000},
                {"role": "user", "content": "u2 " + "c" * 3000},
            ],
            "traces": [],
        }
        run = {"runId": "r-final", "metrics": {"modelRequests": 1}}
        ledger = ExecutionLedger(run, {})
        summary_model = SummaryModel(FakeModel(), ledger)
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=AsyncMock())
        tools = SimpleNamespace(entries={}, definitions=[], classifications={}, descriptors={}, limit=lambda *a: 10, descriptor=lambda *a: None)
        ctx = SimpleNamespace(model={"id": "m1", "model": "m1", "contextWindow": 4096}, key="k", tools=tools)
        media = SimpleNamespace(build_visual_context_message=lambda: None, prune_stale_images=lambda **k: None, prune_for_compaction=lambda: None)

        svc = ContextService()
        step_ctx = await svc.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=summary_model,
            media=media, system={"role": "system", "content": "sys"}, workflow=None,
            final_reply=True, soft_land_reason="收尾", total_tool_rounds=1, tool_counts={},
            node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(chat.get("compact", {}).get("summary"))
        self.assertLessEqual(estimate_request_tokens(step_ctx.model_messages, step_ctx.tools), step_ctx.budget["input_budget"])

    async def test_prepare_step_fetches_usage_records_for_run_lru_eviction(self):
        from dv_agent.execution import ExecutionLedger

        host_calls = []

        async def fake_host(method, args=None):
            host_calls.append((method, args))
            if method == "resource.list":
                return {
                    "items": [
                        {"resourceId": "r-new", "version": 1, "lastUsedAt": 900, "useCount": 3, "sizeBytes": 6000},
                        {"resourceId": "r-old", "version": 1, "lastUsedAt": 100, "useCount": 1, "sizeBytes": 6000},
                    ]
                }
            return None

        chat = {
            "id": "c-lru-run",
            "messages": [
                {"role": "user", "content": "start"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "fetch", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"resultRef": "ref-new", "resource": {"resourceId": "r-new", "version": 1}, "preview": "n" * 6000})},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "fetch", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"resultRef": "ref-old", "resource": {"resourceId": "r-old", "version": 1}, "preview": "o" * 6000})},
            ],
            "traces": [],
            "context": {"tokens": 0, "limit": 4096, "compacted": False},
        }
        run = {"runId": "r-lru", "metrics": {"modelRequests": 1}}
        ledger = ExecutionLedger(run, {})
        summary_model = SimpleNamespace(complete=AsyncMock(return_value={"role": "assistant", "content": "summary"}))
        rt = SimpleNamespace(config=SimpleNamespace(settings={"skills": []}), checkpoint=AsyncMock(), host=fake_host)
        tools = SimpleNamespace(entries={}, definitions=[], classifications={}, descriptors={}, limit=lambda *a: 10, descriptor=lambda *a: None)
        ctx = SimpleNamespace(model={"id": "m1", "model": "m1", "contextWindow": 4096}, key="k", tools=tools)
        media = SimpleNamespace(build_visual_context_message=lambda: None, prune_stale_images=lambda **k: None, prune_for_compaction=lambda: None)

        svc = ContextService()
        await svc.prepare_step(
            context=ctx, rt=rt, run=run, chat=chat, ledger=ledger, summary_model=summary_model,
            media=media, system={"role": "system", "content": "sys"}, workflow=None,
            final_reply=False, soft_land_reason=None, total_tool_rounds=1, tool_counts={},
            node_prompt="", tool_filter=None, pending_feedback=None,
        )
        self.assertTrue(any(m == "resource.list" for m, _ in host_calls))
        evicted_ids = [e.get("resourceId") for e in (chat.get("compact") or {}).get("evicted") or []]
        self.assertIn("r-old", evicted_ids)
