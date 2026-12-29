import json
import unittest
from types import SimpleNamespace

from dv_agent.react_context import ContextService
from dv_agent.reliability import completion_record
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.tool_registry import ToolRegistry
from dv_agent.workspace_tools import register_workspace_tools


class LogReviewImprovementsTests(unittest.IsolatedAsyncioTestCase):
    async def test_ambient_date_injected_without_seconds_and_completion_goal_fallback(self):
        seen_messages = []

        async def complete(config, key, messages, tools, delta):
            seen_messages.append(messages)
            return {"role": "assistant", "content": "done"}

        async def noop(*_, **__):
            pass

        rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
        )
        run = {"runId": "r1", "tabId": "tab-1", "messageStartIndex": 0}
        chat = {"id": "c1", "messages": [{"role": "user", "content": "今年 GitHub 趋势"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "sys", ToolRegistry(), rt))

        self.assertTrue(seen_messages)
        ambient = [m["content"] for m in seen_messages[0] if isinstance(m.get("content"), str) and "[当前环境日期，仅作时间参考]" in m["content"]]
        self.assertEqual(len(ambient), 1)
        payload = json.loads(ambient[0].split("\n", 1)[1])
        self.assertRegex(payload["localDate"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("timezone", payload)

        rec = completion_record(run, [], [], chat=chat)
        self.assertEqual(rec["goal"], "今年 GitHub 趋势")

    async def test_offloaded_json_has_key_index_and_semantic_trace_target(self):
        registry = ToolRegistry()

        async def big_eval(_):
            return {"value": {"repoA": "x" * 15000, "repoB": "y" * 15000}}

        async def host(method, args, **_kwargs):
            if method == "toolResult.save":
                return {"ref": "ref-123", "totalChars": len(args["content"])}
            if method == "artifact.write":
                return {"id": "art-1", "name": args["name"], "sizeBytes": len(args["content"]), "previewUrl": "artifact://chat/c/report.md"}
            return {}

        registry.register({"type": "function", "function": {"name": "browser_eval"}}, big_eval, classification="side_effect")
        cfg = SimpleNamespace(settings={"skills": []})
        async def noop(*_, **__):
            pass
        run = {"runId": "r2", "tabId": "tab-1", "deliverables": []}
        register_workspace_tools(
            registry,
            SimpleNamespace(host=host, config=cfg, checkpoint=noop),
            run,
            host,
            cfg,
        )

        turns = 0

        async def complete(config, key, messages, tools, delta):
            nonlocal turns
            turns += 1
            if turns == 1:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "browser_eval", "arguments": "{}"}}]}
            if turns == 2:
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "report.md", "content": "line1\nline2"})}}]}
            return {"role": "assistant", "content": "ok"}

        rt = SimpleNamespace(
            config=cfg,
            model=SimpleNamespace(complete=complete),
            checkpoint=noop,
            event=noop,
            host=host,
        )
        chat = {"id": "c2", "messages": [{"role": "user", "content": "go"}], "traces": []}
        await AgentExecutor().execute(RunContext(run, chat, {}, "sys", registry, rt))

        eval_tool_msg = next(m for m in chat["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "c1")
        raw_eval = eval_tool_msg["content"]
        if raw_eval.startswith("<untrusted_page_content"):
            raw_eval = raw_eval.split("\n", 1)[1].rsplit("\n</untrusted_page_content>", 1)[0]
        eval_json = json.loads(raw_eval)
        self.assertEqual([item["key"] for item in eval_json["keyIndex"]], ["repoA", "repoB"])

        art_tool_msg = next(m for m in chat["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "c2")
        art_json = json.loads(art_tool_msg["content"])
        self.assertTrue(art_json["verifiedWrite"])
        self.assertEqual(art_json["lineCount"], 2)
        self.assertEqual(art_json["headPreview"], "line1\nline2")

        art_trace = next(t for t in chat["traces"] if t.get("name") == "artifact_write")
        self.assertEqual(art_trace["target"], "artifact:report.md")

    def test_read_image_echoes_requested_id_and_survives_invalidation(self):
        from dv_agent.media import ensure_media_buffer

        media = ensure_media_buffer(SimpleNamespace())
        b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        media.ingest_tool_result("readImage", "c_read", {
            "kind": "screenshot",
            "imageKind": "browser_screenshot",
            "content": [{"type": "image", "mimeType": "image/png", "data": b64}],
        }, round_idx=1)
        media.register_image_alias("alias-shot", "c_read")

        resolved = media.resolve_image_for_read("alias-shot")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["imageId"], "c_read")
        self.assertEqual(resolved["requestedId"], "alias-shot")
        self.assertTrue(resolved["deduplicatedInContext"])

        # Explicit readImage recall should not be immediately dropped by invalidate_latest_screenshot
        media.invalidate_latest_screenshot(round_idx=2, tab_id="tab-1")
        self.assertIn("c_read", media.transient_images)
