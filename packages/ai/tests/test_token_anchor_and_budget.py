"""Regression tests for Phase 1: Token anchor, stable_skill_prefix accounting, full budget & usage calibration."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from dv_agent.compact import estimate_messages_tokens
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger, stable_prefix_fingerprint
from dv_agent.react_context import ContextService, compact_generation, compute_tools_fingerprint
from dv_agent.react_loop import ReactLoopRunner


def _make_run_and_chat() -> tuple[dict, dict]:
    run = {
        "runId": "run_phase1",
        "metrics": {"modelRequests": 0, "toolCalls": 0, "modelMs": 0, "toolMs": 0},
        "modelRequests": [],
        "compactEvents": [],
    }
    chat = {
        "id": "chat_phase1",
        "messages": [
            {"role": "user", "content": "请分析页面并完成任务", "runId": "run_phase1"},
        ],
        "traces": [],
        "context": {"tokens": 0, "limit": 131072, "compacted": False},
    }
    return run, chat


class TokenAnchorAndCalibrationTest(unittest.TestCase):
    def test_anchor_stays_valid_for_50_single_tool_turns_with_stable_skill_prefix(self) -> None:
        run, _chat = _make_run_and_chat()
        ledger = ExecutionLedger(run, {})
        prompt = {"role": "system", "content": "You are a helpful assistant."}
        stable_skill_prefix = [
            {"role": "user", "content": "[已加载的技能核心规范]\n" + ("S" * 2000)},
            {"role": "user", "content": "[已归档的技能参考索引]\n" + ("A" * 500)},
            {"role": "user", "content": "[已压缩的扩展工具 Schema 快照]\n" + ("T" * 800)},
        ]
        history = [
            {"role": "user", "content": "[历史对话摘要]\n已完成前置调研"},
            {"role": "user", "content": "继续执行"},
        ]
        tools_fp = "abc1234567890def"
        model_id = "test-model"
        c_gen = 350000

        # Seed anchor at turn 0 after Stage-2 compaction (includes prompt + 3 stable_skill_prefix + history)
        stable_0 = [prompt, *stable_skill_prefix, *history]
        dyn_0 = 1200
        actual_prompt = 50000
        ledger.update_token_anchor(
            actual_prompt,
            len(stable_0),
            boundary_fingerprint=stable_prefix_fingerprint(stable_0),
            tools_fingerprint=tools_fp,
            model_id=model_id,
            dynamic_tokens=dyn_0,
            compact_gen=c_gen,
        )

        # Simulate 50 consecutive single-tool turns (+2 messages each turn)
        for turn in range(1, 51):
            history.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"call_{turn}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
            })
            history.append({
                "role": "tool",
                "tool_call_id": f"call_{turn}",
                "name": "read_file",
                "content": f"result payload for turn {turn}: " + ("x" * 600),
            })
            stable_now = [prompt, *stable_skill_prefix, *history]
            dyn_now = 1250
            est, status = ledger.evaluate_token_anchor(
                stable_now,
                dynamic_tokens=dyn_now,
                tools_fingerprint=tools_fp,
                model_id=model_id,
                compact_gen=c_gen,
            )
            self.assertEqual(status, "valid", f"Anchor unexpectedly invalidated at turn {turn}: {status}")
            self.assertIsNotNone(est)
            self.assertGreater(est, actual_prompt)
            # Simulate provider returning real promptTokens
            actual_prompt = est + 15
            ledger.update_token_anchor(
                actual_prompt,
                len(stable_now),
                boundary_fingerprint=stable_prefix_fingerprint(stable_now),
                tools_fingerprint=tools_fp,
                model_id=model_id,
                dynamic_tokens=dyn_now,
                compact_gen=c_gen,
            )

    def test_anchor_invalidates_on_tools_model_compaction_and_prefix_mutation(self) -> None:
        run, _ = _make_run_and_chat()
        ledger = ExecutionLedger(run, {})
        stable = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
        ]

        def seed():
            ledger.update_token_anchor(
                10000,
                len(stable),
                boundary_fingerprint=stable_prefix_fingerprint(stable),
                tools_fingerprint="fp_v1",
                model_id="m1",
                dynamic_tokens=500,
                compact_gen=1,
            )

        seed()
        est, status = ledger.evaluate_token_anchor(stable, dynamic_tokens=500, tools_fingerprint="fp_v2", model_id="m1", compact_gen=1)
        self.assertIsNone(est)
        self.assertEqual(status, "tools_changed")

        seed()
        est, status = ledger.evaluate_token_anchor(stable, dynamic_tokens=500, tools_fingerprint="fp_v1", model_id="m2", compact_gen=1)
        self.assertIsNone(est)
        self.assertEqual(status, "model_changed")

        seed()
        est, status = ledger.evaluate_token_anchor(stable, dynamic_tokens=500, tools_fingerprint="fp_v1", model_id="m1", compact_gen=2)
        self.assertIsNone(est)
        self.assertEqual(status, "compacted")

        seed()
        mutated = [{"role": "system", "content": "sys"}, {"role": "user", "content": "mutated!"}]
        est, status = ledger.evaluate_token_anchor(mutated, dynamic_tokens=500, tools_fingerprint="fp_v1", model_id="m1", compact_gen=1)
        self.assertIsNone(est)
        self.assertEqual(status, "stable_prefix_mutated")

    def test_usage_calibration_window_and_bucket_isolation(self) -> None:
        run, _ = _make_run_and_chat()
        ledger = ExecutionLedger(run, {})
        # Push 10 samples where actual is 1.25x raw; only last 8 should be retained
        for i in range(10):
            actual = 2000 if i < 2 else 1250
            ledger.record_usage_calibration(
                model_id="m1",
                tools_fingerprint="t1",
                config_fingerprint="c1",
                raw_estimated_tokens=1000,
                actual_prompt_tokens=actual,
            )
        factor = ledger.calibration_factor(model_id="m1", tools_fingerprint="t1", config_fingerprint="c1")
        self.assertAlmostEqual(factor, 1.25, places=3)
        self.assertEqual(
            ledger.calibrate_estimate(10000, model_id="m1", tools_fingerprint="t1", config_fingerprint="c1"),
            12500,
        )
        # Different tool fingerprint bucket stays uncalibrated (1.0)
        self.assertAlmostEqual(
            ledger.calibration_factor(model_id="m1", tools_fingerprint="t2", config_fingerprint="c1"),
            1.0,
            places=3,
        )


class ProviderContextLimitRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_context_limit_retries_once_without_replaying_tools(self) -> None:
        run, chat = _make_run_and_chat()
        ledger = ExecutionLedger(run, {})
        calls = {"model": 0, "forced_shrink_seen": []}

        class FakeContextService:
            async def prepare_step(self, **kwargs):
                calls["forced_shrink_seen"].append(bool(kwargs["run"].pop("_forceMechanicalShrink", False)))
                return SimpleNamespace(
                    prompt={"role": "system", "content": "sys"},
                    model_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                    tools=[],
                    budget={"input_budget": 100000, "auto_compact_trigger": 80000, "hard_fallback_trigger": 95000},
                    has_repeat_warning=False,
                    pending_feedback=None,
                    reset_streak=False,
                    history_message_count=2,
                    budget_meta={"effectiveEstimate": 5000, "rawEstimate": 5000, "anchorStatus": "no_anchor"},
                )

        class FakeModelService:
            async def request(self, **kwargs):
                calls["model"] += 1
                if calls["model"] == 1:
                    raise AppError("context length exceeded", "PROVIDER_CONTEXT_LIMIT")
                return SimpleNamespace(
                    response={"role": "assistant", "content": "缩减后成功完成"},
                    stripped_dsml=False,
                )

        class FakeRuntime:
            model = SimpleNamespace()
            config = SimpleNamespace(settings={})
            async def checkpoint(self):
                return None

        ctx = SimpleNamespace(
            runtime=FakeRuntime(),
            run=run,
            chat=chat,
            model={"id": "m1", "model": "m1"},
            key="k",
            tools=SimpleNamespace(entries={}, definitions=(), descriptors={}, limit=lambda _s, _n: 50),
        )
        runner = ReactLoopRunner(
            ctx,
            ledger,
            system={"role": "system", "content": "sys"},
            context_service=FakeContextService(),
            model_service=FakeModelService(),
        )
        result = await runner.run()
        self.assertFalse(result["failed"])
        self.assertEqual(calls["model"], 2)
        self.assertEqual(calls["forced_shrink_seen"], [False, True])

    async def test_provider_context_limit_fails_with_context_limit_after_single_retry(self) -> None:
        run, chat = _make_run_and_chat()
        ledger = ExecutionLedger(run, {})

        class FakeContextService:
            async def prepare_step(self, **kwargs):
                kwargs["run"].pop("_forceMechanicalShrink", None)
                return SimpleNamespace(
                    prompt={"role": "system", "content": "sys"},
                    model_messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                    tools=[],
                    budget={"input_budget": 100000, "auto_compact_trigger": 80000, "hard_fallback_trigger": 95000},
                    has_repeat_warning=False,
                    pending_feedback=None,
                    reset_streak=False,
                    history_message_count=2,
                    budget_meta={"effectiveEstimate": 5000, "rawEstimate": 5000, "anchorStatus": "no_anchor"},
                )

        class AlwaysExceedModelService:
            async def request(self, **kwargs):
                raise AppError("context length exceeded", "PROVIDER_CONTEXT_LIMIT")

        class FakeRuntime:
            model = SimpleNamespace()
            config = SimpleNamespace(settings={})
            async def checkpoint(self):
                return None

        ctx = SimpleNamespace(
            runtime=FakeRuntime(),
            run=run,
            chat=chat,
            model={"id": "m1", "model": "m1"},
            key="k",
            tools=SimpleNamespace(entries={}, definitions=(), descriptors={}, limit=lambda _s, _n: 50),
        )
        runner = ReactLoopRunner(
            ctx,
            ledger,
            system={"role": "system", "content": "sys"},
            context_service=FakeContextService(),
            model_service=AlwaysExceedModelService(),
        )
        with self.assertRaises(AppError) as err_ctx:
            await runner.run()
        self.assertEqual(err_ctx.exception.code, "CONTEXT_LIMIT")


if __name__ == "__main__":
    unittest.main()
