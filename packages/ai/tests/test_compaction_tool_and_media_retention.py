import json
import unittest
from types import SimpleNamespace

from dv_agent.compact import _prepare_messages_for_summary
from dv_agent.media import RunMediaBuffer
from dv_agent.react_context import ContextService
from dv_agent.tool_registry import ToolRegistry, archived_discovered_tool_schemas


class CompactionToolAndMediaRetentionTests(unittest.TestCase):
    def test_archived_discovered_tool_schemas_preserves_compacted_tools_and_excludes_visible(self):
        registry = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        for name in ("browser_evaluate", "mcp_extra_tool", "denied_tool"):
            registry.register(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Description for {name}",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "mode": {"type": "string", "enum": ["fast", "full"], "description": "Execution mode"},
                            },
                            "required": ["mode"],
                        },
                    },
                },
                noop,
                deferred=True,
            )

        chat = {
            "compact": {"upto": 4},
            "messages": [
                {"role": "user", "content": "start"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_search_1", "type": "function", "function": {"name": "tool_search", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c_search_1",
                    "content": json.dumps({
                        "found": [
                            {"name": "browser_evaluate"},
                            {"name": "mcp_extra_tool"},
                            {"name": "denied_tool"},
                        ]
                    }),
                },
                {"role": "assistant", "content": "ok"},
                # Visible tail (index >= 4): mcp_extra_tool re-searched in visible history
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_search_2", "type": "function", "function": {"name": "tool_search", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c_search_2",
                    "content": json.dumps({"found": [{"name": "mcp_extra_tool"}]}),
                },
            ],
            "traces": [
                {"id": "c_search_1", "name": "tool_search"},
            ],
        }
        run = {"discoveredTools": ["browser_evaluate", "mcp_extra_tool", "denied_tool"]}

        result = archived_discovered_tool_schemas(
            chat,
            run,
            registry,
            allowed=lambda name, _orig: name != "denied_tool",
        )
        names = [item["name"] for item in result]
        self.assertEqual(names, ["browser_evaluate"])
        self.assertEqual(result[0]["parameters"]["required"], ["mode"])
        self.assertEqual(result[0]["parameters"]["properties"]["mode"]["enum"], ["fast", "full"])

    def test_prune_for_compaction_keeps_up_to_two_recent_references(self):
        media = RunMediaBuffer()
        media.transient_images["ref_old"] = {"purpose": "reference", "parts": []}
        media.transient_images["asset_1"] = {"purpose": "asset", "parts": []}
        media.transient_images["ref_mid"] = {"purpose": "reference", "parts": []}
        media.transient_images["ref_new"] = {"purpose": "reference", "parts": []}
        media.transient_images["active_ref"] = {"purpose": "reference", "is_active_reference": True, "parts": []}

        media.prune_for_compaction()

        self.assertNotIn("asset_1", media.transient_images)
        self.assertNotIn("ref_old", media.transient_images)
        self.assertIn("ref_mid", media.transient_images)
        self.assertIn("ref_new", media.transient_images)
        self.assertIn("active_ref", media.transient_images)

    def test_prepare_messages_for_summary_keeps_excerpt_for_reference_skill_docs(self):
        long_doc = "# Key API\nsetProps({target:'component', props:{colCount:2}})\n" + ("x" * 900)
        msgs = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_skill_1",
                        "type": "function",
                        "function": {"name": "skill_read", "arguments": json.dumps({"id": "s1", "file": "SKILL.md"})},
                    },
                    {
                        "id": "call_skill_2",
                        "type": "function",
                        "function": {"name": "skill_read", "arguments": json.dumps({"id": "s1", "file": "references/sdk.md"})},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_skill_1", "content": "# Entry\n" + ("y" * 600)},
            {"role": "tool", "tool_call_id": "call_skill_2", "content": long_doc},
        ]
        prepared = _prepare_messages_for_summary(msgs, max_tool_chars=4000)
        # Entry SKILL.md stays compact; reference doc retains excerpt with API signature
        self.assertNotIn("yyyy", prepared[1]["content"])
        self.assertIn("setProps({target:'component'", prepared[2]["content"])

    def test_archived_discovered_tool_schemas_passes_registered_and_original_name(self):
        registry = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        for reg_name, lim_key, orig_name in (
            ("mcp_tool_a", "limit_key_a", "orig_tool_a"),
            ("mcp_tool_b", "limit_key_b", None),
        ):
            registry.register(
                {
                    "type": "function",
                    "function": {
                        "name": reg_name,
                        "description": f"Desc for {reg_name}",
                        "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
                    },
                },
                noop,
                limit_key=lim_key,
                legacy_name=orig_name,
                deferred=True,
            )

        chat = {
            "compact": {"upto": 3},
            "messages": [
                {"role": "user", "content": "start"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_s1", "type": "function", "function": {"name": "tool_search", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c_s1",
                    "content": json.dumps({"found": [{"name": "mcp_tool_a"}, {"name": "mcp_tool_b"}]}),
                },
                {"role": "assistant", "content": "next"},
            ],
            "traces": [{"id": "c_s1", "name": "tool_search"}],
        }
        run = {"discoveredTools": ["mcp_tool_a", "mcp_tool_b"]}
        seen_pairs: list[tuple[str, str]] = []

        def _capture_allowed(reg_name: str, orig_name: str) -> bool:
            seen_pairs.append((reg_name, orig_name))
            return True

        archived_discovered_tool_schemas(chat, run, registry, allowed=_capture_allowed)
        self.assertEqual(
            set(seen_pairs),
            {("mcp_tool_a", "orig_tool_a"), ("mcp_tool_b", "mcp_tool_b")},
        )


class _DummyLedger:
    def __init__(self) -> None:
        self.limits = {"maxModelRequests": 100, "maxActiveMs": 0}
        self.tool_clear_overrides = None
        self.disabled_tools = ()

    def effective_max_requests(self) -> int:
        return 100

    def active_ms(self) -> int:
        return 0

    def is_tool_disabled(self, _identity: str, _run: dict) -> bool:
        return False

    def estimate_with_anchor(self, _msgs: list[dict]) -> int:
        return 1000

    def reset_token_anchor(self) -> None:
        pass


class ContextServiceCompactionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _build_env(self):
        registry = ToolRegistry()

        async def noop(_args):
            return {"ok": True}

        for name, deferred, allow_final in (
            ("tool_search", False, None),
            ("tool_invoke", False, None),
            ("core_echo", False, None),
            ("archived_deferred_tool", True, None),
            ("visible_deferred_tool", True, None),
            ("filtered_deferred_tool", True, None),
            ("deliver_artifact", False, True),
        ):
            registry.register(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Description for {name}",
                        "parameters": {
                            "type": "object",
                            "properties": {"target": {"type": "string", "description": "Target id"}},
                            "required": ["target"],
                        },
                    },
                },
                noop,
                deferred=deferred,
                allow_in_final_reply_with_deliverables=allow_final,
            )

        chat = {
            "context": {"limit": 131072, "tokens": 2000},
            "compact": {
                "upto": 3,
                "summary": "Compacted summary.",
                "summaries": [{"startMsg": 0, "endMsg": 3, "text": "Compacted summary."}],
            },
            "messages": [
                {"role": "user", "content": "start"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_s1", "type": "function", "function": {"name": "tool_search", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c_s1",
                    "content": json.dumps({
                        "found": [
                            {"name": "archived_deferred_tool"},
                            {"name": "visible_deferred_tool"},
                            {"name": "filtered_deferred_tool"},
                        ]
                    }),
                },
                # Visible tail (index >= 3): visible_deferred_tool is re-searched in visible history
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c_s2", "type": "function", "function": {"name": "tool_search", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c_s2",
                    "content": json.dumps({"found": [{"name": "visible_deferred_tool"}]}),
                },
            ],
            "traces": [
                {"id": "c_s1", "name": "tool_search"},
                {"id": "c_s2", "name": "tool_search"},
            ],
        }
        run = {
            "runId": "run_test_1",
            "discoveredTools": ["archived_deferred_tool", "visible_deferred_tool", "filtered_deferred_tool"],
            "activatedTools": [],
            "metrics": {"modelRequests": 5},
            "deliverables": [{"id": "deliv_1", "path": "out.txt"}],
        }
        context = SimpleNamespace(
            model={"id": "test-model", "contextWindow": 131072, "maxOutputTokens": 16384},
            key="test-key",
            tools=registry,
            tab_context=None,
            active_tool_filter=None,
            deferred_tool_names=frozenset(),
        )
        async def _checkpoint() -> None:
            return None

        rt = SimpleNamespace(config=SimpleNamespace(settings={}), model=None, checkpoint=_checkpoint)
        return ContextService(), context, rt, run, chat, _DummyLedger()

    async def test_prepare_step_injects_archived_schemas_once_and_supports_continuity(self):
        svc, context, rt, run, chat, ledger = self._build_env()
        step = await svc.prepare_step(
            context=context,
            rt=rt,
            run=run,
            chat=chat,
            ledger=ledger,
            summary_model=context.model,
            media=RunMediaBuffer(),
            system={"role": "system", "content": "sys"},
            workflow=None,
            final_reply=False,
            soft_land_reason=None,
            total_tool_rounds=1,
            tool_counts={},
            node_prompt="",
            tool_filter=lambda name, _orig: name != "filtered_deferred_tool",
            pending_feedback=None,
        )
        snapshot_msgs = [
            m for m in step.model_messages
            if isinstance(m.get("content"), str) and "已压缩的扩展工具 Schema 快照" in m["content"]
        ]
        self.assertEqual(len(snapshot_msgs), 1)
        payload = json.loads(snapshot_msgs[0]["content"].split("\n", 1)[1])
        names = [item["name"] for item in payload]
        self.assertEqual(names, ["archived_deferred_tool"])
        self.assertEqual(payload[0]["parameters"]["required"], ["target"])
        # Continuity: tools list and messages are ready for the next model request without needing tool_search again
        tool_names = [t["function"]["name"] for t in step.tools]
        self.assertIn("tool_invoke", tool_names)
        self.assertIn("core_echo", tool_names)
        self.assertTrue(callable(context.active_tool_filter))
        self.assertTrue(context.active_tool_filter("archived_deferred_tool", "archived_deferred_tool"))
        self.assertFalse(context.active_tool_filter("filtered_deferred_tool", "filtered_deferred_tool"))

    async def test_prepare_step_skips_archived_schemas_on_final_reply_variants(self):
        for text_only in (True, False):
            svc, context, rt, run, chat, ledger = self._build_env()
            step = await svc.prepare_step(
                context=context,
                rt=rt,
                run=run,
                chat=chat,
                ledger=ledger,
                summary_model=context.model,
                media=RunMediaBuffer(),
                system={"role": "system", "content": "sys"},
                workflow=None,
                final_reply=True,
                final_reply_text_only=text_only,
                soft_land_reason=None,
                total_tool_rounds=1,
                tool_counts={},
                node_prompt="",
                tool_filter=lambda _name, _orig: True,
                pending_feedback=None,
            )
            snapshot_msgs = [
                m for m in step.model_messages
                if isinstance(m.get("content"), str) and "已压缩的扩展工具 Schema 快照" in m["content"]
            ]
            self.assertEqual(snapshot_msgs, [])
            tool_names = [t["function"]["name"] for t in step.tools]
            if text_only:
                self.assertEqual(tool_names, [])
            else:
                self.assertIn("deliver_artifact", tool_names)


if __name__ == "__main__":
    unittest.main()
