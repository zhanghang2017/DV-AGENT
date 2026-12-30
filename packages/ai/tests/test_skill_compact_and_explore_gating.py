import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dv_agent.compact import (
    _micro_compact_slice,
    _strip_untrusted_fence,
    archived_skill_reads,
    compact_history,
    has_active_skill_read,
    pinned_skill_contents,
)
from dv_agent.tool_registry import ToolRegistry, register_tool_result_read
from dv_agent.workspace_tools import register_workspace_tools


class _DummyModelClient:
    def __init__(self):
        self.calls = 0

    async def complete(self, cfg, api_key, messages, tools, emit):
        self.calls += 1
        return {
            "content": (
                "## goal_and_progress\nCompleted exploration.\n"
                "## confirmed_facts\nkey=val\n"
                "## active_refs\nref-1\n"
                "## next_action\nProceed with write."
            )
        }


class SkillCompactAndExploreGatingTests(unittest.IsolatedAsyncioTestCase):
    async def test_micro_compact_protects_entry_skill_and_evicted_invalidates_active_read(self):
        saved_payloads = []

        async def fake_host(method, payload, timeout=0):
            if method == "toolResult.save":
                saved_payloads.append(payload)
                return {"ref": f"ref-{len(saved_payloads)}"}
            return {}

        entry_text = "# Main Skill Handbook\n" + ("entry-rule " * 500)
        ref_text = "# Reference Doc\n" + ("ref-detail " * 600)
        messages = [
            {"role": "user", "content": "implement widget"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c_entry", "type": "function", "function": {"name": "skill_read", "arguments": json.dumps({"id": "sk1", "file": "SKILL.md"})}},
                    {"id": "c_ref", "type": "function", "function": {"name": "skill_read", "arguments": json.dumps({"id": "sk1", "files": ["references/a.md"]})}},
                ],
            },
            {"role": "tool", "tool_call_id": "c_entry", "content": json.dumps({"text": entry_text}, ensure_ascii=False)},
            {"role": "tool", "tool_call_id": "c_ref", "content": json.dumps({"id": "sk1", "files": {"references/a.md": ref_text}}, ensure_ascii=False)},
        ]
        compacted, evicted = await _micro_compact_slice(
            messages,
            host=fake_host,
            run_id="run-1",
            target_tokens_to_save=5000,
            reference_target_tokens_to_save=5000,
            reference_tools={"skill_read"},
            locator_summaries={"c_ref": {"id": "sk1", "files": ["references/a.md"]}},
        )

        # Entry SKILL.md must NOT be evicted; reference doc IS evicted with filename preserved.
        evicted_ids = {item["callId"] for item in evicted}
        self.assertNotIn("c_entry", evicted_ids)
        self.assertIn("c_ref", evicted_ids)
        self.assertIn("references/a.md", compacted[3]["content"])

        chat = {"messages": messages, "compact": {"upto": 0, "summary": "", "evicted": evicted}, "traces": []}
        self.assertTrue(has_active_skill_read(chat, "sk1", "SKILL.md"))
        self.assertFalse(has_active_skill_read(chat, "sk1", "references/a.md"))

        archived = archived_skill_reads(chat)
        self.assertTrue(any(item["id"] == "sk1" and item["file"] == "references/a.md" for item in archived))

    async def test_pinned_skill_contents_prefers_mru_within_budget(self):
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "skill_read", "arguments": json.dumps({"id": "sk_old", "file": "SKILL.md"})}},
                    {"id": "c2", "type": "function", "function": {"name": "skill_read", "arguments": json.dumps({"id": "sk_new", "file": "SKILL.md"})}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"text": "OLD " * 2000})},
            {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"text": "NEW " * 2000})},
            {"role": "user", "content": "next"},
        ]
        chat = {"messages": messages, "compact": {"upto": 3, "summary": "s"}}
        pinned = pinned_skill_contents(chat, max_total_chars=9000)
        self.assertEqual(len(pinned), 1)
        self.assertEqual(pinned[0]["id"], "sk_new")

    async def test_consecutive_micro_compact_escalates_to_stage2_summary(self):
        model_client = _DummyModelClient()
        saved_n = 0

        async def fake_host(method, payload, timeout=0):
            nonlocal saved_n
            if method == "toolResult.save":
                saved_n += 1
                return {"ref": f"ref-{saved_n}"}
            return {}

        big_obs = json.dumps({"items": [{"v": "x" * 200} for _ in range(40)]})
        messages = [
            {"role": "user", "content": "start task"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": big_obs},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t2", "content": big_obs},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t3", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t3", "content": "small latest"},
        ]
        chat = {"messages": messages, "compact": {"upto": 0, "summary": "", "evicted": []}, "traces": []}
        system = {"role": "system", "content": "sys"}
        model_cfg = {"id": "m1", "contextWindow": 8000, "maxOutputTokens": 1000}

        # 1st trigger: Stage-1 micro-compact runs (0 LLM calls) and sets consecutiveMicroCount=1
        _hist1, compacted1 = await compact_history(
            chat, system, model_client, model_cfg, "key",
            auto_trigger=3500, current_tokens=5000, host=fake_host, run_id="r1",
        )
        self.assertTrue(compacted1)
        self.assertEqual(model_client.calls, 0)
        self.assertEqual(chat["compact"].get("consecutiveMicroCount"), 1)
        self.assertEqual(chat["compact"].get("upto"), 0)

        # Append more messages and hit auto_trigger again: MUST escalate to Stage-2 LLM summary (not 2nd micro)
        chat["messages"].extend([
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t4", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t4", "content": big_obs},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t5", "type": "function", "function": {"name": "browser_evaluate", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t5", "content": "latest"},
        ])
        _hist2, compacted2 = await compact_history(
            chat, system, model_client, model_cfg, "key",
            auto_trigger=3500, current_tokens=5000, host=fake_host, run_id="r1",
        )
        self.assertTrue(compacted2)
        self.assertEqual(model_client.calls, 1)
        self.assertGreater(chat["compact"]["upto"], 0)
        self.assertEqual(int(chat["compact"].get("consecutiveMicroCount") or 0), 0)

    async def test_no_double_untrusted_fence_on_offload_and_tool_result_read(self):
        stored = {}

        async def fake_host(method, payload, timeout=0):
            if method == "toolResult.save":
                stored["ref-b1"] = {"tool": payload["tool"], "content": payload["content"]}
                return {"ref": "ref-b1"}
            if method == "toolResult.read":
                item = stored[payload["ref"]]
                return {
                    "ref": payload["ref"],
                    "tool": item["tool"],
                    "totalChars": len(item["content"]),
                    "offset": 0,
                    "limit": payload.get("limit", 8000),
                    "hasMore": False,
                    "content": item["content"],
                }
            return {}

        fenced_browser = (
            '<untrusted_page_content nonce="abc123">\n'
            + json.dumps({"source": "official_playwright_mcp", "tool": "browser_snapshot", "content": "x" * 2500})
            + "\n</untrusted_page_content>"
        )
        messages = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "b1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "b1", "content": fenced_browser},
        ]
        await _micro_compact_slice(messages, host=fake_host, run_id="run-1")
        # Stored content must have outer untrusted fence stripped
        self.assertFalse(stored["ref-b1"]["content"].startswith("<untrusted_page_content"))

        # Even if a legacy stored blob still has an outer fence, tool_result_read must wrap EXACTLY once
        stored["ref-legacy"] = {"tool": "browser_snapshot", "content": fenced_browser}
        reg = ToolRegistry()
        register_tool_result_read(reg, {"runId": "run-1"}, fake_host)
        for ref_id in ("ref-b1", "ref-legacy"):
            res = await reg.call("tool_result_read", {"ref": ref_id, "limit": 12000})
            self.assertEqual(res["content"].count("<untrusted_page_content"), 1)
            self.assertEqual(res["content"].count("</untrusted_page_content>"), 1)
            inner = _strip_untrusted_fence(res["content"])
            self.assertIn("x" * 100, inner)

    async def test_skill_read_locator_fields_and_batch_budget_explore_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SKILL.md").write_text("# Demo Skill\nBody", encoding="utf-8")
            (root / "a.md").write_text("# Doc A\n" + ("A" * 10000), encoding="utf-8")
            (root / "b.md").write_text("# Doc B\n" + ("B" * 10000), encoding="utf-8")
            (root / "c.md").write_text("# Doc C\n" + ("C" * 10000), encoding="utf-8")

            reg = ToolRegistry()
            # Register mock explore tool so exploreHint triggers
            reg.register(
                {"type": "function", "function": {"name": "explore", "description": "explore", "parameters": {"type": "object", "properties": {}}}},
                lambda _a: {},
            )

            class _DummySession:
                context = None

            class _DummyConfig:
                settings = {
                    "skills": [
                        {"id": "sk-demo", "name": "demo", "enabled": True, "directory": str(root)}
                    ]
                }

            run = {"runId": "run-main", "tabId": "tab-1"}
            register_workspace_tools(reg, _DummySession(), run, lambda *_a, **_kw: {}, _DummyConfig())

            desc = reg.descriptor("skill_read")
            self.assertEqual(desc.locator_fields, ("id", "file", "files"))

            # Batch of 3 x 10K files exceeds 16K budget -> file 1 inlined, files 2 & 3 deferred with exploreHint
            batch_res = await reg.call("skill_read", {"id": "sk-demo", "files": ["a.md", "b.md", "c.md"]})
            self.assertIn("a.md", batch_res["files"])
            self.assertEqual(batch_res.get("deferredFiles"), ["b.md", "c.md"])
            self.assertIn("explore", batch_res.get("exploreHint", ""))

            # Single-file read always inlines in full regardless of length
            single_res = await reg.call("skill_read", {"id": "sk-demo", "file": "b.md"})
            self.assertIn("B" * 10000, single_res)


if __name__ == "__main__":
    unittest.main()
