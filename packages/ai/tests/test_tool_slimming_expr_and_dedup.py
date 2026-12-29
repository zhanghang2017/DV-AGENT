import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dv_agent.compact import _build_deterministic_fallback_summary
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger
from dv_agent.media import ASSET_EXPIRY_ROUNDS, RunMediaBuffer
from dv_agent.parallel import _READONLY_WORKER_CONTRACT
from dv_agent.tool_executor import ToolExecutionService, _build_offload_outline, _slim_json_payload
from dv_agent.tool_registry import ToolRegistry, register_tool_result_read, safe_eval_data_expr
from dv_agent.workspace_tools import register_workspace_tools


class TestToolSlimmingExprAndDedup(unittest.TestCase):
    def test_slim_json_payload_preserves_zero_and_false_and_shrinks_bloat(self) -> None:
        raw_obj = {
            "nodes": [
                {
                    "id": f"n{i}",
                    "name": f"Node {i}",
                    "opacity": 0,
                    "visible": False,
                    "emptyStr": "",
                    "emptyList": [],
                    "emptyDict": {},
                    "nullVal": None,
                    "padding": "                                                  ",
                }
                for i in range(60)
            ]
        }
        indented = json.dumps(raw_obj, ensure_ascii=False, indent=2)
        self.assertGreater(len(indented), 12000)

        slimmed_text, parsed = _slim_json_payload(indented)
        self.assertLess(len(slimmed_text), 12000)
        self.assertIsInstance(parsed, dict)
        first = parsed["nodes"][0]
        self.assertEqual(first["opacity"], 0)
        self.assertIs(first["visible"], False)
        self.assertNotIn("emptyStr", first)
        self.assertNotIn("emptyList", first)
        self.assertNotIn("emptyDict", first)
        self.assertNotIn("nullVal", first)

    def test_build_offload_outline_json_and_markdown(self) -> None:
        big_json = {"meta": {"v": 1}, "nodes": [{"id": "1", "type": "TEXT", "width": 300}]}
        json_text = json.dumps(big_json, ensure_ascii=False)
        outline = _build_offload_outline(
            json_text,
            big_json,
            12000,
            ref="r_01",
            tool_name="mcp_figma_read",
            total_chars=len(json_text),
        )
        self.assertEqual(outline["resultRef"], "r_01")
        self.assertEqual(outline["topLevelType"], "object")
        self.assertIn("nodes[0]", outline["firstItemKeys"])
        self.assertNotIn("preview", outline)

        md_text = "# Title\n\n## Section A\n" + ("line\n" * 500) + "## Section B\nend"
        md_outline = _build_offload_outline(
            md_text,
            None,
            12000,
            ref="r_02",
            tool_name="web_fetch",
            total_chars=len(md_text),
        )
        self.assertEqual(md_outline["topLevelType"], "markdown")
        self.assertTrue(any("L1: # Title" in h for h in md_outline["headings"]))
        self.assertEqual(len(md_outline["headPreview"]), 300)
        self.assertTrue(md_outline["tailPreview"].endswith("end"))

    def test_safe_eval_data_expr_and_security_blocks(self) -> None:
        data = {
            "nodes": [
                {"id": "a", "type": "TEXT", "width": 240, "y": 50},
                {"id": "b", "type": "RECT", "width": 300, "y": 10},
                {"id": "c", "type": "TEXT", "width": 210, "y": 20},
            ]
        }
        res = safe_eval_data_expr(
            "sorted([{'id': n['id'], 'y': n['y']} for n in data.get('nodes', []) if n.get('type') == 'TEXT' and n.get('width', 0) > 200], key=lambda x: x['y'])",
            data,
        )
        self.assertEqual(res, [{"id": "c", "y": 20}, {"id": "a", "y": 50}])

        for dangerous in (
            "__import__('os').system('echo hi')",
            "data.__class__.__mro__",
            "open('foo.txt').read()",
            "[x for x in range(1000000)]",
        ):
            with self.assertRaises(AppError):
                safe_eval_data_expr(dangerous, data)

    def test_tool_result_read_expr_and_default_limit(self) -> None:
        async def _run() -> None:
            calls = []

            async def fake_host(method, payload, timeout=0):
                calls.append((method, payload))
                if payload.get("offset") == 0 and payload.get("limit") == 16000:
                    return {
                        "ref": payload["ref"],
                        "tool": "mcp_figma",
                        "hasMore": False,
                        "content": json.dumps({"nodes": [{"id": "n1", "w": 250}, {"id": "n2", "w": 100}]}),
                    }
                return {"ref": payload["ref"], "tool": "mcp_figma", "hasMore": False, "content": "ok"}

            reg = ToolRegistry()
            register_tool_result_read(reg, {"runId": "run-1"}, fake_host)

            expr_res = await reg.call(
                "tool_result_read",
                {"resultRef": "ref-123", "expr": "[n['id'] for n in data['nodes'] if n['w'] > 200]"},
            )
            self.assertEqual(expr_res["result"], ["n1"])

            await reg.call("tool_result_read", {"ref": "ref-123", "offset": 0})
            self.assertEqual(calls[-1][1]["limit"], 8000)

        asyncio.run(_run())

    def test_resource_read_rejects_skill_prefix_with_actionable_error(self) -> None:
        async def _run() -> None:
            host = AsyncMock()
            reg = ToolRegistry()
            session = SimpleNamespace(media=RunMediaBuffer())
            register_workspace_tools(reg, session, {"runId": "run-1", "chatId": "chat-1"}, host, SimpleNamespace(settings={}))
            with self.assertRaises(AppError) as ctx:
                await reg.call(
                    "resource_read",
                    {"resourceId": "skill:87806003-1c11-4485/schemas/large-table.schema.json"},
                )
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            self.assertIn("skill_read", str(ctx.exception))
            host.assert_not_awaited()

        asyncio.run(_run())

    def test_programmatic_subagent_distill_and_fallback_to_outline(self) -> None:
        async def _run() -> None:
            async def fake_host(method, payload, timeout=0):
                if method == "toolResult.save":
                    return {"ref": "ref-big-1", "totalChars": len(payload["content"])}
                return {}

            from dv_agent.runtime import AgentExecutor
            rt = SimpleNamespace(host=fake_host, make_tools=lambda *a, **kw: None, executor_cls=AgentExecutor)
            ctx = SimpleNamespace(tools=ToolRegistry())
            ledger = SimpleNamespace(estimate_with_anchor=lambda msgs: 1000)
            budget = {"input_budget": 100000}
            big_result = {"nodes": [{"id": f"id-{i}", "text": "x" * 300} for i in range(90)]}

            distilled_mock = {
                "results": [
                    {
                        "id": "distill_ref-big-",
                        "ok": True,
                        "structured": {
                            "summary": "共 60 个节点",
                            "items": [{"label": "n0", "exact": {"id": "id-0"}, "sourceRef": "ref-big-1#nodes[0]"}],
                            "omitted": "其余 59 个节点",
                            "uncertainties": [],
                        },
                    }
                ]
            }

            with patch("dv_agent.parallel.run_parallel_tasks", AsyncMock(return_value=distilled_mock)):
                msg = await ToolExecutionService()._serialize_and_offload_result(
                    tool_name="mcp_figma_read",
                    args={},
                    result=big_result,
                    failed=False,
                    desc=None,
                    rt=rt,
                    run={"runId": "run-1"},
                    trace={},
                    ledger=ledger,
                    model_messages=[],
                    budget=budget,
                    context=ctx,
                    tool_cls="readonly",
                )
            parsed = json.loads(msg)
            self.assertEqual(parsed["resultRef"], "ref-big-1")
            self.assertEqual(parsed["distilled"]["summary"], "共 60 个节点")

            # Inside a worker (parentRunId set), skips subagent and falls back to structure outline
            msg_worker = await ToolExecutionService()._serialize_and_offload_result(
                tool_name="mcp_figma_read",
                args={},
                result=big_result,
                failed=False,
                desc=None,
                rt=rt,
                run={"runId": "worker-1", "parentRunId": "run-1"},
                trace={},
                ledger=ledger,
                model_messages=[],
                budget=budget,
                context=ctx,
                tool_cls="readonly",
            )
            parsed_worker = json.loads(msg_worker)
            self.assertEqual(parsed_worker["topLevelType"], "object")
            self.assertNotIn("preview", parsed_worker)

            # Medium offloaded payloads (12K..24K) skip distill_agent and return structure outline directly
            medium_result = {"nodes": [{"id": f"id-{i}", "text": "x" * 300} for i in range(45)]}
            with patch("dv_agent.parallel.run_parallel_tasks", AsyncMock(return_value=distilled_mock)) as mocked_parallel:
                msg_med = await ToolExecutionService()._serialize_and_offload_result(
                    tool_name="mcp_figma_read",
                    args={},
                    result=medium_result,
                    failed=False,
                    desc=None,
                    rt=rt,
                    run={"runId": "run-1"},
                    trace={},
                    ledger=ledger,
                    model_messages=[],
                    budget=budget,
                    context=ctx,
                    tool_cls="readonly",
                )
            mocked_parallel.assert_not_awaited()
            parsed_med = json.loads(msg_med)
            self.assertEqual(parsed_med["topLevelType"], "object")
            self.assertNotIn("distilled", parsed_med)

        asyncio.run(_run())

    def test_read_cache_dedup_force_and_compaction_invalidation(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            call_count = 0

            async def fake_read(args):
                nonlocal call_count
                call_count += 1
                return {"ref": args["ref"], "content": f"v{call_count}", "hasMore": False}

            reg.register(
                {
                    "type": "function",
                    "function": {
                        "name": "tool_result_read",
                        "description": "read",
                        "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}, "additionalProperties": False},
                    },
                },
                fake_read,
            )

            run = {"runId": "run-1", "tabId": "tab-1", "compactEvents": []}
            chat = {"messages": [], "traces": []}
            rt = SimpleNamespace(
                config=SimpleNamespace(settings={}),
                checkpoint=AsyncMock(),
                active_tool_call_id="",
            )
            ctx = SimpleNamespace(tools=reg, allowed_tools=reg.definitions, deferred_tool_names=())
            ledger = ExecutionLedger(run, {})
            media = RunMediaBuffer()
            executor = ToolExecutionService()
            kwargs = dict(
                context=ctx,
                rt=rt,
                run=run,
                chat=chat,
                ledger=ledger,
                media=media,
                browser_state=None,
                tools=reg.definitions,
                model_messages=[],
                budget={"input_budget": 100000},
                tool_counts={},
                total_tool_rounds=1,
                stop_on_tools=None,
                last_known_url="",
                last_action_sig=None,
                same_action_streak=0,
            )

            await executor.execute_batch(
                tool_calls=[{"id": "c1", "function": {"name": "tool_result_read", "arguments": '{"ref":"r1"}'}}],
                **kwargs,
            )
            self.assertEqual(call_count, 1)

            # Identical repeat -> intercepted by read_cache
            await executor.execute_batch(
                tool_calls=[{"id": "c2", "function": {"name": "tool_result_read", "arguments": '{"ref":"r1"}'}}],
                **kwargs,
            )
            self.assertEqual(call_count, 1)
            self.assertTrue(json.loads(chat["messages"][-1]["content"])["cached"])

            # force=true -> strips force and re-executes
            await executor.execute_batch(
                tool_calls=[{"id": "c3", "function": {"name": "tool_result_read", "arguments": '{"ref":"r1","force":true}'}}],
                **kwargs,
            )
            self.assertEqual(call_count, 2)

            # After compaction -> invalidates cache and allows re-read
            run["compactEvents"].append({"upto": 5})
            await executor.execute_batch(
                tool_calls=[{"id": "c4", "function": {"name": "tool_result_read", "arguments": '{"ref":"r1"}'}}],
                **kwargs,
            )
            self.assertEqual(call_count, 3)

        asyncio.run(_run())

    def test_compact_full_read_tag_and_media_readimage_decay(self) -> None:
        summary = _build_deterministic_fallback_summary(
            "",
            [
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "tc1", "function": {"name": "tool_result_read", "arguments": '{"ref":"r1"}'}}],
                },
                {
                    "role": "tool",
                    "tool_call_id": "tc1",
                    "content": json.dumps({"ref": "r1", "hasMore": False, "content": "done"}),
                },
            ]
        )
        self.assertIn("status=已读全量", summary)

        media = RunMediaBuffer()
        media.transient_images["read_img_1"] = {
            "resource_id": "img_1",
            "tool": "readImage",
            "purpose": "other",
            "is_new": False,
            "is_active_reference": False,
            "round": 1,
            "seq": 1,
            "parts": [{"type": "image_url"}],
            "width": 400,
            "height": 300,
        }
        removed = media.prune_stale_images(current_round=1 + ASSET_EXPIRY_ROUNDS)
        self.assertEqual(removed, 1)
        self.assertNotIn("read_img_1", media.transient_images)
        self.assertIn("sourceRef", _READONLY_WORKER_CONTRACT)

    def test_distill_oversized_result_uses_injected_agent_executor_and_tool_whitelist(self) -> None:
        from dv_agent.distill_agent import distill_oversized_result
        from dv_agent.parallel import build_worker_registry
        from dv_agent.runtime import AgentExecutor

        reg = ToolRegistry()

        async def _noop(args):
            return {"ok": True}

        reg.register(
            {
                "type": "function",
                "function": {
                    "name": "tool_result_read",
                    "description": "read",
                    "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}},
                },
            },
            _noop,
            classification="readonly",
        )
        reg.register(
            {
                "type": "function",
                "function": {
                    "name": "skill_read",
                    "description": "skill",
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            },
            _noop,
            classification="readonly",
        )

        # Verify build_worker_registry respects allowed_tools whitelist
        filtered = build_worker_registry(reg, allowed_tools=frozenset({"tool_result_read"}))
        self.assertIn("tool_result_read", filtered.entries)
        self.assertNotIn("skill_read", filtered.entries)

        # Verify distill_oversized_result passes rt.executor_cls (AgentExecutor) to run_parallel_tasks
        captured: dict[str, Any] = {}

        async def fake_run_parallel_tasks(parent_context, args, **kwargs):
            captured["args"] = args
            captured["executor_cls"] = kwargs.get("executor_cls")
            return {
                "results": [
                    {
                        "id": args["tasks"][0]["id"],
                        "ok": True,
                        "structured": {
                            "summary": "提炼完成",
                            "items": [{"label": "header", "exact": {"w": 460}, "sourceRef": "r1#node"}],
                            "omitted": "无",
                            "uncertainties": [],
                        },
                    }
                ]
            }

        async def _run() -> None:
            rt = SimpleNamespace(make_tools=lambda *_: reg, executor_cls=AgentExecutor)
            ctx = SimpleNamespace(tools=reg)
            with patch("dv_agent.parallel.run_parallel_tasks", side_effect=fake_run_parallel_tasks):
                out = await distill_oversized_result(
                    context=ctx,
                    rt=rt,
                    run={"runId": "run-1"},
                    tool_name="mcp_figma_read",
                    ref="ref-12345678",
                    outline={"topLevelType": "object", "keys": ["node"]},
                    inline_limit=12000,
                )
            self.assertIsNotNone(out)
            self.assertEqual(out["distilled"]["summary"], "提炼完成")
            self.assertIs(captured["executor_cls"], AgentExecutor)
            self.assertEqual(captured["args"]["tasks"][0]["allowedTools"], ["tool_result_read"])

        asyncio.run(_run())

    def test_media_sticky_reference_and_batch_eviction_without_count_cap(self) -> None:
        media = RunMediaBuffer()
        # 1. Reading the same original image twice pins it as sticky reference
        b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        payload = {"meta": {"id": "orig_ref_1", "kind": "original", "imageKind": "other", "purpose": "other", "width": 100, "height": 100}, "content": [{"type": "image", "data": b64, "mimeType": "image/png"}]}
        media.ingest_tool_result_details("readImage", "c1", dict(payload), round_idx=1)
        self.assertFalse(media.is_resource_pinned("orig_ref_1"))
        media.ingest_tool_result_details("readImage", "c2", dict(payload), round_idx=2)
        self.assertTrue(media.is_resource_pinned("orig_ref_1"))

        # Even after ASSET_EXPIRY_ROUNDS, sticky original stays in transient_images
        for slot, entry in media.transient_images.items():
            entry["is_new"] = False
        media.prune_stale_images(current_round=2 + ASSET_EXPIRY_ROUNDS)
        self.assertTrue(any(e.get("resource_id") == "orig_ref_1" for e in media.transient_images.values()))

        # 2. Seen non-sticky assets are evicted when a new unpinned batch arrives, while all 4 small images in new batch fit within budget
        for i in range(3):
            media.transient_images[f"old_asset_{i}"] = {
                "resource_id": f"old_asset_{i}",
                "tool": "readImage",
                "purpose": "asset",
                "is_new": False,
                "is_active_reference": False,
                "round": 2,
                "seq": i + 1,
                "parts": [{"type": "image_url"}],
                "width": 100,
                "height": 100,
            }
        for i in range(4):
            media.transient_images[f"new_asset_{i}"] = {
                "resource_id": f"new_asset_{i}",
                "tool": "readImage",
                "purpose": "asset",
                "is_new": True,
                "is_active_reference": False,
                "round": 3,
                "seq": i + 10,
                "parts": [{"type": "image_url"}],
                "width": 100,
                "height": 100,
            }
        media.prune_stale_images(current_round=3)
        for i in range(3):
            self.assertNotIn(f"old_asset_{i}", media.transient_images)
        for i in range(4):
            self.assertIn(f"new_asset_{i}", media.transient_images)

    def test_skill_read_cross_granularity_dedup_and_expr_keyerror_hint(self) -> None:
        # 1. KeyError hint includes top-level keys
        with self.assertRaises(AppError) as ctx_err:
            safe_eval_data_expr("data['content'][0]", {"node": {"id": "1"}, "styles": {}})
        self.assertIn("可用顶层 keys:", str(ctx_err.exception))
        self.assertIn("node", str(ctx_err.exception))

        # 2. skill_read batch skips already-read single files
        async def _run() -> None:
            reg = ToolRegistry()
            requested_calls: list[dict[str, Any]] = []

            async def fake_skill_read(args):
                requested_calls.append(dict(args))
                if "files" in args:
                    return {"id": args["id"], "files": {f: f"content:{f}" for f in args["files"]}}
                return {"id": args["id"], "file": args.get("file"), "content": f"content:{args.get('file')}"}

            reg.register(
                {
                    "type": "function",
                    "function": {
                        "name": "skill_read",
                        "description": "skill",
                        "parameters": {"type": "object", "properties": {"id": {"type": "string"}, "file": {"type": "string"}, "files": {"type": "array"}}},
                    },
                },
                fake_skill_read,
                classification="readonly",
            )
            run = {"runId": "run-1", "tabId": "tab-1", "compactEvents": []}
            chat = {"messages": [], "traces": []}
            rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock(), active_tool_call_id="")
            ctx = SimpleNamespace(tools=reg, allowed_tools=reg.definitions, deferred_tool_names=())
            executor = ToolExecutionService()
            kwargs = dict(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ExecutionLedger(run, {}),
                media=RunMediaBuffer(), browser_state=None, tools=reg.definitions,
                model_messages=[], budget={"input_budget": 100000}, tool_counts={},
                total_tool_rounds=1, stop_on_tools=None, last_known_url="",
                last_action_sig=None, same_action_streak=0,
            )

            await executor.execute_batch(
                tool_calls=[{"id": "s1", "function": {"name": "skill_read", "arguments": '{"id":"sk1","file":"a.md"}'}}],
                **kwargs,
            )
            await executor.execute_batch(
                tool_calls=[{"id": "s2", "function": {"name": "skill_read", "arguments": '{"id":"sk1","files":["a.md","b.md"]}'}}],
                **kwargs,
            )
            self.assertEqual(requested_calls[1]["files"], ["b.md"])
            batch_res = json.loads(chat["messages"][-1]["content"])
            self.assertTrue(batch_res["files"]["a.md"]["cached"])
            self.assertEqual(batch_res["files"]["b.md"], "content:b.md")

            await executor.execute_batch(
                tool_calls=[{"id": "s3", "function": {"name": "skill_read", "arguments": '{"id":"sk1","files":["a.md"]}'}}],
                **kwargs,
            )
            self.assertEqual(len(requested_calls), 2)
            self.assertTrue(json.loads(chat["messages"][-1]["content"])["cached"])

        asyncio.run(_run())

    def test_media_pinned_resource_survives_budget_overflow_and_compaction(self) -> None:
        media = RunMediaBuffer()
        media.pin_resource("pinned_1")
        media.transient_images["pinned_slot"] = {
            "resource_id": "pinned_1",
            "tool": "readImage",
            "purpose": "asset",
            "is_new": False,
            "is_active_reference": False,
            "round": 1,
            "seq": 1,
            "parts": [{"type": "image_url"}],
            "width": 200,
            "height": 200,
            "estimated_tokens": 300,
        }
        media.transient_images["unpinned_seen"] = {
            "resource_id": "unpinned_1",
            "tool": "readImage",
            "purpose": "asset",
            "is_new": False,
            "is_active_reference": False,
            "round": 1,
            "seq": 2,
            "parts": [{"type": "image_url"}],
            "width": 200,
            "height": 200,
            "estimated_tokens": 300,
        }
        for i in range(4):
            media.transient_images[f"new_batch_{i}"] = {
                "resource_id": f"new_batch_{i}",
                "tool": "readImage",
                "purpose": "asset",
                "is_new": True,
                "is_active_reference": False,
                "round": 2,
                "seq": 10 + i,
                "parts": [{"type": "image_url"}],
                "width": 500,
                "height": 500,
                "estimated_tokens": 500,
            }
        media.prune_stale_images(current_round=2, visual_token_budget=1000)
        self.assertIn("pinned_slot", media.transient_images)
        self.assertNotIn("unpinned_seen", media.transient_images)

        media.prune_for_compaction()
        self.assertIn("pinned_slot", media.transient_images)

    def test_compact_mask_tool_observation_extracts_json_schema_and_markdown_symbols(self) -> None:
        from dv_agent.compact import MIN_CLEARABLE_TOOL_CHARS, _mask_tool_observation

        schema_text = json.dumps(
            {
                "type": "object",
                "required": ["designId", "props"],
                "properties": {"designId": {"type": "string"}, "props": {"type": "object"}, "extra": {"type": "string"}},
            },
            ensure_ascii=False,
        )
        md_text = "# API 指南\n## 写入方法\n```js\nsdk.patchFields({ designId });\n```\n" + ("x" * (MIN_CLEARABLE_TOOL_CHARS + 100))
        payload = json.dumps({"files": {"schemas/item.schema.json": schema_text, "references/api.md": md_text}}, ensure_ascii=False)
        masked = _mask_tool_observation(payload, "skill_read")
        self.assertIn("req=designId,props", masked)
        self.assertIn("props=designId,props,extra", masked)
        self.assertIn("syms:patchFields", masked)

    def test_read_image_dedup_persists_after_transient_eviction_and_resets_on_compact(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            calls: list[dict] = []

            async def _read_image(args: dict) -> dict:
                calls.append(args)
                return {"imageId": args["source"]["id"], "width": 100, "height": 100}

            reg.register(
                {"type": "function", "function": {"name": "readImage", "parameters": {"type": "object"}}},
                _read_image,
                classification="readonly",
            )
            run = {"runId": "run-img", "tabId": "tab-1", "compactEvents": []}
            chat = {"messages": [], "traces": []}
            rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock(), active_tool_call_id="")
            ctx = SimpleNamespace(tools=reg, allowed_tools=reg.definitions, deferred_tool_names=())
            media = RunMediaBuffer()
            executor = ToolExecutionService()
            kwargs = dict(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ExecutionLedger(run, {}),
                media=media, browser_state=None, tools=reg.definitions,
                model_messages=[], budget={"input_budget": 100000}, tool_counts={},
                total_tool_rounds=1, stop_on_tools=None, last_known_url="",
                last_action_sig=None, same_action_streak=0,
            )

            await executor.execute_batch(
                tool_calls=[{"id": "i1", "function": {"name": "readImage", "arguments": '{"source":{"type":"imageRef","id":"img_1"}}'}}],
                **kwargs,
            )
            self.assertEqual(len(calls), 1)
            # Even when transient_images is empty (simulating ASSET_EXPIRY_ROUNDS eviction), same-cycle reread is cached
            media.transient_images.clear()
            await executor.execute_batch(
                tool_calls=[{"id": "i2", "function": {"name": "readImage", "arguments": '{"source":{"type":"imageRef","id":"img_1"}}'}}],
                **kwargs,
            )
            self.assertEqual(len(calls), 1)
            res2 = json.loads(chat["messages"][-1]["content"])
            self.assertTrue(res2["cached"])
            self.assertEqual(res2["imageId"], "img_1")

            # Explicit force=true bypasses cache
            await executor.execute_batch(
                tool_calls=[{"id": "i3", "function": {"name": "readImage", "arguments": '{"source":{"type":"imageRef","id":"img_1"},"force":true}'}}],
                **kwargs,
            )
            self.assertEqual(len(calls), 2)

            # New compactCount invalidates read cache
            run["compactEvents"].append({"upto": 2})
            await executor.execute_batch(
                tool_calls=[{"id": "i4", "function": {"name": "readImage", "arguments": '{"source":{"type":"imageRef","id":"img_1"}}'}}],
                **kwargs,
            )
            self.assertEqual(len(calls), 3)

        asyncio.run(_run())

    def test_compact_split_shrinks_to_single_batch_and_slims_oversized_tail(self) -> None:
        from dv_agent.compact import (
            _select_auto_compact_split,
            _slim_oversized_tail_for_projection,
            parse_interaction_units,
        )

        system = {"role": "system", "content": "sys"}
        tail = [{"role": "user", "content": "go"}]
        for idx in range(3):
            cid = f"c_{idx}"
            tail.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": "mcp_tool", "arguments": "{}"}}],
            })
            tail.append({
                "role": "tool",
                "tool_call_id": cid,
                "content": json.dumps({"resultRef": f"ref_{idx}", "blob": "a" * 12000}),
            })
        units = parse_interaction_units(tail)
        budget = {"target_tokens": 5500}
        split = _select_auto_compact_split(units, tail, system, None, budget)
        # Retaining 2 batches (~24k chars) exceeds target_tail_budget, so it must shrink to the last 1 batch (index 5)
        self.assertEqual(split, 5)
        slimmed_tail = _slim_oversized_tail_for_projection(tail[split:], 2000, system, None)
        self.assertLess(len(slimmed_tail[-1]["content"]), len(tail[-1]["content"]))
        self.assertIn("ref_2", slimmed_tail[-1]["content"])

    def test_slim_json_payload_recursively_minifies_nested_json_string_and_sanitizes_distill_outline(self) -> None:
        from dv_agent.distill_agent import _sanitize_outline_for_distill

        nested = json.dumps({"nodes": [{"id": "1:2", "empty": "", "nullField": None, "arr": []}]}, indent=2) + (" " * 220)
        envelope = json.dumps({"content": [{"type": "text", "text": nested}], "imageId": "img_x"})
        slimmed_str, parsed = _slim_json_payload(envelope)
        self.assertIsInstance(parsed, dict)
        self.assertLess(len(slimmed_str), len(envelope))
        self.assertNotIn("nullField", parsed["content"][0]["text"])

        sanitized = _sanitize_outline_for_distill({
            "resultRef": "r1",
            "structure": {"content": "list[1]", "_attachedImages": 1, "imageId": "img_x"},
            "keyIndex": [{"key": "content", "chars": 100}, {"key": "imageId", "chars": 5}],
        })
        self.assertNotIn("imageId", sanitized["structure"])
        self.assertNotIn("_attachedImages", sanitized["structure"])
        self.assertEqual([k["key"] for k in sanitized["keyIndex"]], ["content"])

    def test_explore_defaults_to_low_and_registers_non_deferred(self) -> None:
        import os
        from dv_agent.explore import mode, register_explore

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DV_AGENT_EXPLORE_MODE", None)
            self.assertEqual(mode(), "low")
            reg = ToolRegistry()
            register_explore(reg, SimpleNamespace(context=None, execution=None), AsyncMock())
            self.assertIn("explore", reg.entries)
            self.assertFalse(reg.descriptor("explore").deferred)

    def test_recursive_unwrap_and_expr_without_json_loads(self) -> None:
        from dv_agent.tool_executor import _build_offload_outline, unwrap_tool_payload

        async def _run() -> None:
            inner = {"items": [{"id": "a", "score": 10}, {"id": "b", "score": 42}]}
            wrapped = {
                "source": "rpc_gateway",
                "tool": "query_scene",
                "content": [
                    {
                        "type": "text",
                        "text": f"### Result\n{json.dumps(inner, ensure_ascii=False)}\n### Tail\nok",
                    }
                ],
            }
            unwrapped, meta = unwrap_tool_payload(wrapped, max_depth=3)
            self.assertEqual(unwrapped, inner)
            self.assertEqual(meta.get("source"), "rpc_gateway")

            raw = json.dumps(wrapped, ensure_ascii=False)
            outline = _build_offload_outline(raw, None, 12000, ref="ref_wrap", tool_name="query_scene", total_chars=len(raw))
            self.assertEqual(outline["topLevelType"], "object")
            self.assertIn("items", outline["structure"])
            self.assertEqual(outline["firstItemKeys"]["items[0]"], ["id", "score"])

            reg = ToolRegistry()

            async def fake_host(method: str, payload: dict, timeout: int = 0) -> dict:
                self.assertEqual(method, "toolResult.read")
                return {"ref": "ref_wrap", "tool": "query_scene", "content": raw, "hasMore": False}

            register_tool_result_read(reg, {"runId": "r1"}, fake_host)
            res = await reg.call("tool_result_read", {"ref": "ref_wrap", "expr": "[x['id'] for x in data['items'] if x['score'] > 20]"})
            self.assertEqual(res["result"], ["b"])

        asyncio.run(_run())

    def test_unified_content_shape_postprocessor_and_outlines(self) -> None:
        from dv_agent.tool_executor import _build_offload_outline, _slim_json_payload

        # HTML/XML comments and excess whitespace slimmed losslessly
        html_raw = "<div><!-- noisy comment -->\n\n\n\n  <span>hello</span>   \n</div>" + (" " * 150)
        slim_html, parsed_html = _slim_json_payload(html_raw)
        self.assertIsNone(parsed_html)
        self.assertNotIn("noisy comment", slim_html)
        self.assertLess(len(slim_html), len(html_raw))

        # Markdown outline with section line ranges
        md_doc = "# Title\nintro\n## Section A\nline1\nline2\n## Section B\nline3\n" + ("word " * 3000)
        md_outline = _build_offload_outline(md_doc, None, 12000, ref="ref_md", tool_name="any_reader", total_chars=len(md_doc))
        self.assertEqual(md_outline["topLevelType"], "markdown")
        self.assertEqual(md_outline["sections"][0]["lines"], "L1-L2")
        self.assertEqual(md_outline["sections"][1]["lines"], "L3-L5")

        # CSV outline with columns, totalRows, sampleRows
        csv_doc = "id,name,val\n" + "\n".join(f"{i},item_{i},{i * 10}" for i in range(1, 500))
        csv_outline = _build_offload_outline(csv_doc, None, 12000, ref="ref_csv", tool_name="any_reader", total_chars=len(csv_doc))
        self.assertEqual(csv_outline["topLevelType"], "csv")
        self.assertEqual(csv_outline["columns"], ["id", "name", "val"])
        self.assertEqual(csv_outline["totalRows"], 499)
        self.assertEqual(len(csv_outline["sampleRows"]), 3)

    def test_tool_result_read_no_double_escaping_and_serialized_size_guard(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            json_obj = {"items": [{"id": f"n_{i}", "label": f"val_{i}"} for i in range(80)]}
            json_raw = json.dumps(json_obj, ensure_ascii=False, separators=(",", ":"))
            newline_heavy = ("\"line\"\n" * 1500)

            async def fake_host(method: str, payload: dict, timeout: int = 0) -> dict:
                if payload["ref"] == "ref_json":
                    return {"ref": "ref_json", "tool": "generic_mcp", "totalChars": len(json_raw), "content": json_raw, "hasMore": False}
                lim = int(payload.get("limit") or 8000)
                return {"ref": "ref_text", "tool": "generic_text", "totalChars": len(newline_heavy), "content": newline_heavy[:lim], "hasMore": True, "nextOffset": lim}

            register_tool_result_read(reg, {"runId": "r1"}, fake_host)
            res_json = await reg.call("tool_result_read", {"ref": "ref_json", "limit": 14000})
            self.assertIn("data", res_json)
            self.assertNotIn("content", res_json)
            self.assertLess(len(json.dumps(res_json, ensure_ascii=False, separators=(",", ":"))), len(json_raw) + 200)

            res_text = await reg.call("tool_result_read", {"ref": "ref_text", "limit": 2000})
            self.assertLessEqual(len(json.dumps(res_text["content"], ensure_ascii=False)), 2512)
            self.assertTrue(res_text["hasMore"])
            self.assertEqual(res_text["nextOffset"], len(res_text["content"]))

        asyncio.run(_run())

    def test_micro_compact_offloads_unreferenced_results_and_skips_llm_summary(self) -> None:
        from dv_agent.compact import compact_history

        async def _run() -> None:
            saved_calls: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved_calls.append(payload)
                return {"ref": f"auto_ref_{len(saved_calls)}", "totalChars": len(payload["content"])}

            big_body = json.dumps({"rows": [{"k": i, "v": "x" * 60} for i in range(60)]}, ensure_ascii=False)
            chat = {
                "id": "c_micro",
                "messages": [
                    {"role": "user", "content": "check data"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "fetch", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": big_body},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "fetch", "arguments": "{\"p\":2}"}}]},
                    {"role": "tool", "tool_call_id": "c2", "content": big_body},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c3", "content": '{"ok":true}'},
                ],
            }
            model_client = SimpleNamespace(complete=AsyncMock(side_effect=AssertionError("LLM summary should be skipped")))
            model_cfg = {"id": "m1", "contextWindow": 8192, "maxTokens": 1024}
            history, compacted = await compact_history(
                chat,
                {"role": "system", "content": "sys"},
                model_client,
                model_cfg,
                "k",
                auto_trigger=2500,
                current_tokens=4000,
                host=fake_host,
                run_id="run_micro",
            )
            self.assertTrue(compacted)
            self.assertEqual(chat["_lastCompactEvent"]["mode"], "micro")
            self.assertGreaterEqual(len(saved_calls), 1)
            self.assertIn("auto_ref_1", history[2]["content"])
            model_client.complete.assert_not_called()

        asyncio.run(_run())

    def test_compaction_model_config_caps_max_tokens_and_four_slot_prompt(self) -> None:
        from dv_agent.compact import _summarize_slice
        from dv_agent.model import compaction_model_config

        cfg = compaction_model_config({"maxTokens": 16384, "reasoningEffort": "high"})
        self.assertEqual(cfg["maxTokens"], 2500)
        self.assertEqual(cfg["reasoningEffort"], "low")
        self.assertTrue(cfg["_disableThinking"])

        seen_prompts: list[str] = []

        async def _fake_complete(c, api_key, msgs, tools, on_delta):
            seen_prompts.append(msgs[-1]["content"])
            return {"content": "## goal_and_progress\nok\n## confirmed_facts\nx=1\n## active_refs\nr1\n## next_action\ngo"}

        async def _run() -> None:
            res = await _summarize_slice(
                SimpleNamespace(complete=_fake_complete),
                {"contextWindow": 32768, "maxTokens": 8192},
                "k",
                "",
                [{"role": "user", "content": "hello"}],
            )
            self.assertIn("## confirmed_facts", res)
            self.assertIn("## active_refs", seen_prompts[0])
            self.assertIn("## goal_and_progress", seen_prompts[0])
            self.assertIn("## next_action", seen_prompts[0])

        asyncio.run(_run())

    def test_unwrap_allows_lightweight_meta_dicts_and_strips_untrusted_page_wrapper(self) -> None:
        from dv_agent.tool_executor import unwrap_tool_payload

        async def _run() -> None:
            inner = {"frame": {"id": "25:29", "name": "card"}, "layers": [{"id": "1:1"}]}
            mcp_wrapped = {
                "content": [{"type": "text", "text": json.dumps(inner, ensure_ascii=False)}],
                "isError": False,
                "_attachedImages": 1,
                "origin": {"provider": "external", "fileKey": "abc", "nodeId": "25:29"},
                "transform": {"scaleX": 1.0, "scaleY": 1.0, "offsetX": 0, "offsetY": 0},
                "imageId": "img_123",
            }
            unwrapped, meta = unwrap_tool_payload(mcp_wrapped, max_depth=3)
            self.assertEqual(unwrapped, inner)
            self.assertEqual(meta.get("imageId"), "img_123")

            # <untrusted_page_content> wrapped browser JSON should be queryable via tool_result_read(expr=...)
            browser_payload = (
                '<untrusted_page_content nonce="abc123">\n'
                + json.dumps({
                    "source": "official_playwright_mcp",
                    "tool": "browser_evaluate",
                    "content": [{"type": "text", "text": '### Result\n{"resolution":{"width":1920,"height":1080}}'}],
                }, ensure_ascii=False)
                + "\n</untrusted_page_content>"
            )
            reg = ToolRegistry()

            async def fake_host(method: str, payload: dict, timeout: int = 0) -> dict:
                return {"ref": "ref_browser", "tool": "browser_evaluate", "content": browser_payload, "hasMore": False}

            register_tool_result_read(reg, {"runId": "r1"}, fake_host)
            res = await reg.call("tool_result_read", {"ref": "ref_browser", "expr": "data['resolution']['width']"})
            self.assertIn("1920", str(res["result"]))
            self.assertIn("<untrusted_page_content", str(res["result"]))

        asyncio.run(_run())

    def test_skill_read_uses_unified_allow_offload_and_micro_compact_includes_target_label(self) -> None:
        from dv_agent.compact import _micro_compact_slice

        reg = ToolRegistry()
        reg.register(
            {"type": "function", "function": {"name": "skill_read", "parameters": {"type": "object"}}},
            AsyncMock(return_value="ok"),
            classification="readonly",
        )
        self.assertEqual(reg.descriptor("skill_read").content_kind, "reference")
        self.assertFalse(reg.descriptor("skill_read").allow_offload)

        async def _run() -> None:
            saved = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"ref_{len(saved)}", "totalChars": len(payload["content"])}

            big = json.dumps({"title": "Schema", "properties": {"a": {"type": "string"}, "pad": "x" * 2400}}, ensure_ascii=False)
            msgs = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "skill_read", "arguments": '{"id":"s1","file":"schemas/demo.schema.json"}'}},
                        {"id": "c2", "type": "function", "function": {"name": "tool_invoke", "arguments": '{"name":"mcp_srv_3","arguments":{"nodeId":"25:29","url":"https://example.com/a"}}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": big},
                {"role": "tool", "tool_call_id": "c2", "content": big},
            ]
            compacted, evicted = await _micro_compact_slice(msgs, host=fake_host, run_id="r1")
            self.assertEqual(len(evicted), 2)
            self.assertIn("skill_read(file=schemas/demo.schema.json, id=s1)", compacted[1]["content"])
            self.assertIn("mcp_srv_3(nodeId=25:29, url=https://example.com/a)", compacted[2]["content"])

        asyncio.run(_run())

    def test_post_mutation_spin_guard_signals_and_resets_on_write(self) -> None:
        ledger = ExecutionLedger({"runId": "r_spin"}, {})
        # Before any mutation, 6 rounds of new_evidence should not trigger post_mutation_stall
        for _ in range(7):
            self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence"))
        # Perform a mutation
        self.assertIsNone(ledger.record_batch_progress(progress_kind="confirmed_write", mutated_state=True))
        self.assertEqual(ledger.read_only_rounds, 0)
        # 5 read-only rounds -> None, 6th -> post_mutation_stall
        for _ in range(5):
            self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence"))
        self.assertEqual(ledger.record_batch_progress(progress_kind="new_evidence"), "post_mutation_stall")
        # Another 5 rounds -> None, 12th -> stagnation_blocked
        for _ in range(5):
            self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence"))
        self.assertEqual(ledger.record_batch_progress(progress_kind="new_evidence"), "stagnation_blocked")
        # New confirmed write resets counters
        self.assertIsNone(ledger.record_batch_progress(progress_kind="confirmed_write", mutated_state=True))
        self.assertEqual(ledger.read_only_rounds, 0)
        self.assertFalse(ledger.stagnation_blocked)

    def test_unchanged_screenshot_dedup_and_visual_compare_hint(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            shot_idx = 0

            async def _shot(args: dict) -> dict:
                nonlocal shot_idx
                shot_idx += 1
                return {
                    "tabId": "tab-1",
                    "pageRevision": 2,
                    "attachmentId": f"att_{shot_idx}",
                    "imageContentHash": "same_pixel_hash_abc",
                }

            async def _write(args: dict) -> dict:
                return {"ok": True}

            async def _vcompare(args: dict) -> dict:
                return {"status": "compared", "diffRatio": 0.01}

            reg.register(
                {"type": "function", "function": {"name": "browser_take_screenshot", "parameters": {"type": "object"}}},
                _shot,
                classification="readonly",
            )
            reg.register(
                {"type": "function", "function": {"name": "browser_evaluate", "parameters": {"type": "object"}}},
                _write,
                classification="side_effect",
            )
            reg.register(
                {"type": "function", "function": {"name": "browser_visual_compare", "parameters": {"type": "object"}}},
                _vcompare,
                classification="readonly",
            )

            run = {"runId": "r_vis", "tabId": "tab-1", "compactEvents": []}
            chat = {"messages": [], "traces": []}
            rt = SimpleNamespace(config=SimpleNamespace(settings={}), checkpoint=AsyncMock(), active_tool_call_id="")
            ctx = SimpleNamespace(tools=reg, allowed_tools=reg.definitions, deferred_tool_names=())
            ledger = ExecutionLedger(run, {})
            ledger.has_any_mutation = True
            media = RunMediaBuffer()
            media.image_store["ref_design_1"] = {"id": "ref_design_1", "kind": "original", "purpose": "reference", "version": "v1"}
            executor = ToolExecutionService()
            base_kwargs = dict(
                context=ctx, rt=rt, run=run, chat=chat, ledger=ledger,
                media=media, browser_state=SimpleNamespace(on_tool_outcome=lambda *a, **k: {}), tools=reg.definitions,
                model_messages=[], budget={"input_budget": 100000}, tool_counts={},
                total_tool_rounds=1, stop_on_tools=None, last_known_url="",
                last_action_sig=None, same_action_streak=0,
            )

            # 1st screenshot after mutation: normal, no hint yet
            res1 = await executor.execute_batch(
                tool_calls=[{"id": "s1", "function": {"name": "browser_take_screenshot", "arguments": "{}"}}],
                **base_kwargs,
            )
            body1 = json.loads(chat["messages"][-1]["content"])
            self.assertNotIn("unchangedSinceLastScreenshot", body1)
            self.assertNotIn("visualCompareHint", body1)
            self.assertEqual(res1.progress_kind, "new_evidence")

            # 2nd identical screenshot with zero mutation in between: flagged unchanged + visualCompareHint + no_progress
            res2 = await executor.execute_batch(
                tool_calls=[{"id": "s2", "function": {"name": "browser_take_screenshot", "arguments": "{}"}}],
                **base_kwargs,
            )
            body2 = json.loads(chat["messages"][-1]["content"])
            self.assertTrue(body2.get("unchangedSinceLastScreenshot"))
            self.assertEqual(body2.get("previousImageId"), "att_1")
            self.assertIn("visualCompareHint", body2)
            self.assertIn("ref_design_1", body2["visualCompareHint"]["referenceIds"])
            self.assertEqual(res2.progress_kind, "no_progress")

            # After a write, taking screenshot again is not flagged unchanged
            await executor.execute_batch(
                tool_calls=[{"id": "w1", "function": {"name": "browser_evaluate", "arguments": "{}"}}],
                **base_kwargs,
            )
            await executor.execute_batch(
                tool_calls=[{"id": "s3", "function": {"name": "browser_take_screenshot", "arguments": "{}"}}],
                **base_kwargs,
            )
            body3 = json.loads(chat["messages"][-1]["content"])
            self.assertNotIn("unchangedSinceLastScreenshot", body3)

            # Once browser_visual_compare is used, hint stops appearing
            await executor.execute_batch(
                tool_calls=[{"id": "vc1", "function": {"name": "browser_visual_compare", "arguments": "{}"}}],
                **base_kwargs,
            )
            await executor.execute_batch(
                tool_calls=[{"id": "s4", "function": {"name": "browser_take_screenshot", "arguments": "{}"}}],
                **base_kwargs,
            )
            body4 = json.loads(chat["messages"][-1]["content"])
            self.assertNotIn("visualCompareHint", body4)

        asyncio.run(_run())

    def test_micro_compact_early_stops_at_target_tokens_to_save(self) -> None:
        from dv_agent.compact import _micro_compact_slice

        async def _run() -> None:
            saved = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"ref_{len(saved)}", "totalChars": len(payload["content"])}

            big = json.dumps({"rows": [{"k": i, "v": "x" * 100} for i in range(40)]}, ensure_ascii=False)
            msgs = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "fetch", "arguments": '{"id":"old"}'}},
                        {"id": "c2", "type": "function", "function": {"name": "fetch", "arguments": '{"id":"recent"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": big},
                {"role": "tool", "tool_call_id": "c2", "content": big},
            ]
            # Target saving just 500 tokens -> folds c1 (~1300 tokens) and stops before folding c2
            compacted, evicted = await _micro_compact_slice(
                msgs,
                host=fake_host,
                run_id="r_early",
                target_tokens_to_save=500,
            )
            self.assertEqual(len(evicted), 1)
            self.assertEqual(evicted[0]["callId"], "c1")
            self.assertIn("[已折叠工具结果", compacted[1]["content"])
            self.assertEqual(compacted[2]["content"], big)

        asyncio.run(_run())

    def test_content_kind_reference_uses_reference_budget_across_formats_while_observation_offloads_at_12k(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            reg.register(
                {"type": "function", "function": {"name": "custom_ref_reader", "parameters": {"type": "object"}}},
                AsyncMock(return_value=""),
                classification="readonly",
                content_kind="reference",
            )
            reg.register(
                {"type": "function", "function": {"name": "custom_obs_reader", "parameters": {"type": "object"}}},
                AsyncMock(return_value=""),
                classification="readonly",
            )
            self.assertEqual(reg.descriptor("custom_ref_reader").content_kind, "reference")
            self.assertEqual(reg.descriptor("custom_obs_reader").content_kind, "observation")

            saved: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"ref_{len(saved)}", "totalChars": len(payload["content"])}

            executor = ToolExecutionService()
            ledger = SimpleNamespace(estimate_with_anchor=lambda _msgs: 2000)
            rt = SimpleNamespace(host=fake_host)
            run = {"runId": "r_kind"}
            budget = {"input_budget": 100000}

            # Format-agnostic: 14KB~45KB JSON, Markdown, YAML, Python all stay 100% inline for content_kind="reference"
            payloads = [
                json.dumps({"properties": {f"k{i}": {"type": "string", "desc": "v" * 40} for i in range(210)}}, ensure_ascii=False),
                "# Spec\n\n" + "\n".join(f"## Section {i}\n" + ("word " * 25) for i in range(95)),
                "config:\n" + "\n".join(f"  item_{i}: " + ("y" * 120) for i in range(110)),
                "def handler():\n" + "\n".join(f"    v_{i} = '" + ("p" * 110) + "'" for i in range(360)),  # ~45KB
            ]
            for p in payloads:
                self.assertGreater(len(p), 12500)
                out_ref = await executor._serialize_and_offload_result(
                    tool_name="custom_ref_reader",
                    args={},
                    result=p,
                    failed=False,
                    desc=reg.descriptor("custom_ref_reader"),
                    rt=rt,
                    run=run,
                    trace={"id": "t_ref"},
                    ledger=ledger,
                    model_messages=[],
                    budget=budget,
                )
                self.assertNotIn('"resultRef"', out_ref)
                self.assertGreater(len(out_ref), 12500)
                self.assertEqual(out_ref, _slim_json_payload(p)[0])
            self.assertEqual(len(saved), 0)

            # Extreme >120KB single reference doc triggers safety-cap truncation without skeleton offload
            huge_ref = "A" * 130000
            out_huge = await executor._serialize_and_offload_result(
                tool_name="custom_ref_reader",
                args={},
                result=huge_ref,
                failed=False,
                desc=reg.descriptor("custom_ref_reader"),
                rt=rt,
                run=run,
                trace={"id": "t_huge"},
                ledger=ledger,
                model_messages=[],
                budget=budget,
            )
            self.assertIn("参考文档超过单次上下文安全上限", out_huge)
            self.assertEqual(len(saved), 0)

            # Same 14KB payload via observation tool offloads at 12,000 and includes totalLines + compact full-read hint
            out_obs = await executor._serialize_and_offload_result(
                tool_name="custom_obs_reader",
                args={},
                result=payloads[0],
                failed=False,
                desc=reg.descriptor("custom_obs_reader"),
                rt=rt,
                run=run,
                trace={"id": "t_obs"},
                ledger=ledger,
                model_messages=[],
                budget=budget,
            )
            parsed_obs = json.loads(out_obs)
            self.assertEqual(parsed_obs["resultRef"], "ref_1")
            self.assertIn("totalLines", parsed_obs)
            self.assertIn("offset=0, limit=16000", parsed_obs["queryHint"])

        asyncio.run(_run())

    def test_multi_block_reference_partial_inline_packs_fitting_blocks_and_offloads_overflow(self) -> None:
        async def _run() -> None:
            reg = ToolRegistry()
            reg.register(
                {"type": "function", "function": {"name": "skill_read", "parameters": {"type": "object"}}},
                AsyncMock(return_value=""),
                classification="readonly",
            )
            self.assertEqual(reg.descriptor("skill_read").content_kind, "reference")

            saved: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"overflow_ref_{len(saved)}", "totalChars": len(payload["content"])}

            executor = ToolExecutionService()
            ledger = SimpleNamespace(estimate_with_anchor=lambda _msgs: 2000)
            rt = SimpleNamespace(host=fake_host)
            run = {"runId": "r_batch"}
            budget = {"input_budget": 100000}

            batch_result = {
                "id": "pack_1",
                "files": {
                    "a.md": "# Doc A\n" + ("alpha " * 1400),        # ~8.4KB
                    "b.yaml": "rules:\n" + ("  - item\n" * 950),    # ~8.5KB
                    "c.py": "DATA = '" + ("z" * 10000) + "'",       # ~10KB
                    "d.json": json.dumps({"items": [{"id": i, "v": "q" * 80} for i in range(120)]}, ensure_ascii=False),
                },
            }
            # 1. With plenty of budget, the entire ~36KB multi-block reference batch stays 100% inline
            out_full = await executor._serialize_and_offload_result(
                tool_name="skill_read",
                args={"id": "pack_1", "files": list(batch_result["files"].keys())},
                result=batch_result,
                failed=False,
                desc=reg.descriptor("skill_read"),
                rt=rt,
                run=run,
                trace={"id": "t_batch_full"},
                ledger=ledger,
                model_messages=[],
                budget=budget,
            )
            parsed_full = json.loads(out_full)
            self.assertEqual(set(parsed_full["files"].keys()), {"a.md", "b.yaml", "c.py", "d.json"})
            self.assertNotIn("resultRef", parsed_full)
            self.assertEqual(len(saved), 0)

            # 2. When remaining budget is tight (safety cap ~22.5KB), packs fitting blocks inline and offloads overflow
            out = await executor._serialize_and_offload_result(
                tool_name="skill_read",
                args={"id": "pack_1", "files": list(batch_result["files"].keys())},
                result=batch_result,
                failed=False,
                desc=reg.descriptor("skill_read"),
                rt=rt,
                run=run,
                trace={"id": "t_batch"},
                ledger=ledger,
                model_messages=[],
                budget={"input_budget": 11000},
            )
            parsed = json.loads(out)
            self.assertIn("a.md", parsed["files"])
            self.assertIn("b.yaml", parsed["files"])
            self.assertNotIn("c.py", parsed["files"])
            self.assertNotIn("d.json", parsed["files"])
            self.assertEqual(parsed["inlineCount"], 2)
            self.assertEqual(parsed["overflowCount"], 2)
            self.assertEqual(parsed["resultRef"], "overflow_ref_1")
            inlined_index = [item["file"] for item in parsed["fileIndex"] if item.get("inlined")]
            overflow_index = [item["file"] for item in parsed["fileIndex"] if not item.get("inlined")]
            self.assertEqual(inlined_index, ["a.md", "b.yaml"])
            self.assertEqual(overflow_index, ["c.py", "d.json"])
            self.assertTrue(all("lines" in item and "chars" in item for item in parsed["fileIndex"]))

        asyncio.run(_run())

    def test_micro_compact_folds_observations_before_reference_docs_lru(self) -> None:
        from dv_agent.compact import _micro_compact_slice

        async def _run() -> None:
            saved: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"ref_{len(saved)}", "totalChars": len(payload["content"])}

            ref_old = "# Old Ref\n" + ("R" * 4000)
            obs_1 = json.dumps({"rows": [{"k": i, "v": "o" * 80} for i in range(50)]}, ensure_ascii=False)
            ref_new = "# Recent Ref\n" + ("N" * 4000)
            obs_2 = json.dumps({"rows": [{"k": i, "v": "p" * 80} for i in range(50)]}, ensure_ascii=False)
            msgs = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "ref1", "type": "function", "function": {"name": "skill_read", "arguments": '{"id":"s1","file":"old.md"}'}},
                        {"id": "obs1", "type": "function", "function": {"name": "fetch", "arguments": '{"p":1}'}},
                        {"id": "ref2", "type": "function", "function": {"name": "skill_read", "arguments": '{"id":"s1","file":"new.md"}'}},
                        {"id": "obs2", "type": "function", "function": {"name": "fetch", "arguments": '{"p":2}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "ref1", "content": ref_old},
                {"role": "tool", "tool_call_id": "obs1", "content": obs_1},
                {"role": "tool", "tool_call_id": "ref2", "content": ref_new},
                {"role": "tool", "tool_call_id": "obs2", "content": obs_2},
            ]

            # Pass 1 only: saving 500 tokens folds obs1 and leaves BOTH reference docs untouched even though ref1 is older!
            c1, ev1 = await _micro_compact_slice(msgs, host=fake_host, run_id="r_pri1", target_tokens_to_save=500)
            self.assertEqual([e["callId"] for e in ev1], ["obs1"])
            self.assertEqual(c1[1]["content"], ref_old)
            self.assertEqual(c1[3]["content"], ref_new)

            # Pass 1 + Pass 2: saving 3500 tokens folds obs1 + obs2 first, then LRU ref1, while still preserving ref2!
            c2, ev2 = await _micro_compact_slice(msgs, host=fake_host, run_id="r_pri2", target_tokens_to_save=3500)
            self.assertEqual([e["callId"] for e in ev2], ["obs1", "obs2", "ref1"])
            self.assertIn("[已折叠工具结果: skill_read(file=old.md, id=s1)", c2[1]["content"])
            self.assertEqual(c2[3]["content"], ref_new)

        asyncio.run(_run())

    def test_micro_compact_protects_tool_search_and_archived_schemas_covers_stage1_fallback(self) -> None:
        from dv_agent.compact import _micro_compact_slice
        from dv_agent.tool_registry import archived_discovered_tool_schemas

        async def _run() -> None:
            saved: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved.append(payload)
                return {"ref": f"ref_{len(saved)}", "totalChars": len(payload["content"])}

            search_body = json.dumps({
                "found": [
                    {"name": "ext_tool_a", "description": "A" * 2000, "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}
                ]
            }, ensure_ascii=False)
            big_obs = json.dumps({"rows": [{"k": i, "v": "x" * 100} for i in range(40)]}, ensure_ascii=False)
            msgs = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "ts1", "type": "function", "function": {"name": "tool_search", "arguments": '{"names":["ext_tool_a"]}'}},
                        {"id": "obs1", "type": "function", "function": {"name": "fetch", "arguments": '{"id":"1"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "ts1", "content": search_body},
                {"role": "tool", "tool_call_id": "obs1", "content": big_obs},
            ]
            compacted, evicted = await _micro_compact_slice(msgs, host=fake_host, run_id="r_prot")
            # tool_search must never be folded; fetch is folded
            self.assertEqual(compacted[1]["content"], search_body)
            self.assertIn("[已折叠工具结果", compacted[2]["content"])
            self.assertEqual([e["callId"] for e in evicted], ["obs1"])

            # Defense-in-depth: even if upto == 0 and a tool_search message was folded, archived_discovered_tool_schemas recovers it
            reg = ToolRegistry()
            reg.register(
                {
                    "type": "function",
                    "function": {
                        "name": "ext_tool_a",
                        "description": "External tool A",
                        "parameters": {"type": "object", "properties": {"files": {"type": "array"}}, "required": ["files"]},
                    },
                },
                AsyncMock(return_value={}),
                deferred=True,
                classification="readonly",
            )
            folded_chat = {
                "compact": {"upto": 0},
                "messages": [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "ts1", "type": "function", "function": {"name": "tool_search", "arguments": '{"names":["ext_tool_a"]}'}}],
                    },
                    {"role": "tool", "tool_call_id": "ts1", "content": "[已折叠工具结果: tool_search · 原长 5000 字符]"},
                ],
                "traces": [],
            }
            recovered = archived_discovered_tool_schemas(folded_chat, {"discoveredTools": ["ext_tool_a"]}, reg)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0]["name"], "ext_tool_a")
            self.assertIn("files", recovered[0]["parameters"]["properties"])

        asyncio.run(_run())

    def test_pre_mutation_read_rounds_warns_once_without_blocking_and_resets_on_write(self) -> None:
        from dv_agent.execution import ExecutionLedger

        run: dict = {"runId": "r_pre"}
        ledger = ExecutionLedger(run, {})
        signals = [
            ledger.record_batch_progress(progress_kind="new_evidence", tool_names=["skill_read"], mutated_state=False)
            for _ in range(18)
        ]
        # Only round 15 emits pre_mutation_stall; never blocks execution
        self.assertEqual(signals[14], "pre_mutation_stall")
        self.assertEqual(signals.count("pre_mutation_stall"), 1)
        self.assertFalse(ledger.stagnation_blocked)
        self.assertEqual(ledger.pre_mutation_read_rounds, 18)

        # Confirmed write resets pre_mutation_read_rounds
        ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["browser_evaluate"], mutated_state=True)
        self.assertTrue(ledger.has_any_mutation)
        self.assertEqual(ledger.pre_mutation_read_rounds, 0)

    def test_micro_compact_reuses_original_ref_for_tool_result_read_and_respects_pass2_threshold(self) -> None:
        from dv_agent.compact import _micro_compact_slice

        async def _run() -> None:
            saved_calls: list[dict] = []

            async def fake_host(method: str, payload: dict) -> dict:
                saved_calls.append(payload)
                return {"ref": f"new_ref_{len(saved_calls)}", "totalChars": len(payload["content"])}

            trr_body = json.dumps(
                {"ref": "orig_ref_123", "tool": "skill_read", "totalChars": 12000, "content": "x" * 3500},
                ensure_ascii=False,
            )
            obs_body = json.dumps({"rows": [{"k": i, "v": "y" * 60} for i in range(50)]}, ensure_ascii=False)
            ref_body = "# Active Skill Doc\n" + ("guideline detail " * 260)
            messages = [
                {"role": "user", "content": "go"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_trr", "type": "function", "function": {"name": "tool_result_read", "arguments": '{"ref":"orig_ref_123"}'}},
                        {"id": "c_obs", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}},
                        {"id": "c_ref", "type": "function", "function": {"name": "skill_read", "arguments": '{"file":"a.md"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "c_trr", "content": trr_body},
                {"role": "tool", "tool_call_id": "c_obs", "content": obs_body},
                {"role": "tool", "tool_call_id": "c_ref", "content": ref_body},
            ]

            # Pass 1 saves enough to beat reference_target_tokens_to_save=500, so Pass 2 does NOT fold skill_read
            compacted, evicted = await _micro_compact_slice(
                messages,
                host=fake_host,
                run_id="r_nested",
                target_tokens_to_save=5000,
                reference_target_tokens_to_save=500,
                reference_tools={"skill_read"},
            )
            # tool_result_read MUST reuse orig_ref_123 and NEVER call toolResult.save
            self.assertIn("orig_ref_123", compacted[2]["content"])
            self.assertNotIn("new_ref_", compacted[2]["content"])
            self.assertEqual([c["tool"] for c in saved_calls], ["browser_evaluate"])
            # Active skill_read stays untouched because Pass 1 already satisfied reference_target_tokens_to_save
            self.assertEqual(compacted[4]["content"], ref_body)
            self.assertEqual([e["callId"] for e in evicted], ["c_trr", "c_obs"])

        asyncio.run(_run())

    def test_bounded_refinement_cycles_warn_converge_and_reset_on_todo_completion(self) -> None:
        from dv_agent.execution import ExecutionLedger

        run: dict = {"runId": "r_ref", "todos": [{"id": "t1", "status": "in_progress"}, {"id": "t2", "status": "pending"}]}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxRefinementCycles": 3}})

        # Consecutive initial build writes do NOT count as refinement cycles
        for _ in range(3):
            sig = ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["browser_evaluate"], mutated_state=True)
            self.assertIsNone(sig)
        self.assertEqual(ledger.refinement_cycles, 0)

        # Cycle 1 & 2: observe -> mutate (normal refinement)
        for expected_cycle in (1, 2):
            self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", tool_names=["browser_visual_compare"], mutated_state=False))
            self.assertIsNone(ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["browser_evaluate"], mutated_state=True))
            self.assertEqual(ledger.refinement_cycles, expected_cycle)

        # Cycle 3: triggers soft refinement_limit_warning (still allows subsequent final verification)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", tool_names=["browser_visual_compare"], mutated_state=False))
        sig3 = ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["browser_evaluate"], mutated_state=True)
        self.assertEqual(sig3, "refinement_limit_warning")
        self.assertFalse(ledger.refinement_budget_exhausted)
        self.assertEqual(ledger.soft_land_info(), (None, None))

        # Completing a todo resets refinement_cycles cleanly for the next module
        run["todos"][0]["status"] = "done"
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", tool_names=["browser_visual_compare"], mutated_state=False))
        self.assertEqual(ledger.refinement_cycles, 0)
        self.assertFalse(ledger.refinement_warning_notified)

        # Exhausting cap on new module (4th observe->mutate cycle) triggers graceful soft_land convergence
        for cycle in (1, 2, 3, 4):
            ledger.record_batch_progress(progress_kind="new_evidence", tool_names=["browser_take_screenshot"], mutated_state=False)
            sig = ledger.record_batch_progress(progress_kind="confirmed_write", tool_names=["browser_evaluate"], mutated_state=True)
            if cycle == 3:
                self.assertEqual(sig, "refinement_limit_warning")
            elif cycle == 4:
                self.assertEqual(sig, "refinement_budget_exhausted")
        self.assertTrue(ledger.refinement_budget_exhausted)
        reason, code = ledger.soft_land_info()
        self.assertEqual(code, "refinement_budget_exhausted")
        self.assertIsNotNone(reason)

    def test_opaque_eval_and_failed_writes_do_not_burn_refinement_cycles_and_trusted_readonly_preserves_visual_state(self) -> None:
        from dv_agent.browser_state import RunBrowserState
        from dv_agent.execution import ExecutionLedger

        # 1. trustedReadOnly: True from host CDP probe prevents mutated_page, screenshot demotion, and visual invalidation
        bs = RunBrowserState()
        run_bs: dict = {
            "runId": "r_ro",
            "tabId": "tab-1",
            "visualStates": {
                "tab-1": {
                    "active": True,
                    "tabId": "tab-1",
                    "implRevision": 1,
                    "verifiedZones": {"z1": {"passed": True, "implRevision": 1}},
                }
            },
        }
        demoted = []
        media_stub = SimpleNamespace(invalidate_latest_screenshot=lambda **kw: demoted.append(kw))
        info_ro = bs.on_tool_outcome(
            run_bs,
            {},
            "browser_evaluate",
            {"function": "() => document.title"},
            {"trustedReadOnly": True, "tabId": "tab-1"},
            status="succeeded",
            media=media_stub,
            round_idx=2,
        )
        self.assertFalse(info_ro["mutated_page"])
        self.assertEqual(demoted, [])
        self.assertEqual(run_bs["visualStates"]["tab-1"]["implRevision"], 1)
        self.assertIn("z1", run_bs["visualStates"]["tab-1"]["verifiedZones"])

        # 2. Replay 05aa1e1b sequence even when trustedReadOnly is absent (fail-closed dynamic page):
        #    read-only browser_evaluate + non-target reads + baseline shot + first real visual write + failed setProps + read-only getComponents
        run: dict = {"runId": "r_05aa"}
        ledger = ExecutionLedger(run, {"executionLimits": {"maxRefinementCycles": 3}})
        # M[06], M[09]: read-only opaque browser_evaluate
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        # M[12]: tool_result_read (non-target read)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=False, confirmed_write=False, target_observed=False, visual_changed=False))
        # M[14], M[17]: more read-only opaque browser_evaluate
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        # M[19]: baseline screenshot (visual_changed=False)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=False, confirmed_write=False, target_observed=True, visual_changed=False))
        # M[25]: read-only opaque browser_evaluate + M[28..37]: skill_read / mcp / readImage
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=False, confirmed_write=False, target_observed=False, visual_changed=False))
        # M[39]: first actual write (panel title) + screenshot (visual_changed=True) -> initial verified mutation (cycles stays 0!)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=True, visual_changed=True))
        self.assertTrue(ledger.has_verified_mutation)
        self.assertEqual(ledger.refinement_cycles, 0)
        # M[42]: failed setProps rollback (no_progress, opaque_eval=False, target_observed=False)
        self.assertIsNone(ledger.record_batch_progress(progress_kind="no_progress", opaque_eval=False, confirmed_write=False, target_observed=False, visual_changed=False))
        # M[44]: read-only getComponents() -> must NOT increment refinement_cycles or exhaust budget!
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
        self.assertEqual(ledger.refinement_cycles, 0)
        self.assertFalse(ledger.refinement_budget_exhausted)

        # Unchanged screenshot after opaque eval does NOT burn a refinement cycle
        self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=False, confirmed_write=False, target_observed=True, visual_changed=False))
        self.assertEqual(ledger.refinement_cycles, 0)

        # 3. Genuine visual refinement cycles (eval -> screenshot with changed hash) still enforce cap (warn at 3, exhaust at 4)
        for cycle in (1, 2, 3, 4):
            self.assertIsNone(ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=True, confirmed_write=False, target_observed=False, visual_changed=False))
            sig = ledger.record_batch_progress(progress_kind="new_evidence", opaque_eval=False, confirmed_write=False, target_observed=True, visual_changed=True)
            if cycle == 3:
                self.assertEqual(sig, "refinement_limit_warning")
            elif cycle == 4:
                self.assertEqual(sig, "refinement_budget_exhausted")
            else:
                self.assertIsNone(sig)
        self.assertTrue(ledger.refinement_budget_exhausted)
        self.assertEqual(ledger.soft_land_info()[1], "refinement_budget_exhausted")


if __name__ == "__main__":
    unittest.main()
