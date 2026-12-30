"""Regression tests for Phase 3 (P1-01 Explore contract + task-level read budget & P1-03 probe diagnostics)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from dv_agent.errors import AppError
from dv_agent.explore import EXPLORE_SCHEMA, build_explore_suggestion, prepare
from dv_agent.tool_registry import ToolRegistry
from dv_agent.workspace_tools import register_workspace_tools


class ExploreContractAndBudgetTests(unittest.IsolatedAsyncioTestCase):
    def test_build_explore_suggestion_passes_real_schema_and_puts_refs_inside_task(self) -> None:
        payload = build_explore_suggestion(
            "research-components",
            "对比候选组件的配置及限制",
            refs=["skill:demo-skill"],
        )
        self.assertEqual(set(payload.keys()), {"tasks"})
        self.assertEqual(len(payload["tasks"]), 1)
        task = payload["tasks"][0]
        self.assertEqual(task["refs"], ["skill:demo-skill"])
        prepared = prepare(payload)
        self.assertEqual(prepared["tasks"][0]["exploreSkillIds"], ["demo-skill"])

        # Top-level refs must be rejected by real schema
        with self.assertRaises(AppError):
            prepare({"tasks": [{"id": "t1", "prompt": "p"}], "refs": ["skill:demo-skill"]})

    async def test_skill_read_batch_overflow_emits_schema_valid_explore_suggestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "SKILL.md"), "w", encoding="utf-8") as f:
                f.write("# Entry\n" + ("A" * 10000))
            with open(os.path.join(tmpdir, "ref1.md"), "w", encoding="utf-8") as f:
                f.write("# Ref1\n" + ("B" * 10000))
            with open(os.path.join(tmpdir, "ref2.md"), "w", encoding="utf-8") as f:
                f.write("# Ref2\n" + ("C" * 10000))

            registry = ToolRegistry()
            registry.register(
                {"type": "function", "function": {"name": "explore", "parameters": EXPLORE_SCHEMA}},
                lambda _args: None,
                classification="readonly",
            )
            run = {"runId": "r1", "profileId": "p1"}
            chat = {"messages": [], "traces": []}
            session = SimpleNamespace(context=SimpleNamespace(chat=chat), execution=None)
            config = SimpleNamespace(settings={"skills": [{"id": "skill-demo", "name": "Demo", "directory": tmpdir, "enabled": True}]})
            register_workspace_tools(registry, session, run, lambda *_a, **_kw: None, config)

            res = await registry.call("skill_read", {"id": "skill-demo", "files": ["SKILL.md", "ref1.md", "ref2.md"]})
            self.assertIn("deferredFiles", res)
            self.assertTrue(len(res["deferredFiles"]) >= 1)
            self.assertIn("exploreSuggestion", res)
            prepared = prepare(res["exploreSuggestion"])
            self.assertEqual(prepared["tasks"][0]["exploreSkillIds"], ["skill-demo"])
            self.assertNotIn("refs=['skill:", res.get("exploreHint", ""))

    def test_probe_diagnostics_schema_fields(self) -> None:
        # Verify EXPLORE_SCHEMA enforces refs inside task items, not top-level
        self.assertEqual(EXPLORE_SCHEMA["additionalProperties"], False)
        self.assertIn("refs", EXPLORE_SCHEMA["properties"]["tasks"]["items"]["properties"])
        self.assertNotIn("refs", EXPLORE_SCHEMA["properties"])


if __name__ == "__main__":
    unittest.main()
