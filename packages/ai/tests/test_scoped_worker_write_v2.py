"""ScopedWorker V2 controlled write delegation acceptance tests (W01-W12)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import unittest
from types import SimpleNamespace
from typing import Any

from dv_agent.capability_contracts import enforce_write_scope_pre_dispatch
from dv_agent.control_tools import handle_ask_user
from dv_agent.errors import AppError
from dv_agent.execution import ExecutionLedger, empty_notes
from dv_agent.parallel import build_worker_registry, run_parallel_tasks
from dv_agent.runtime import AgentExecutor, RunContext
from dv_agent.scoped_worker import (
    build_scoped_worker_registry,
    is_tool_write_delegatable,
    is_worker_write_enabled,
    revoke_worker_write_scope,
)
from dv_agent.tool_executor import ToolExecutionService
from dv_agent.tool_registry import ToolRegistry
from dv_agent.workspace_tools import register_workspace_candidate_target, register_workspace_tools


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_version(scope: str, digest: str, run_id: str = "") -> str:
    if scope == "draft":
        rkey = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
        return f"draft:{rkey}:{digest}"
    return f"session:{digest}"


class _InMemoryArtifactHost:
    """Deterministic in-memory host mimicking ArtifactsStore conditional write contracts."""

    def __init__(self, *, delay_write_s: float = 0.0, delay_read_s: float = 0.0) -> None:
        self.session_files: dict[str, str] = {}
        self.draft_files: dict[tuple[str, str], str] = {}
        self.delay_write_s = delay_write_s
        self.delay_read_s = delay_read_s
        self.write_calls: list[dict[str, Any]] = []
        self.write_in_flight = 0
        self.max_write_in_flight = 0
        self.read_in_flight = 0
        self.max_read_in_flight = 0
        self.corrupt_verify = False
        self.timeout_after_write = False
        self.on_write_enter: asyncio.Event | None = None
        self.write_release: asyncio.Event | None = None

    async def __call__(self, method: str, payload: dict[str, Any], **_kw: Any) -> Any:
        scoped = bool(payload.get("scoped"))
        run_id = str(payload.get("runId") or "")
        if method == "artifact.list":
            items = [{"name": n} for n in sorted(self.session_files.keys())]
            return {"items": items}
        if method == "artifact.read":
            self.read_in_flight += 1
            self.max_read_in_flight = max(self.max_read_in_flight, self.read_in_flight)
            try:
                if self.delay_read_s:
                    await asyncio.sleep(self.delay_read_s)
                name = str(payload["name"])
                if scoped and (run_id, name) in self.draft_files:
                    text = self.draft_files[(run_id, name)]
                    dig = _sha256(text)
                    return {
                        "name": name,
                        "content": text,
                        "digest": dig,
                        "version": _make_version("draft", dig, run_id),
                        "storageScope": "draft",
                    }
                if name in self.session_files:
                    text = self.session_files[name]
                    dig = _sha256(text)
                    return {
                        "name": name,
                        "content": text,
                        "digest": dig,
                        "version": _make_version("session", dig),
                        "storageScope": "session",
                        **({"fallbackToSession": True} if scoped else {}),
                    }
                raise AppError("产物文件不存在", "NOT_FOUND")
            finally:
                self.read_in_flight -= 1

        if method == "artifact.write":
            self.write_in_flight += 1
            self.max_write_in_flight = max(self.max_write_in_flight, self.write_in_flight)
            try:
                if self.on_write_enter is not None:
                    self.on_write_enter.set()
                if self.write_release is not None:
                    await self.write_release.wait()
                if self.delay_write_s:
                    await asyncio.sleep(self.delay_write_s)
                name = str(payload["name"])
                content = str(payload["content"])
                create_only = bool(payload.get("createOnly"))
                store = self.draft_files if scoped else self.session_files
                key: Any = (run_id, name) if scoped else name
                if create_only and key in store:
                    raise AppError(f"文件已存在，排他创建已拒绝覆盖：{name}", "ALREADY_EXISTS")
                store[key] = content
                self.write_calls.append({"method": method, "name": name, "content": content, "scoped": scoped})
                if self.timeout_after_write:
                    raise TimeoutError("host response timed out after write")
                dig = _sha256(content)
                scope = "draft" if scoped else "session"
                return {
                    "id": "art_" + dig[:8],
                    "name": name,
                    "path": f"/ws/{name}",
                    "previewUrl": f"artifact://chat/hash/{name}",
                    "mimeType": "text/plain",
                    "sizeBytes": len(content.encode("utf-8")),
                    "updatedAt": 1,
                    "storageScope": scope,
                    "digest": "0000bad" if self.corrupt_verify else dig,
                    "version": _make_version(scope, dig, run_id),
                    "verified": not self.corrupt_verify,
                }
            finally:
                self.write_in_flight -= 1

        if method == "artifact.edit":
            self.write_in_flight += 1
            self.max_write_in_flight = max(self.max_write_in_flight, self.write_in_flight)
            try:
                if self.delay_write_s:
                    await asyncio.sleep(self.delay_write_s)
                name = str(payload["name"])
                scope = "draft" if scoped else "session"
                exp_scope = payload.get("expectedStorageScope")
                if exp_scope and exp_scope != scope:
                    raise AppError("目标存储作用域不匹配", "TARGET_SCOPE_MISMATCH")
                store = self.draft_files if scoped else self.session_files
                key = (run_id, name) if scoped else name
                if key not in store:
                    raise AppError("产物文件不存在", "NOT_FOUND")
                orig = store[key]
                orig_dig = _sha256(orig)
                orig_ver = _make_version(scope, orig_dig, run_id)
                exp_ver = payload.get("expectedVersion")
                exp_dig = payload.get("expectedDigest")
                if exp_ver and exp_ver != orig_ver:
                    raise AppError("文件版本已变化，拒绝过期编辑", "VERSION_CONFLICT")
                if exp_dig and exp_dig != orig_dig:
                    raise AppError("文件内容摘要已变化，拒绝过期编辑", "VERSION_CONFLICT")
                updated = orig
                for edit in payload["edits"]:
                    updated = updated.replace(edit["target"], edit["replacement"], 1)
                store[key] = updated
                self.write_calls.append({"method": method, "name": name, "content": updated, "scoped": scoped})
                new_dig = _sha256(updated)
                return {
                    "id": "art_" + new_dig[:8],
                    "name": name,
                    "path": f"/ws/{name}",
                    "previewUrl": f"artifact://chat/hash/{name}",
                    "mimeType": "text/plain",
                    "sizeBytes": len(updated.encode("utf-8")),
                    "updatedAt": 2,
                    "storageScope": scope,
                    "digest": "0000bad" if self.corrupt_verify else new_dig,
                    "version": _make_version(scope, new_dig, run_id),
                    "verified": not self.corrupt_verify,
                }
            finally:
                self.write_in_flight -= 1

        raise AppError(f"Unsupported host method: {method}", "INVALID_ARGUMENT")


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


class _ScriptedModel:
    """Scripted model client returning per-prompt or sequential tool-call/text responses."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls = 0

    async def complete(self, model_cfg: dict, api_key: str, messages: list[dict], tools: list[dict], on_event: Any) -> dict:
        self.calls += 1
        res = self._handler(self.calls, messages, tools)
        if asyncio.iscoroutine(res):
            return await res
        return res


def _make_confirmed_scope(
    targets: list[str],
    *,
    profile_id: str = "prof_1",
    workspace_key: str = "ws_1",
) -> list[dict[str, Any]]:
    return [{
        "source": "ask_user",
        "questionId": "q_scope",
        "question": "确认允许写入目标",
        "choice": "允许",
        "allowedTargetIds": list(targets),
        "profileId": profile_id,
        "workspaceKey": workspace_key,
    }]


def _build_parent_env(
    *,
    host: _InMemoryArtifactHost,
    model_handler,
    write_enabled: bool = True,
    mode: str = "craft",
    scoped_deliverables: bool = False,
    confirmed_constraints: list[dict] | None = None,
    authorized_targets: list[str] | None = None,
):
    settings: dict[str, Any] = {
        "skills": [],
        "models": [{"id": "m1", "model": "gpt-test", "contextLimit": 128000}],
        "executionLimits": {"maxModelRequests": 40, "maxActiveMs": 600000},
        "v3Flags": {"workerWriteDelegation": write_enabled},
    }
    effective_constraints = (
        list(confirmed_constraints)
        if confirmed_constraints is not None
        else (_make_confirmed_scope(authorized_targets) if authorized_targets else [])
    )
    parent_run: dict[str, Any] = {
        "runId": "run_parent_1",
        "tabId": "tab_1",
        "profileId": "prof_1",
        "workspaceId": "ws_1",
        "chatId": "chat_1",
        "kind": "chat",
        "mode": mode,
        "status": "running",
        "taskState": empty_notes(),
        "confirmedConstraints": effective_constraints,
    }
    if scoped_deliverables:
        parent_run["deliverables"] = [{"id": "deliv_1", "filename": "report.md", "extension": ".md"}]
    parent_chat: dict[str, Any] = {
        "id": "chat_1",
        "messages": [{"role": "user", "content": "execute write task"}],
        "traces": [],
        "context": {"tokens": 0, "limit": 128000},
    }
    ledger = ExecutionLedger(parent_run, settings)
    write_lock = asyncio.Lock()

    def make_tools(run_obj: dict, sess_obj: Any) -> ToolRegistry:
        reg = ToolRegistry()
        register_workspace_tools(reg, sess_obj, run_obj, host, SimpleNamespace(settings=settings))
        return reg

    parent_rt = SimpleNamespace(
        config=SimpleNamespace(settings=settings),
        model=_ScriptedModel(model_handler),
        checkpoint=_noop,
        event=_noop,
        host=host,
        execution=ledger,
        write_lock=write_lock,
        authorization_lock=asyncio.Lock(),
        make_tools=make_tools,
    )
    parent_tools = make_tools(parent_run, parent_rt)
    parent_ctx = RunContext(
        run=parent_run,
        chat=parent_chat,
        model={"id": "m1", "model": "gpt-test", "contextLimit": 128000},
        key="k",
        tools=parent_tools,
        runtime=parent_rt,
        user_text="execute write task",
    )
    return parent_ctx, parent_rt, parent_run, settings


class ScopedWorkerWriteV2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_w01_unauthorized_write_is_100_percent_rejected(self) -> None:
        """W01: Worker without explicit write grant cannot obtain or execute write tools."""
        host = _InMemoryArtifactHost()
        parent_ctx, _rt, parent_run, _settings = _build_parent_env(
            host=host,
            model_handler=lambda *_a: {"content": "done"},
            write_enabled=True,
        )
        # 1. Registry filtering without allow_write excludes artifact_write & artifact_edit.
        ro_reg = build_scoped_worker_registry(
            parent_ctx.tools,
            allowed_tools=("artifact_write", "artifact_edit", "artifact_read"),
        )
        self.assertIn("artifact_read", ro_reg.entries)
        self.assertNotIn("artifact_write", ro_reg.entries)
        self.assertNotIn("artifact_edit", ro_reg.entries)

        # 2. Direct pre-dispatch guard fails closed for any Worker missing _workerWriteGrant.
        worker_run = {"runId": "run_parent_1:worker:w1", "parentRunId": "run_parent_1", "profileId": "prof_1"}
        desc = parent_ctx.tools.descriptor("artifact_write")
        self.assertTrue(is_tool_write_delegatable(parent_ctx.tools, "artifact_write"))
        with self.assertRaises(AppError) as ctx:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "a.txt", "content": "hi"},
                tool_cls="side_effect",
                parent_run=parent_run,
            )
        self.assertEqual(ctx.exception.code, "WORKER_PERMISSION")
        self.assertEqual(host.write_calls, [])

    async def test_w02_out_of_scope_and_identity_mismatch_rejected(self) -> None:
        """W02: Out-of-scope target, path traversal, or identity/run mismatch is 100% rejected."""
        host = _InMemoryArtifactHost()
        parent_ctx, _rt, parent_run, _settings = _build_parent_env(
            host=host,
            model_handler=lambda *_a: {"content": "done"},
            write_enabled=True,
            authorized_targets=["workspace:notes.md"],
        )
        desc = parent_ctx.tools.descriptor("artifact_write")
        worker_run = {
            "runId": "run_parent_1:worker:w2",
            "parentRunId": "run_parent_1",
            "profileId": "prof_1",
            "workspaceId": "ws_1",
            "chatId": "chat_1",
            "_workerWriteGrant": {
                "scopeId": "scope_notes",
                "parentRunId": "run_parent_1",
                "profileId": "prof_1",
                "workspaceId": "ws_1",
                "chatId": "chat_1",
                "allowedTools": ["artifact_write"],
                "allowedTargets": ["workspace:notes.md"],
                "revoked": False,
            },
        }
        # Out-of-scope file
        with self.assertRaises(AppError) as ctx1:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "other.md", "content": "x"},
                tool_cls="side_effect",
                parent_run=parent_run,
            )
        self.assertEqual(ctx1.exception.code, "SCOPE_VIOLATION")

        # Path traversal -> unverifiable
        with self.assertRaises(AppError) as ctx2:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "../escape.md", "content": "x"},
                tool_cls="side_effect",
                parent_run=parent_run,
            )
        self.assertEqual(ctx2.exception.code, "SCOPE_UNVERIFIABLE")

        # Profile mismatch -> WORKER_PERMISSION
        bad_parent = {**parent_run, "profileId": "prof_other"}
        with self.assertRaises(AppError) as ctx3:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "notes.md", "content": "x"},
                tool_cls="side_effect",
                parent_run=bad_parent,
            )
        self.assertEqual(ctx3.exception.code, "WORKER_PERMISSION")
        self.assertEqual(host.write_calls, [])

    async def test_w03_revocation_while_queued_blocks_write(self) -> None:
        """W03: Revoking write scope while Worker waits on write_lock prevents write execution."""
        host = _InMemoryArtifactHost()

        def model_handler(call_idx: int, messages: list[dict], _tools: list[dict]) -> dict:
            if not any(m.get("role") == "tool" for m in messages):
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc_w3",
                        "type": "function",
                        "function": {"name": "artifact_write", "arguments": json.dumps({"name": "a.md", "content": "hello"})},
                    }],
                }
            return {"content": "handled"}

        parent_ctx, parent_rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:a.md"],
        )
        # Hold parent write_lock while worker queues for it, then revoke before releasing.
        await parent_rt.write_lock.acquire()
        task = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {
                    "tasks": [{
                        "id": "w3",
                        "prompt": "write a.md",
                        "allowedTools": ["artifact_write"],
                        "scopeId": "scope_w3",
                        "writeTargets": ["a.md"],
                    }],
                },
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.sleep(0.05)
        revoke_worker_write_scope(parent_run, "scope_w3")
        parent_rt.write_lock.release()
        await task
        self.assertEqual(host.write_calls, [])
        self.assertNotIn("a.md", host.session_files)

    async def test_w04_and_w05_writes_serialized_while_reads_parallel(self) -> None:
        """W04 & W05: Main + multiple write workers serialize writes (max_in_flight=1); read workers stay parallel."""
        host = _InMemoryArtifactHost(delay_write_s=0.05, delay_read_s=0.06)
        host.session_files["r1.md"] = "read one"
        host.session_files["r2.md"] = "read two"

        def model_handler(_call_idx: int, messages: list[dict], _tools: list[dict]) -> dict:
            user_prompt = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "done"}
            if "write_w1" in user_prompt:
                return {"content": "", "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "w1.md", "content": "one"})}}]}
            if "write_w2" in user_prompt:
                return {"content": "", "tool_calls": [{"id": "tc_2", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "w2.md", "content": "two"})}}]}
            if "read_r1" in user_prompt:
                return {"content": "", "tool_calls": [{"id": "tc_r1", "type": "function", "function": {"name": "artifact_read", "arguments": json.dumps({"name": "r1.md"})}}]}
            return {"content": "", "tool_calls": [{"id": "tc_r2", "type": "function", "function": {"name": "artifact_read", "arguments": json.dumps({"name": "r2.md"})}}]}

        parent_ctx, parent_rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:main.md", "workspace:w1.md", "workspace:w2.md"],
        )
        # Main agent performs a write concurrently with 2 write workers via shared write_lock.
        async def _main_write_call() -> None:
            async with parent_rt.write_lock:
                await parent_ctx.tools.call("artifact_write", {"name": "main.md", "content": "main"})

        main_write = asyncio.create_task(_main_write_call())
        worker_writes = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {
                    "tasks": [
                        {"id": "w1", "prompt": "write_w1", "allowedTools": ["artifact_write"], "scopeId": "s1", "writeTargets": ["w1.md"]},
                        {"id": "w2", "prompt": "write_w2", "allowedTools": ["artifact_write"], "scopeId": "s2", "writeTargets": ["w2.md"]},
                    ],
                    "maxConcurrency": 3,
                },
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.gather(main_write, worker_writes)
        self.assertEqual(host.max_write_in_flight, 1)
        self.assertEqual(host.session_files["main.md"], "main")
        self.assertEqual(host.session_files["w1.md"], "one")
        self.assertEqual(host.session_files["w2.md"], "two")

        # W05: Two readonly workers execute reads concurrently.
        await run_parallel_tasks(
            parent_ctx,
            {
                "tasks": [
                    {"id": "r1", "prompt": "read_r1", "allowedTools": ["artifact_read"]},
                    {"id": "r2", "prompt": "read_r2", "allowedTools": ["artifact_read"]},
                ],
                "maxConcurrency": 2,
            },
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertGreaterEqual(host.max_read_in_flight, 2)

    async def test_w06_exclusive_create_preserves_existing_file(self) -> None:
        """W06: Worker artifact_write uses exclusive create; existing file stays intact."""
        host = _InMemoryArtifactHost()
        host.session_files["exist.md"] = "ORIGINAL"

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "failed as expected"}
            return {
                "content": "",
                "tool_calls": [{
                    "id": "tc_dup",
                    "type": "function",
                    "function": {"name": "artifact_write", "arguments": json.dumps({"name": "exist.md", "content": "OVERWRITE"})},
                }],
            }

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:exist.md"],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w6", "prompt": "create exist.md", "allowedTools": ["artifact_write"], "scopeId": "s6", "writeTargets": ["exist.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(host.session_files["exist.md"], "ORIGINAL")

    async def test_w07_stale_version_edit_rejected(self) -> None:
        """W07: Worker reading v1 then editing after file changed to v2 is rejected."""
        host = _InMemoryArtifactHost()
        host.session_files["doc.md"] = "line1\n"
        step = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            step["n"] += 1
            if step["n"] == 1:
                return {"content": "", "tool_calls": [{"id": "tc_r", "type": "function", "function": {"name": "artifact_read", "arguments": json.dumps({"name": "doc.md"})}}]}
            if step["n"] == 2:
                # Mutate underlying file externally before worker edits!
                host.session_files["doc.md"] = "line1\nexternal_change\n"
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc_e",
                        "type": "function",
                        "function": {"name": "artifact_edit", "arguments": json.dumps({"name": "doc.md", "edits": [{"target": "line1", "replacement": "LINE1"}]})},
                    }],
                }
            return {"content": "conflict observed"}

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:doc.md"],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w7", "prompt": "edit doc.md", "allowedTools": ["artifact_read", "artifact_edit"], "scopeId": "s7", "writeTargets": ["doc.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(host.session_files["doc.md"], "line1\nexternal_change\n")

    async def test_w08_draft_vs_session_fallback_mismatch_rejected(self) -> None:
        """W08: Scoped run reading fallback session file cannot edit draft or overwrite session original."""
        host = _InMemoryArtifactHost()
        host.session_files["report.md"] = "SESSION_ORIG"
        step = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            step["n"] += 1
            if step["n"] == 1:
                return {"content": "", "tool_calls": [{"id": "tc_r", "type": "function", "function": {"name": "artifact_read", "arguments": json.dumps({"name": "report.md"})}}]}
            if step["n"] == 2:
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc_e",
                        "type": "function",
                        "function": {"name": "artifact_edit", "arguments": json.dumps({"name": "report.md", "edits": [{"target": "SESSION_ORIG", "replacement": "HACKED"}]})},
                    }],
                }
            return {"content": "scope mismatch observed"}

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            scoped_deliverables=True,
            authorized_targets=["workspace:report.md"],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w8", "prompt": "edit report.md", "allowedTools": ["artifact_read", "artifact_edit"], "scopeId": "s8", "writeTargets": ["report.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(host.session_files["report.md"], "SESSION_ORIG")
        self.assertEqual(host.draft_files, {})

    async def test_w09_timeout_after_write_blocks_blind_retry(self) -> None:
        """W09: Timeout/disconnect after write marks unresolved uncertain action on parent and blocks retry."""
        host = _InMemoryArtifactHost()
        host.timeout_after_write = True
        step = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            step["n"] += 1
            if step["n"] == 1:
                return {"content": "", "tool_calls": [{"id": "tc_t1", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "unc.md", "content": "v1"})}}]}
            if step["n"] == 2:
                # Model tries to blindly retry the write -> must be blocked by UNCERTAIN_ACTION_BLOCKED.
                return {"content": "", "tool_calls": [{"id": "tc_t2", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "unc2.md", "content": "v2"})}}]}
            return {"content": "stopped"}

        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:unc.md", "workspace:unc2.md"],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w9", "prompt": "write unc", "allowedTools": ["artifact_write"], "scopeId": "s9", "writeTargets": ["unc.md", "unc2.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        # First write reached host; second blind retry was blocked before host.
        self.assertEqual(len(host.write_calls), 1)
        self.assertTrue(parent_run.get("unresolvedUncertainActions"))

    async def test_w10_worker_summary_failure_preserves_parent_write_facts(self) -> None:
        """W10: Even if Worker fails during final summary, parent_run retains the synchronized write fact."""
        host = _InMemoryArtifactHost()
        step = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            step["n"] += 1
            if step["n"] == 1:
                return {"content": "", "tool_calls": [{"id": "tc_ok", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "fact.md", "content": "persisted"})}}]}
            raise RuntimeError("summary model crashed")

        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:fact.md"],
        )
        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w10", "prompt": "write fact.md", "allowedTools": ["artifact_write"], "scopeId": "s10", "writeTargets": ["fact.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(res["results"][0]["ok"])
        applied = (parent_run.get("executionFacts") or {}).get("appliedMutations") or []
        self.assertTrue(any(f.get("tool") == "artifact_write" for f in applied))

    async def test_w11_post_write_verification_failure_not_completed(self) -> None:
        """W11: Mismatched post-write digest fails with WRITE_VERIFICATION_FAILED and is not marked applied."""
        host = _InMemoryArtifactHost()
        host.corrupt_verify = True

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "verification failed"}
            return {"content": "", "tool_calls": [{"id": "tc_v", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "bad.md", "content": "expected"})}}]}

        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:bad.md"],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w11", "prompt": "write bad.md", "allowedTools": ["artifact_write"], "scopeId": "s11", "writeTargets": ["bad.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        applied = (parent_run.get("executionFacts") or {}).get("appliedMutations") or []
        uncertain = (parent_run.get("executionFacts") or {}).get("uncertainCalls") or []
        self.assertFalse(any(f.get("tool") == "artifact_write" for f in applied))
        self.assertTrue(any(u.get("tool") == "artifact_write" for u in uncertain) or bool(parent_run.get("unresolvedUncertainActions")))

    async def test_w12_disabled_write_flag_restores_v1_readonly_behavior(self) -> None:
        """W12: With workerWriteDelegation disabled (default), Worker remains strictly read-only."""
        self.assertFalse(is_worker_write_enabled({}))
        self.assertFalse(is_worker_write_enabled({"v3Flags": {}}))

        host = _InMemoryArtifactHost()
        seen_tool_names: list[str] = []

        def model_handler(_c: int, _messages: list[dict], tools: list[dict]) -> dict:
            seen_tool_names.extend(t["function"]["name"] for t in tools)
            return {"content": "readonly only"}

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=False,
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w12", "prompt": "try write", "allowedTools": ["artifact_write", "artifact_read"], "scopeId": "s12", "writeTargets": ["x.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertIn("artifact_read", seen_tool_names)
        self.assertNotIn("artifact_write", seen_tool_names)
        self.assertEqual(host.write_calls, [])

    async def test_write_worker_resume_never_skips_execution_via_cached_receipt(self) -> None:
        """Write-capable run_scoped Worker must never reuse cached receipt on Resume."""
        host = _InMemoryArtifactHost()
        host.session_files["counter.md"] = "count=0"
        model_calls = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            model_calls["n"] += 1
            return {"content": f"run_{model_calls['n']}"}

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:counter.md"],
        )
        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "wr", "prompt": "update counter", "lifecycle": "run_scoped", "allowedTools": ["artifact_read", "artifact_edit"], "scopeId": "sr", "writeTargets": ["counter.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid = r1["results"][0]["workerId"]
        r2 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "wr", "prompt": "update counter", "resumeWorkerId": wid}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertNotEqual(r2["results"][0].get("cached"), True)
        self.assertTrue(r2["results"][0].get("ok"), f"Resume failed: {r2}")
        self.assertEqual(model_calls["n"], 2)

    async def test_w13_no_parent_scope_yields_readonly_worker(self) -> None:
        """W13: With workerWriteDelegation enabled but no explicit parent target authorization, Worker stays read-only."""
        host = _InMemoryArtifactHost()
        seen_tools: list[str] = []

        def model_handler(_c: int, _messages: list[dict], tools: list[dict]) -> dict:
            seen_tools.extend(t["function"]["name"] for t in tools)
            return {"content": "readonly"}

        parent_ctx, _rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            confirmed_constraints=[],
        )
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w13", "prompt": "try write", "allowedTools": ["artifact_write", "artifact_read"], "scopeId": "s13", "writeTargets": ["new.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertIn("artifact_read", seen_tools)
        self.assertNotIn("artifact_write", seen_tools)
        self.assertEqual(host.write_calls, [])

    async def test_w14_parent_auth_invalidated_or_identity_changed_rejects_write(self) -> None:
        """W14: Clearing parent authorization or changing profile/workspace invalidates worker write."""
        host = _InMemoryArtifactHost()
        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=lambda *_a: {"content": "done"},
            write_enabled=True,
            authorized_targets=["workspace:notes.md"],
        )
        desc = parent_ctx.tools.descriptor("artifact_write")
        worker_run = {
            "runId": "run_parent_1:worker:w14",
            "parentRunId": "run_parent_1",
            "profileId": "prof_1",
            "workspaceId": "ws_1",
            "chatId": "chat_1",
            "_workerWriteGrant": {
                "scopeId": "scope_14",
                "parentRunId": "run_parent_1",
                "profileId": "prof_1",
                "workspaceId": "ws_1",
                "chatId": "chat_1",
                "allowedTools": ["artifact_write"],
                "allowedTargets": ["workspace:notes.md"],
                "revoked": False,
            },
        }
        # 1. Parent confirmedConstraints cleared -> WORKER_PERMISSION
        parent_run["confirmedConstraints"] = []
        with self.assertRaises(AppError) as ctx1:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "notes.md", "content": "x"},
                tool_cls="side_effect",
                parent_run=parent_run,
            )
        self.assertEqual(ctx1.exception.code, "WORKER_PERMISSION")

        # 2. Parent constraint bound to a different workspace -> get_active_scope_targets returns None -> WORKER_PERMISSION
        parent_run["confirmedConstraints"] = _make_confirmed_scope(["workspace:notes.md"], workspace_key="ws_other")
        with self.assertRaises(AppError) as ctx2:
            enforce_write_scope_pre_dispatch(
                run=worker_run,
                tool_name="artifact_write",
                desc=desc,
                args={"name": "notes.md", "content": "x"},
                tool_cls="side_effect",
                parent_run=parent_run,
            )
        self.assertEqual(ctx2.exception.code, "WORKER_PERMISSION")

    async def test_w15_scope_shrunk_or_cancelled_while_queued_never_calls_host(self) -> None:
        """W15: Narrowing parent authorization or cancelling while waiting on write_lock prevents host call."""
        host = _InMemoryArtifactHost()

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "rejected"}
            return {
                "content": "",
                "tool_calls": [{
                    "id": "tc_w15",
                    "type": "function",
                    "function": {"name": "artifact_write", "arguments": json.dumps({"name": "b.md", "content": "x"})},
                }],
            }

        parent_ctx, parent_rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:a.md", "workspace:b.md"],
        )
        await parent_rt.write_lock.acquire()
        task = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w15", "prompt": "write b.md", "allowedTools": ["artifact_write"], "scopeId": "s15", "writeTargets": ["b.md"]}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.sleep(0.05)
        # Shrink parent authorization to exclude b.md while worker is queued on write_lock.
        parent_run["confirmedConstraints"] = _make_confirmed_scope(["workspace:a.md"])
        parent_rt.write_lock.release()
        await task
        self.assertEqual(host.write_calls, [])
        self.assertNotIn("b.md", host.session_files)

        # Also verify parent cancellation while queued prevents host call.
        parent_run["confirmedConstraints"] = _make_confirmed_scope(["workspace:b.md"])
        await parent_rt.write_lock.acquire()
        task2 = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w15b", "prompt": "write b.md", "allowedTools": ["artifact_write"], "scopeId": "s15b", "writeTargets": ["b.md"]}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.sleep(0.05)
        parent_run["status"] = "cancelled"
        parent_rt.write_lock.release()
        with self.assertRaises(asyncio.CancelledError):
            await task2
        self.assertEqual(host.write_calls, [])
        self.assertFalse(parent_rt.write_lock.locked())

    async def test_w16_resume_after_parent_auth_invalidated_forbids_write(self) -> None:
        """W16: Resuming a run_scoped write worker after parent authorization is invalidated revokes write access."""
        host = _InMemoryArtifactHost()
        seen_tools_by_call: list[list[str]] = []

        def model_handler(call_idx: int, messages: list[dict], tools: list[dict]) -> dict:
            seen_tools_by_call.append([t["function"]["name"] for t in tools])
            return {"content": f"step_{call_idx}"}

        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:doc.md"],
        )
        r1 = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w16", "prompt": "first", "lifecycle": "run_scoped", "allowedTools": ["artifact_read", "artifact_write"], "scopeId": "s16", "writeTargets": ["doc.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        wid = r1["results"][0]["workerId"]
        self.assertIn("artifact_write", seen_tools_by_call[0])

        # Invalidate parent authorization before Resume.
        parent_run["confirmedConstraints"] = []
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w16", "prompt": "second", "resumeWorkerId": wid}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertNotIn("artifact_write", seen_tools_by_call[-1])
        self.assertIn("artifact_read", seen_tools_by_call[-1])

    async def test_w20_fact_sync_exception_releases_lock_and_protects_unknown_state(self) -> None:
        """W20: If syncing write facts to parent_run raises, write_lock is released and uncertain state is recorded."""
        from unittest.mock import patch

        host = _InMemoryArtifactHost()
        step = {"n": 0}

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            step["n"] += 1
            if step["n"] == 1:
                return {"content": "", "tool_calls": [{"id": "tc_20a", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "f1.md", "content": "one"})}}]}
            if step["n"] == 2:
                return {"content": "", "tool_calls": [{"id": "tc_20b", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "f2.md", "content": "two"})}}]}
            return {"content": "stopped"}

        parent_ctx, parent_rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:f1.md", "workspace:f2.md"],
        )
        with patch("dv_agent.tool_executor._sync_worker_write_fact_to_parent", side_effect=RuntimeError("sync boom")):
            await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w20", "prompt": "write f1 and f2", "allowedTools": ["artifact_write"], "scopeId": "s20", "writeTargets": ["f1.md", "f2.md"]}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        # Lock must be released (no deadlock), uncertain action recorded, and second blind write blocked!
        self.assertFalse(parent_rt.write_lock.locked())
        self.assertTrue(parent_run.get("unresolvedUncertainActions"))
        self.assertEqual(len(host.write_calls), 1)
        self.assertNotIn("f2.md", host.session_files)

    async def test_w21_missing_verified_version_or_digest_rejected(self) -> None:
        """W21: Missing verified=True, version, or digest from host fails strict verification."""
        for label, bad_fields in [
            ("missing_verified", {"verified": None}),
            ("missing_version", {"version": ""}),
            ("missing_digest", {"digest": ""}),
        ]:
            with self.subTest(case=label):
                base_host = _InMemoryArtifactHost()

                async def faulty_host(method: str, payload: dict[str, Any], **kw: Any) -> Any:
                    res = await base_host(method, payload, **kw)
                    if method == "artifact.write" and isinstance(res, dict):
                        res = {**res, **bad_fields}
                        if bad_fields.get("verified") is None:
                            res.pop("verified", None)
                    return res

                def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
                    if any(m.get("role") == "tool" for m in messages):
                        return {"content": "failed verification"}
                    return {"content": "", "tool_calls": [{"id": f"tc_{label}", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "strict.md", "content": "ok"})}}]}

                parent_ctx, _rt, parent_run, _ = _build_parent_env(
                    host=faulty_host,  # type: ignore[arg-type]
                    model_handler=model_handler,
                    write_enabled=True,
                    authorized_targets=["workspace:strict.md"],
                )
                res = await run_parallel_tasks(
                    parent_ctx,
                    {"tasks": [{"id": f"w21_{label}", "prompt": "write strict.md", "allowedTools": ["artifact_write"], "scopeId": "s21", "writeTargets": ["strict.md"]}]},
                    executor_cls=AgentExecutor,
                    registry_cls=ToolRegistry,
                    context_cls=RunContext,
                )
                applied = (parent_run.get("executionFacts") or {}).get("appliedMutations") or []
                self.assertFalse(any(f.get("tool") == "artifact_write" for f in applied))
                self.assertNotIn("sourceRefs", res["results"][0])
                self.assertTrue(parent_run.get("unresolvedUncertainActions"))

    async def test_w22_generic_tool_source_refs_passed_verbatim(self) -> None:
        """W22: Generic trusted write tool returning non-workspace sourceRefs is passed through verbatim."""
        host = _InMemoryArtifactHost()

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "generic write done"}
            return {"content": "", "tool_calls": [{"id": "tc_gen", "type": "function", "function": {"name": "custom_record_write", "arguments": json.dumps({"recordId": "rec-42"})}}]}

        parent_ctx, parent_rt, parent_run, settings = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["custom:rec-42"],
        )
        orig_make_tools = parent_rt.make_tools

        def make_tools_with_generic(run_obj: dict, sess_obj: Any) -> ToolRegistry:
            reg = orig_make_tools(run_obj, sess_obj)

            async def _custom_write(args: dict[str, Any]) -> dict[str, Any]:
                return {
                    "verifiedWrite": True,
                    "sourceRefs": [f"custom:{args['recordId']}@rev9"],
                }

            reg.register(
                {
                    "type": "function",
                    "function": {
                        "name": "custom_record_write",
                        "description": "Generic delegatable write tool",
                        "parameters": {
                            "type": "object",
                            "properties": {"recordId": {"type": "string"}},
                            "required": ["recordId"],
                        },
                    },
                },
                _custom_write,
                classification="side_effect",
                source="builtin",
                builtin_trusted=True,
                effect_type="mutation",
                capabilities={
                    "access": "write",
                    "workerWriteDelegatable": True,
                    "conditionalWrite": True,
                    "resourceNamespace": "custom",
                },
                resolve_write_targets=lambda a: {str(a.get("recordId") or "")} if a.get("recordId") else None,
            )
            return reg

        parent_rt.make_tools = make_tools_with_generic
        parent_ctx.tools = make_tools_with_generic(parent_run, parent_rt)
        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w22", "prompt": "write custom", "allowedTools": ["custom_record_write"], "scopeId": "s22", "writeTargets": ["custom:rec-42"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(res["results"][0].get("sourceRefs"), ["custom:rec-42@rev9"])

    async def test_w23_new_file_candidate_target_authorization_flow(self) -> None:
        """W23: New file registered as trusted candidate -> authorized via ask_user -> succeeds; unapproved rejected."""
        host = _InMemoryArtifactHost()

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "created"}
            return {"content": "", "tool_calls": [{"id": "tc_new", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "drafts/new_plan.md", "content": "# Plan"})}}]}

        parent_ctx, _rt, parent_run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            confirmed_constraints=[],
        )
        # 1. Registering candidate target alone NEVER grants write permission.
        cand_id = register_workspace_candidate_target(parent_run, "drafts/new_plan.md")
        self.assertEqual(cand_id, "workspace:drafts/new_plan.md")
        with self.assertRaises(AppError):
            register_workspace_candidate_target(parent_run, "../escape.md")

        # Without ask_user confirmation, Worker stays read-only and does not write.
        await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w23_pre", "prompt": "create plan", "allowedTools": ["artifact_write"], "scopeId": "s23", "writeTargets": ["drafts/new_plan.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertEqual(host.write_calls, [])

        # 2. Confirm candidate via ask_user -> creates confirmedConstraints -> Worker succeeds.
        async def _wait_interaction(_kind: str, _payload: dict[str, Any]) -> dict[str, Any]:
            return {"selectedIds": ["opt_approve"]}

        ask_session = SimpleNamespace(running=parent_run, wait_interaction=_wait_interaction)
        # Unregistered target must be rejected by ask_user.
        with self.assertRaises(AppError):
            await handle_ask_user(ask_session, {
                "question": "允许创建？",
                "options": [
                    {"id": "opt_approve", "label": "允许", "allowedTargetIds": ["workspace:unregistered.md"]},
                    {"id": "opt_deny", "label": "拒绝"},
                ],
            })
        # Registered candidate is accepted by ask_user.
        ask_res = await handle_ask_user(ask_session, {
            "question": "允许创建？",
            "options": [
                {"id": "opt_approve", "label": "允许", "allowedTargetIds": [cand_id]},
                {"id": "opt_deny", "label": "拒绝"},
            ],
        })
        self.assertTrue(ask_res["answered"])

        res = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w23_ok", "prompt": "create plan", "allowedTools": ["artifact_write"], "scopeId": "s23", "writeTargets": ["drafts/new_plan.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertTrue(res["results"][0]["ok"])
        self.assertEqual(host.session_files.get("drafts/new_plan.md"), "# Plan")
        self.assertTrue(any(r.startswith("workspace:drafts/new_plan.md@session:") for r in (res["results"][0].get("sourceRefs") or [])))

        # Unapproved target in same run is rejected with SCOPE_VIOLATION.
        res_unapproved = await run_parallel_tasks(
            parent_ctx,
            {"tasks": [{"id": "w23_bad", "prompt": "create other", "allowedTools": ["artifact_write"], "scopeId": "s23", "writeTargets": ["drafts/other.md"]}]},
            executor_cls=AgentExecutor,
            registry_cls=ToolRegistry,
            context_cls=RunContext,
        )
        self.assertFalse(res_unapproved["results"][0]["ok"])
        self.assertNotIn("drafts/other.md", host.session_files)

    async def test_w24_cancel_before_and_after_lock_acquire_no_leak_or_wrong_release(self) -> None:
        """W24: Cancelling while waiting on write_lock does not release holder's lock; cancelling after acquire releases cleanly."""
        host = _InMemoryArtifactHost()

        def model_handler(_c: int, messages: list[dict], _t: list[dict]) -> dict:
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "done"}
            return {"content": "", "tool_calls": [{"id": "tc_24", "type": "function", "function": {"name": "artifact_write", "arguments": json.dumps({"name": "c24.md", "content": "hi"})}}]}

        parent_ctx, parent_rt, _run, _ = _build_parent_env(
            host=host,
            model_handler=model_handler,
            write_enabled=True,
            authorized_targets=["workspace:c24.md"],
        )
        # Part 1: Cancel while waiting for write_lock held by another task -> holder's lock stays locked!
        await parent_rt.write_lock.acquire()
        t_wait = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w24a", "prompt": "write", "allowedTools": ["artifact_write"], "scopeId": "s24", "writeTargets": ["c24.md"]}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.sleep(0.05)
        t_wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_wait
        self.assertTrue(parent_rt.write_lock.locked(), "Cancelling waiter must NOT release holder's lock")
        self.assertEqual(host.write_calls, [])
        parent_rt.write_lock.release()
        self.assertFalse(parent_rt.write_lock.locked())

        # Part 2: Cancel AFTER acquiring write_lock (while inside host write) -> lock is released cleanly!
        host.on_write_enter = asyncio.Event()
        host.write_release = asyncio.Event()
        t_held = asyncio.create_task(
            run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "w24b", "prompt": "write", "allowedTools": ["artifact_write"], "scopeId": "s24", "writeTargets": ["c24.md"]}]},
                executor_cls=AgentExecutor,
                registry_cls=ToolRegistry,
                context_cls=RunContext,
            )
        )
        await asyncio.wait_for(host.on_write_enter.wait(), timeout=2.0)
        self.assertTrue(parent_rt.write_lock.locked())
        t_held.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_held
        self.assertFalse(parent_rt.write_lock.locked(), "Cancelling lock holder must release write_lock cleanly")


if __name__ == "__main__":
    unittest.main()
