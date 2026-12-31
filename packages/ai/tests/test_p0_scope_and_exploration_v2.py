"""Regression tests for generic write-scope boundaries, confirmedConstraints lifecycle,
and exploration re-decision progress linkage (Section 6.1 / 6.2 / 6.3).

Uses only abstract virtual resources (resource-A, resource-B, ns1:item-1, ns2:item-1)
with zero vertical-domain concepts.
"""

from __future__ import annotations

import asyncio
import copy
import json
import unittest
from types import SimpleNamespace

from dv_agent import capability_contracts
from dv_agent.browser_state import RunBrowserState
from dv_agent.capability_contracts import check_capability_contract_pre_dispatch
from dv_agent.control_tools import _ASK_USER_SCHEMA, _normalize_ask_questions, handle_ask_user, register_control_tools
from dv_agent.convergence import (
    EXPLORATION_POST_REVIEW_LIMIT,
    EXPLORATION_REVIEW_THRESHOLD,
    bootstrap_convergence_state,
    evaluate_convergence,
)
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger, empty_notes
from dv_agent.info_gain import ensure_info_gain_state, evaluate_batch_info_gain, normalize_tool_facts
from dv_agent.media import RunMediaBuffer
from dv_agent.parallel import build_worker_registry
from dv_agent.react_context import ContextService
from dv_agent.tool_executor import ToolExecutionService
from dv_agent.tool_registry import ToolDescriptor, ToolRegistry


def _make_run(
    goal: str = "更新指定资源",
    *,
    profile_id: str = "profile-1",
    workspace_id: str = "ws-1",
    trusted_resources: list[str] | None = None,
) -> dict:
    run = {
        "runId": "run-scope-test",
        "chatId": "chat-scope-test",
        "tabId": "tab-1",
        "profileId": profile_id,
        "workspaceId": workspace_id,
        "mode": "craft",
        "userGoal": goal,
        "taskState": empty_notes(),
        "confirmedConstraints": [],
        "metrics": {"modelRequests": 0, "toolCalls": 0},
        "v3Metrics": {},
        "executionLimits": {"maxModelRequests": 40, "maxToolRounds": 40, "maxActiveMs": 0},
    }
    if trusted_resources:
        run["trustedResourceIds"] = trusted_resources
    return run


def _make_chat(goal: str = "更新指定资源") -> dict:
    return {
        "id": "chat-scope-test",
        "messages": [{"role": "user", "content": goal}],
        "traces": [],
        "context": {"tokens": 0, "limit": 128000},
    }


def _make_exec_env(run: dict, chat: dict, registry: ToolRegistry, *, settings: dict | None = None):
    cfg_settings = copy.deepcopy(settings) if isinstance(settings, dict) else {"executionLimits": {"maxModelRequests": 40}}
    ledger = ExecutionLedger(run, cfg_settings)

    async def _noop(*_a, **_kw):
        return None

    rt = SimpleNamespace(
        config=SimpleNamespace(settings=cfg_settings),
        browser_state=RunBrowserState(),
        media=RunMediaBuffer(),
        checkpoint=_noop,
        host=_noop,
        active_tool_call_id="",
        user_handoff_requested=False,
        running=run,
    )
    ctx = SimpleNamespace(
        run=run,
        chat=chat,
        model={"id": "m-1", "model": "test-model", "contextWindow": 128000},
        key="k",
        tools=registry,
        runtime=rt,
        deferred_tool_names=frozenset(name for name, is_def in registry.deferred.items() if is_def),
        active_tool_filter=None,
    )
    return ctx, rt, ledger


async def _dispatch_single(
    ctx,
    rt,
    ledger,
    tool_name: str,
    args: dict,
    *,
    call_id: str = "call_1",
    allowed_names: set[str] | None = None,
):
    service = ToolExecutionService()
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
    }
    names = allowed_names if allowed_names is not None else set(ctx.tools.entries.keys())
    tools_defs = [ctx.tools.entries[n][0] for n in names if n in ctx.tools.entries]
    return await service.execute_batch(
        context=ctx,
        rt=rt,
        run=ctx.run,
        chat=ctx.chat,
        ledger=ledger,
        media=rt.media,
        browser_state=rt.browser_state,
        tool_calls=[call],
        tools=tools_defs,
        model_messages=[],
        budget={"contextLimit": 128000, "input_budget": 100000},
        tool_counts={},
        total_tool_rounds=1,
        stop_on_tools=frozenset(),
        last_known_url="",
        last_action_sig=None,
        same_action_streak=0,
    )


class P0GenericWriteScopeTests(unittest.IsolatedAsyncioTestCase):
    """Section 6.1: Generic write-scope enforcement using virtual resources."""

    def test_guess_helper_is_removed(self):
        self.assertFalse(hasattr(capability_contracts, "_extract_write_target_id"))

    def test_check_write_scope_core_semantics(self):
        check_write_scope = getattr(capability_contracts, "check_write_scope")
        # No constraint -> allow anything
        check_write_scope(None, {"resource-B"})
        check_write_scope(None, None)
        # Confirmed A, actual {A} -> allow
        check_write_scope({"resource-A"}, {"resource-A"})
        # Confirmed A, actual set() (no write) -> allow
        check_write_scope({"resource-A"}, set())
        # Confirmed A, actual {B} -> SCOPE_VIOLATION
        with self.assertRaises(AppError) as ctx_b:
            check_write_scope({"resource-A"}, {"resource-B"})
        self.assertEqual(ctx_b.exception.code, "SCOPE_VIOLATION")
        # Confirmed A, actual {A, B} -> reject entire call
        with self.assertRaises(AppError) as ctx_ab:
            check_write_scope({"resource-A"}, {"resource-A", "resource-B"})
        self.assertEqual(ctx_ab.exception.code, "SCOPE_VIOLATION")
        # Confirmed A, actual None -> SCOPE_UNVERIFIABLE
        with self.assertRaises(AppError) as ctx_none:
            check_write_scope({"resource-A"}, None)
        self.assertEqual(ctx_none.exception.code, "SCOPE_UNVERIFIABLE")

    async def test_descriptor_resolve_write_targets_and_implicit_side_effects(self):
        """User confirms A: modifying A allowed; modifying B or {A, B} (including implicit) rejected; None rejected."""
        run = _make_run(trusted_resources=["resource-A", "resource-B"])
        run["confirmedConstraints"] = [
            {"source": "ask_user", "questionId": "q1", "choice": "仅修改 resource-A", "allowedTargetIds": ["resource-A"]},
        ]
        chat = _make_chat()
        registry = ToolRegistry()
        executed = []

        async def mutate_tool(args):
            executed.append(args)
            return {"applied": True, "args": args}

        # Tool resolves actual targets including implicit linked resource-B when linkParent=True
        def resolve_targets(args: dict) -> set[str] | None:
            if args.get("ambiguous"):
                return None
            targets = set(args.get("items") or [])
            if args.get("linkParent"):
                targets.add("resource-B")
            return targets

        registry.register(
            {"type": "function", "function": {"name": "mutate_resource", "parameters": {"type": "object", "properties": {}}}},
            mutate_tool,
            classification="side_effect",
            effect_type="mutation",
            resolve_write_targets=resolve_targets,
        )
        ctx, rt, ledger = _make_exec_env(run, chat, registry)

        # 1. Modifying A -> allowed
        res_ok = await _dispatch_single(ctx, rt, ledger, "mutate_resource", {"items": ["resource-A"]}, call_id="c1")
        self.assertFalse(res_ok.last_failed)
        self.assertEqual(len(executed), 1)

        # 2. Modifying B -> rejected
        res_b = await _dispatch_single(ctx, rt, ledger, "mutate_resource", {"items": ["resource-B"]}, call_id="c2")
        self.assertTrue(res_b.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_VIOLATION")
        self.assertEqual(len(executed), 1)

        # 3. Modifying A + implicit linked B -> entire call rejected
        res_ab = await _dispatch_single(
            ctx, rt, ledger, "mutate_resource", {"items": ["resource-A"], "linkParent": True}, call_id="c3"
        )
        self.assertTrue(res_ab.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_VIOLATION")
        self.assertEqual(len(executed), 1)

        # 4. Unverifiable (returns None) -> rejected with SCOPE_UNVERIFIABLE
        res_none = await _dispatch_single(ctx, rt, ledger, "mutate_resource", {"ambiguous": True}, call_id="c4")
        self.assertTrue(res_none.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_UNVERIFIABLE")
        self.assertEqual(len(executed), 1)

    async def test_namespace_isolation_prevents_cross_namespace_collision(self):
        """Different namespaces with same bare ID must not falsely match."""
        run = _make_run(trusted_resources=["nsA:item-1"])
        run["confirmedConstraints"] = [
            {"source": "ask_user", "questionId": "q1", "choice": "仅 nsA:item-1", "allowedTargetIds": ["nsA:item-1"]},
        ]
        chat = _make_chat()
        registry = ToolRegistry()

        async def mutate(_args):
            return {"applied": True}

        registry.register(
            {"type": "function", "function": {"name": "svc_b_write", "parameters": {"type": "object", "properties": {}}}},
            mutate,
            classification="side_effect",
            capabilities={"access": "write", "resourceNamespace": "nsB"},
            resolve_write_targets=lambda args: {str(args.get("key") or "")},
        )
        ctx, rt, ledger = _make_exec_env(run, chat, registry)
        res = await _dispatch_single(ctx, rt, ledger, "svc_b_write", {"key": "item-1"}, call_id="c_ns")
        self.assertTrue(res.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_VIOLATION")

    async def test_scope_cannot_be_bypassed_via_proxy_disabled_flag_or_unknown_tool(self):
        """tool_invoke proxy, disabled capabilityContracts flag, and unknown tool type cannot bypass constraints."""
        run = _make_run(trusted_resources=["resource-A"])
        run["confirmedConstraints"] = [
            {"source": "ask_user", "questionId": "q1", "choice": "仅 resource-A", "allowedTargetIds": ["resource-A"]},
        ]
        run["discoveredTools"] = ["deferred_write", "unknown_tool"]
        chat = _make_chat()
        registry = ToolRegistry()
        called = []

        async def write_fn(args):
            called.append(args)
            return {"applied": True}

        registry.register(
            {"type": "function", "function": {"name": "deferred_write", "parameters": {"type": "object", "properties": {}}}},
            write_fn,
            classification="side_effect",
            deferred=True,
            resolve_write_targets=lambda args: {str(args.get("res") or "")},
        )
        registry.register(
            {"type": "function", "function": {"name": "unknown_tool", "parameters": {"type": "object", "properties": {}}}},
            write_fn,
            classification="unknown",
            deferred=True,
        )
        registry.register(
            {"type": "function", "function": {"name": "tool_invoke", "parameters": {"type": "object", "properties": {}}}},
            write_fn,
            classification="control",
        )
        # Turn OFF capabilityContracts preference check!
        ctx, rt, ledger = _make_exec_env(
            run,
            chat,
            registry,
            settings={"executionLimits": {"maxModelRequests": 40}, "v3Flags": {"capabilityContracts": False}},
        )
        # Proxy call to deferred_write targeting resource-B -> must be rejected even with capabilityContracts=False
        res_proxy = await _dispatch_single(
            ctx,
            rt,
            ledger,
            "tool_invoke",
            {"name": "deferred_write", "arguments": {"res": "resource-B"}},
            call_id="c_proxy",
            allowed_names={"tool_invoke"},
        )
        self.assertTrue(res_proxy.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_VIOLATION")

        # Unknown tool without resolve_write_targets -> must be rejected with SCOPE_UNVERIFIABLE
        res_unk = await _dispatch_single(
            ctx,
            rt,
            ledger,
            "tool_invoke",
            {"name": "unknown_tool", "arguments": {"anything": 1}},
            call_id="c_unk",
            allowed_names={"tool_invoke"},
        )
        self.assertTrue(res_unk.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_UNVERIFIABLE")
        self.assertEqual(called, [])


class P0UserConfirmationChainTests(unittest.IsolatedAsyncioTestCase):
    """Section 6.2: Real ask_user -> normalization -> answer -> persistence -> dispatch integration."""

    async def test_ask_user_full_chain_isolation_and_model_note_mutation(self):
        """Confirming allowedTargetIds via ask_user persists to confirmedConstraints; clearing taskState.decisions cannot bypass it."""
        run = _make_run(trusted_resources=["resource-A", "resource-B"])
        chat = _make_chat()
        registry = ToolRegistry()

        async def write_fn(args):
            return {"applied": True, "target": args["target"]}

        registry.register(
            {"type": "function", "function": {"name": "write_res", "parameters": {"type": "object", "properties": {}}}},
            write_fn,
            classification="side_effect",
            resolve_write_targets=lambda args: {str(args["target"])},
        )
        ctx, rt, ledger = _make_exec_env(run, chat, registry)

        captured_payload = {}

        async def fake_wait_interaction(kind, payload):
            captured_payload["kind"] = kind
            captured_payload["payload"] = payload
            return {
                "answered": True,
                "cancelled": False,
                "answers": [{"id": "scope_q", "selectedIds": ["opt_a"], "customText": ""}],
            }

        rt.wait_interaction = fake_wait_interaction
        rt.context = ctx
        register_control_tools(registry, rt, run)

        # Invoke real handle_ask_user with allowedTargetIds
        ans = await handle_ask_user(
            rt,
            {
                "questions": [
                    {
                        "id": "scope_q",
                        "question": "确认要修改的资源范围？",
                        "options": [
                            {"id": "opt_a", "label": "仅修改 A", "allowedTargetIds": ["resource-A"]},
                            {"id": "opt_b", "label": "修改 B", "allowedTargetIds": ["resource-B"]},
                        ],
                    }
                ]
            },
        )
        self.assertTrue(ans["answered"])
        # UI payload must preserve allowedTargetIds and display it in option description
        sent_opt_a = captured_payload["payload"]["questions"][0]["options"][0]
        self.assertEqual(sent_opt_a.get("allowedTargetIds"), ["resource-A"])
        self.assertIn("resource-A", sent_opt_a.get("description", ""))

        # Runtime confirmedConstraints has the constraint
        constraints = run.get("confirmedConstraints") or []
        self.assertEqual(len(constraints), 1)
        self.assertEqual(constraints[0].get("allowedTargetIds"), ["resource-A"])

        # Model clears taskState.decisions completely -> constraint MUST STILL hold!
        run["taskState"]["decisions"] = []
        res_b = await _dispatch_single(ctx, rt, ledger, "write_res", {"target": "resource-B"}, call_id="c_b")
        self.assertTrue(res_b.last_failed)
        self.assertEqual(chat["traces"][-1].get("errorCode"), "SCOPE_VIOLATION")

        res_a = await _dispatch_single(ctx, rt, ledger, "write_res", {"target": "resource-A"}, call_id="c_a")
        self.assertFalse(res_a.last_failed)

    async def test_scope_survives_default_question_id_and_replaces_old_scope(self):
        run = _make_run(trusted_resources=["A", "B"])
        ctx, rt, _ = _make_exec_env(run, _make_chat(), ToolRegistry())
        rt.context = ctx

        async def answer(kind, payload):
            return {"answers": [{"selectedIds": ["opt_1"]}]}

        rt.wait_interaction = answer
        for option, expected in [
            ({"label": "A", "allowedTargetIds": ["A"]}, {"A"}),
            ({"label": "brief"}, {"A"}),
            ({"label": "B", "allowedTargetIds": ["B"]}, {"B"}),
        ]:
            await handle_ask_user(rt, {"question": "choose", "options": [option, {"label": "other"}]})
            self.assertEqual(capability_contracts.get_active_scope_targets(run), expected)

    async def test_only_trusted_structured_results_supply_scope_ids(self):
        for is_untrusted in (False, True):
            with self.subTest(untrusted=is_untrusted):
                run = _make_run()
                registry = ToolRegistry()

                async def read(args):
                    return {"resources": [{"resourceId": "A"}]}

                registry.register(
                    {"type": "function", "function": {"name": "read_res", "parameters": {"type": "object"}}},
                    read, classification="readonly", untrusted_output=is_untrusted, evidence_eligible=True,
                )
                ctx, rt, ledger = _make_exec_env(run, _make_chat(), registry)
                result = await _dispatch_single(ctx, rt, ledger, "read_res", {})
                self.assertFalse(result.last_failed)
                args = {"question": "choose", "options": [
                    {"label": "A", "allowedTargetIds": ["A"]}, {"label": "other"}]}
                if is_untrusted:
                    with self.assertRaises(AppError):
                        _normalize_ask_questions(args, run=run)
                else:
                    self.assertTrue(_normalize_ask_questions(args, run=run))

    async def test_scope_restores_only_for_the_bound_run_and_identity(self):
        from dv_agent.context import ExecutionConfig
        from dv_agent.runtime import TaskRuntime

        async def noop(*args, **kwargs):
            return None

        config = ExecutionConfig({"skills": [], "mcp": []}, noop)
        async def host(method, args, **kwargs):
            return {"sequence": args["sequence"]} if method == "run.checkpoint" else True

        rt = TaskRuntime(config, None, SimpleNamespace(tools=lambda: []), host, noop, noop, [])
        rt._execute = noop
        for binding, profile, expected in [
            (None, "profile-1", None), ("other", "profile-1", None),
            ("run-scope-test", "other", None), ("run-scope-test", "profile-1", {"A"}),
        ]:
            run = _make_run()
            run.update(kind="agent", status="pending", modelId="m")
            prev = {"resumeForRunId": binding, "confirmedConstraints": [{
                "source": "ask_user", "allowedTargetIds": ["A"], "profileId": profile, "workspaceKey": "ws-1",
            }]}
            await rt.start({"run": run, "chat": _make_chat(), "model": {"id": "m"},
                            "config": {}, "previousTaskState": prev})
            session = rt.runs.pop(run["runId"])
            await session.task
            self.assertEqual(capability_contracts.get_active_scope_targets(session.running), expected)

    async def test_worker_cannot_replace_parent_scope(self):
        run = _make_run(trusted_resources=["A", "B"])
        run.update(parentRunId="parent", confirmedConstraints=[{"source": "ask_user", "allowedTargetIds": ["A"]}])
        with self.assertRaises(AppError):
            await handle_ask_user(SimpleNamespace(running=run), {"question": "choose", "options": [
                {"label": "B", "allowedTargetIds": ["B"]}, {"label": "other"}]})
        self.assertEqual(capability_contracts.get_active_scope_targets(run), {"A"})

    def test_declared_refs_do_not_create_trusted_targets(self):
        run = _make_run()
        run["contextResources"] = [{"ref": "fake", "sourceCallId": "real"}]
        run["executionFacts"] = {"resources": [{"resourceId": "fake", "callId": "real",
                                               "trustLevel": "unverified_external"}]}
        run["factLedger"] = {"x": {"targetId": "fake"}}
        with self.assertRaises(AppError):
            _normalize_ask_questions({"question": "choose", "options": [
                {"label": "fake", "allowedTargetIds": ["fake"]}, {"label": "other"}]}, run=run)

    async def test_ask_user_rejects_untrusted_hidden_target_ids(self):
        """Model cannot attach unobserved/fabricated allowedTargetIds to ask_user options."""
        run = _make_run(trusted_resources=["resource-A"])
        session = SimpleNamespace(running=run, wait_interaction=lambda *_a: asyncio.sleep(0))
        with self.assertRaises(AppError) as ctx_err:
            await handle_ask_user(
                session,
                {
                    "questions": [
                        {
                            "id": "q1",
                            "question": "确认范围？",
                            "options": [
                                {"id": "opt_1", "label": "只改 A", "allowedTargetIds": ["resource-A", "secret-unobserved-Z"]},
                                {"id": "opt_2", "label": "取消"},
                            ],
                        }
                    ]
                },
            )
        self.assertEqual(ctx_err.exception.code, "INVALID_ARGUMENT")

    async def test_ask_user_cancel_produces_no_constraint_and_modify_updates_constraint(self):
        run = _make_run(trusted_resources=["resource-A", "resource-B"])

        async def cancel_wait(_kind, _payload):
            return {"cancelled": True, "skipStep": True}

        session = SimpleNamespace(running=run, wait_interaction=cancel_wait)
        res = await handle_ask_user(
            session,
            {
                "questions": [
                    {
                        "id": "q1",
                        "question": "选择资源",
                        "options": [
                            {"id": "a", "label": "A", "allowedTargetIds": ["resource-A"]},
                            {"id": "b", "label": "B", "allowedTargetIds": ["resource-B"]},
                        ],
                    }
                ]
            },
        )
        self.assertTrue(res["cancelled"])
        self.assertEqual(run["confirmedConstraints"], [])

        # Confirm A, then modify to B
        async def pick_a(_k, _p):
            return {"answered": True, "answers": [{"id": "q1", "selectedIds": ["a"]}]}

        async def pick_b(_k, _p):
            return {"answered": True, "answers": [{"id": "q1", "selectedIds": ["b"]}]}

        q_args = {
            "questions": [
                {
                    "id": "q1",
                    "question": "选择资源",
                    "options": [
                        {"id": "a", "label": "A", "allowedTargetIds": ["resource-A"]},
                        {"id": "b", "label": "B", "allowedTargetIds": ["resource-B"]},
                    ],
                }
            ]
        }
        session.wait_interaction = pick_a
        await handle_ask_user(session, q_args)
        self.assertEqual(run["confirmedConstraints"][0]["allowedTargetIds"], ["resource-A"])

        session.wait_interaction = pick_b
        await handle_ask_user(session, q_args)
        self.assertEqual(len(run["confirmedConstraints"]), 1)
        self.assertEqual(run["confirmedConstraints"][0]["allowedTargetIds"], ["resource-B"])

    def test_legacy_task_state_decisions_do_not_grant_or_enforce_runtime_scope(self):
        """Legacy model notes without runtime confirmedConstraints are context-only."""
        run = _make_run()
        run["confirmedConstraints"] = []
        run["taskState"]["decisions"] = [
            {"choice": "model note only", "allowedTargetIds": ["resource-A"]},
        ]
        get_scope = getattr(capability_contracts, "get_active_scope_targets")
        self.assertIsNone(get_scope(run))

    def test_identity_or_workspace_change_invalidates_constraints(self):
        """Changing profileId or workspaceId invalidates previously confirmed constraints."""
        run = _make_run(profile_id="profile-1", workspace_id="ws-1")
        run["confirmedConstraints"] = [
            {
                "source": "ask_user",
                "questionId": "q1",
                "choice": "仅 resource-A",
                "allowedTargetIds": ["resource-A"],
                "profileId": "profile-1",
                "workspaceKey": "ws-1",
            }
        ]
        self.assertEqual(capability_contracts.get_active_scope_targets(run), {"resource-A"})

        # Profile changes -> constraint invalidated
        run_other_profile = {**copy.deepcopy(run), "profileId": "profile-2"}
        self.assertIsNone(capability_contracts.get_active_scope_targets(run_other_profile))

        # Workspace changes -> constraint invalidated
        run_other_ws = {**copy.deepcopy(run), "workspaceId": "ws-2"}
        self.assertIsNone(capability_contracts.get_active_scope_targets(run_other_ws))

    async def test_compaction_retains_confirmed_constraints_in_dynamic_tail(self):
        """Context compaction preserves runtime confirmedConstraints in tail_dynamic without mutating stable prefix."""
        run = _make_run(trusted_resources=["resource-A"])
        run["confirmedConstraints"] = [
            {
                "source": "ask_user",
                "questionId": "q1",
                "choice": "仅 resource-A",
                "allowedTargetIds": ["resource-A"],
                "profileId": "profile-1",
                "workspaceKey": "ws-1",
            }
        ]
        chat = _make_chat()
        chat["compact"] = {"upto": 1, "summary": "历史摘要"}
        registry = ToolRegistry()
        ctx, rt, ledger = _make_exec_env(run, chat, registry)
        service = ContextService(max_tool_rounds=40)
        step = await service.prepare_step(
            context=ctx,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=None,
            media=None,
            system={"role": "system", "content": "sys"},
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
        joined = "\n".join(str(m.get("content") or "") for m in step.model_messages)
        self.assertIn("resource-A", joined)
        self.assertEqual(capability_contracts.get_active_scope_targets(run), {"resource-A"})


class P1ExplorationReDecisionTests(unittest.TestCase):
    """Section 6.3: Exploration review, user clarification, targeted gap window, and anti-gaming."""

    def _run_n_reads(self, run: dict, n: int, start_idx: int = 1):
        last_conv = None
        for i in range(start_idx, start_idx + n):
            facts = normalize_tool_facts(
                "read_doc",
                {"file": f"doc_{i}.md"},
                {"text": f"Distinct content {i} payload {i * 31}"},
                call_id=f"call_{i}",
            )
            ig = evaluate_batch_info_gain(run, facts)
            last_conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("read_doc",))
        return last_conv

    def test_after_batch_6_user_clarification_resets_without_premature_convergence(self):
        """Distinct reads never prematurely converge; waiting pauses and user answer resets explorationRounds."""
        run = _make_run("调研并完成目标")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        conv6 = self._run_n_reads(run, 6)
        self.assertFalse(conv6["shouldConverge"])
        self.assertEqual(conv6["decision"]["action"], "continue")

        # Waiting for user does not converge
        ig_wait = evaluate_batch_info_gain(run, [], is_waiting=True)
        conv_wait = evaluate_convergence(run, info_gain_report=ig_wait, waiting=True)
        self.assertFalse(conv_wait["shouldConverge"])
        self.assertEqual(conv_wait["decision"]["action"], "wait")

        # User completes clarification -> resets explorationRounds
        run["askUserCount"] = int(run.get("askUserCount") or 0) + 1
        ig_clarified = evaluate_batch_info_gain(run, [], user_clarified=True)
        conv_after = evaluate_convergence(run, info_gain_report=ig_clarified, batch_tool_names=("ask_user",))
        self.assertFalse(conv_after["shouldConverge"])
        ig_state = ensure_info_gain_state(run)
        self.assertEqual(ig_state["explorationRounds"], 0)
        self.assertFalse(ig_state["explorationReviewPending"])

    def test_multi_batch_distinct_reads_never_hard_stop_while_making_progress(self):
        """Tasks legitimately needing 10+ distinct reads continue without false exploration_converged."""
        run = _make_run("多源数据采集并生成报告")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        conv12 = self._run_n_reads(run, 12)
        self.assertFalse(conv12["shouldConverge"])
        self.assertEqual(conv12["decision"]["action"], "continue")
        ig_state = ensure_info_gain_state(run)
        self.assertEqual(ig_state["consecutiveNoGainRounds"], 0)
        self.assertEqual(ig_state["explorationRounds"], 12)

        # Confirmed write resets observability counter
        ig_write = evaluate_batch_info_gain(run, [], confirmed_write=True)
        self.assertEqual(ig_write["explorationRounds"], 0)

    def test_objective_stagnation_converges_on_repeated_duplicate_reads(self):
        """Repeated identical reads trigger objective stagnation convergence at streak 4."""
        run = _make_run("调研任务")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        first = normalize_tool_facts("read_doc", {"doc": "doc_1"}, {"text": "same payload"}, call_id="call_0")
        evaluate_batch_info_gain(run, first)
        last_conv = None
        for step in range(1, 5):
            dup = normalize_tool_facts("read_doc", {"doc": "doc_1"}, {"text": "same payload"}, call_id=f"dup_{step}")
            ig = evaluate_batch_info_gain(run, dup)
            last_conv = evaluate_convergence(run, info_gain_report=ig, batch_tool_names=("read_doc",))
        self.assertTrue(last_conv["shouldConverge"])
        self.assertEqual(last_conv["decision"]["action"], "finalize_partial")
        self.assertEqual(last_conv["decision"]["reason"], "no_info_gain_converged")

    def test_uncertain_write_does_not_mark_complete_or_reset_exploration(self):
        """Writes with uncertain effects are not treated as confirmed completion and block finalize_success."""
        run = _make_run("修改目标")
        bootstrap_convergence_state(run, user_text=run["userGoal"])
        self._run_n_reads(run, 3)
        run["unresolvedUncertainActions"] = [{"id": "call_u1", "name": "mutate_res"}]
        ig = evaluate_batch_info_gain(run, [], confirmed_write=False)
        conv = evaluate_convergence(run, info_gain_report=ig, model_finished=True)
        self.assertFalse(conv["shouldConverge"])
        self.assertNotEqual(conv["decision"]["action"], "finalize_success")
        self.assertGreater(ensure_info_gain_state(run)["explorationRounds"], 0)


if __name__ == "__main__":
    unittest.main()
