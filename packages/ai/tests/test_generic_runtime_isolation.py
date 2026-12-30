"""Static isolation checks and Batch 1 locator/contract unit tests."""

from __future__ import annotations

import pathlib
import re
import unittest

from dv_agent.compact import _build_deterministic_fallback_summary, _format_compact_call_target
from dv_agent.mcp_client import MCPManager
from dv_agent.tool_registry import ToolRegistry
from dv_agent.uncertain_actions import (
    action_fingerprint,
    build_locator_summary,
    build_uncertain_record,
    is_valid_locator_summary,
    normalize_loaded_record,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]

# Phase 1: generic prompts, tool descriptions, policies, and desktop host (excluding extension registration, docs, compat).
PHASE1_GENERIC_FILES = [
    REPO_ROOT / "src" / "desktop" / "host.ts",
    REPO_ROOT / "src" / "desktop" / "browser-mcp-host.ts",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "capability_contracts.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "context_resources.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "reference_router.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "compact.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "reliability.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "state_machine.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "react_context.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "uncertain_actions.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "tool_policy.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "tool_registry.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "explore.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "runtime.py",
    REPO_ROOT / "packages" / "ai" / "dv_agent" / "execution.py",
]

FORBIDDEN_BUSINESS_RE = re.compile(
    r"\b(?:figma|dataview|builtin-figma|designId|__DVSDK__)\b",
    re.IGNORECASE,
)

# Full Batch 3 isolation: generic ledger & executor must not use visual/pixel/pageRevision/legacy scoring for progress.
FORBIDDEN_LEDGER_PROGRESS_RE = re.compile(
    r"\b(?:visual_changed|batch_visual_changed|batch_target_observed|batch_opaque_eval|"
    r"evaluate_call_evidence|seen_result_hashes|refinement_cycles|pre_mutation_read_rounds|"
    r"post_mutation_stall|refinement_budget_exhausted)\b"
)


class GenericRuntimeIsolationPhase1Tests(unittest.TestCase):
    def test_no_business_names_or_fixed_service_branches_in_generic_runtime(self):
        violations: list[str] = []
        for path in PHASE1_GENERIC_FILES:
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if FORBIDDEN_BUSINESS_RE.search(line):
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{idx}: {line.strip()}")
        self.assertEqual(violations, [], f"Found forbidden business identifiers in generic runtime:\n" + "\n".join(violations))

    def test_full_isolation_no_visual_or_evidence_scoring_in_generic_ledger_and_executor(self):
        violations: list[str] = []
        for path in (
            REPO_ROOT / "packages" / "ai" / "dv_agent" / "execution.py",
            REPO_ROOT / "packages" / "ai" / "dv_agent" / "tool_executor.py",
        ):
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if FORBIDDEN_LEDGER_PROGRESS_RE.search(line):
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{idx}: {line.strip()}")
        self.assertEqual(violations, [], f"Found forbidden visual/evidence progress coupling:\n" + "\n".join(violations))

    def test_tool_registry_only_accepts_trusted_locator_fields_intersected_with_schema(self):
        reg = ToolRegistry()
        schema = {
            "type": "function",
            "function": {
                "name": "mcp_ext_0",
                "description": "mock tool",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "boardKey": {"type": "string"},
                        "itemId": {"type": "string"},
                        "secretToken": {"type": "string"},
                    },
                },
            },
        }
        reg.register(
            schema,
            lambda args: args,
            protocol="mcp",
            builtin_trusted=True,
            locator_fields=("boardKey", "nonExistentField", "itemId"),
        )
        desc = reg.descriptor("mcp_ext_0")
        self.assertIsNotNone(desc)
        self.assertEqual(desc.locator_fields, ("boardKey", "itemId"))

        # Untrusted external MCP cannot register custom locator_fields in v1.
        untrusted_schema = {
            "type": "function",
            "function": {
                "name": "mcp_untrusted_0",
                "description": "untrusted tool",
                "parameters": schema["function"]["parameters"],
            },
        }
        reg.register(
            untrusted_schema,
            lambda args: args,
            protocol="mcp",
            builtin_trusted=False,
            locator_fields=("boardKey",),
        )
        self.assertEqual(reg.descriptor("mcp_untrusted_0").locator_fields, ())

    def test_locator_summary_sanitizes_credentials_paths_arrays_and_nested_objects(self):
        args = {
            "url": "https://alice:topsecret@example.test/files/123?token=abc123&view=grid",
            "path": r"C:\Users\alice\Documents\secret-project\export.png",
            "apiKey": "sk-live-999999",
            "items": ["a", "b", "c", "d", "e"],
            "nested": {"id": "n-1", "blob": "x" * 500},
        }
        summary = build_locator_summary(args, ("url", "path", "apiKey", "items", "nested"), max_fields=5, max_total_chars=400)
        self.assertNotIn("alice:topsecret", summary["url"])
        self.assertNotIn("abc123", summary["url"])
        self.assertIn("example.test/files/123", summary["url"])
        self.assertNotIn("Users", summary["path"])
        self.assertTrue(summary["path"].endswith("secret-project/export.png"))
        self.assertEqual(summary["apiKey"], "[REDACTED]")
        self.assertEqual(summary["items"], ["a", "b", "c", "+2"])
        self.assertEqual(summary["nested"], {"id": "n-1"})
        self.assertTrue(is_valid_locator_summary(summary))

    def test_saved_locator_summary_survives_extension_disable_and_fingerprint_is_independent(self):
        args = {"boardKey": "B-42", "itemId": "I-9", "payload": {"x": 1}}
        run = {"runId": "run-1", "profileId": "prof-1"}
        rec = build_uncertain_record(
            "call-1",
            run,
            "mcp_ext_0",
            args,
            source="mcp:ext-alpha",
            locator_fields=("boardKey", "itemId"),
        )
        self.assertEqual(rec["locatorSummary"], {"boardKey": "B-42", "itemId": "I-9"})
        self.assertEqual(
            rec["fingerprint"],
            action_fingerprint("prof-1", "mcp_ext_0", args, source="mcp:ext-alpha"),
        )
        # After extension is disabled/uninstalled, normalize_loaded_record preserves valid snapshot.
        loaded = normalize_loaded_record(rec)
        self.assertEqual(loaded["locatorSummary"], {"boardKey": "B-42", "itemId": "I-9"})

        # Compaction uses saved snapshot even without active extension metadata.
        label = _format_compact_call_target("mcp_ext_0", args, locator_summary=loaded["locatorSummary"])
        self.assertIn("boardKey=B-42", label)
        self.assertIn("itemId=I-9", label)

        msgs = [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "mcp_ext_0", "arguments": '{"boardKey":"B-42","itemId":"I-9"}'}}]},
            {"role": "tool", "tool_call_id": "call-1", "name": "mcp_ext_0", "content": '{"ok":true}'},
        ]
        det = _build_deterministic_fallback_summary("", msgs, locator_summaries={"call-1": loaded["locatorSummary"]})
        self.assertIn("boardKey=B-42", det)
        self.assertIn("itemId=I-9", det)

        # Invalid snapshot is dropped and falls back to generic fields.
        corrupt = normalize_loaded_record({**rec, "locatorSummary": {"bad": 12345}})
        self.assertNotIn("locatorSummary", corrupt)

    def test_mcp_client_ignores_forged_builtin_locator_fields_when_untrusted(self):
        class DummyConfig:
            settings = {
                "mcp": [
                    {
                        "id": "ext-untrusted",
                        "name": "Untrusted",
                        "enabled": True,
                        "builtinTrusted": False,
                        "builtinToolLocatorFields": {"t1": ["secret"]},
                    },
                    {
                        "id": "ext-trusted",
                        "name": "Trusted",
                        "enabled": True,
                        "builtinTrusted": True,
                        "builtinToolLocatorFields": {"t1": ["boardKey"]},
                    },
                ]
            }

        mgr = MCPManager(DummyConfig(), lambda: None)
        mgr.connections["ext-untrusted"] = {
            "session": object(),
            "tools": [{"name": "t1", "description": "d", "inputSchema": {"type": "object", "properties": {"secret": {"type": "string"}}}}],
        }
        mgr.connections["ext-trusted"] = {
            "session": object(),
            "tools": [{"name": "t1", "description": "d", "inputSchema": {"type": "object", "properties": {"boardKey": {"type": "string"}}}}],
        }
        entries = {e["server"]: e for e in mgr.tools()}
        self.assertEqual(entries["ext-untrusted"]["locatorFields"], ())
        self.assertEqual(entries["ext-trusted"]["locatorFields"], ("boardKey",))


if __name__ == "__main__":
    unittest.main()
