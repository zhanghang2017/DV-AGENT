"""Parallel read-only worker orchestration, budget attribution, and parent-child cancellation."""

from __future__ import annotations

import asyncio
import copy
import json
import time
import uuid
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft202012Validator, SchemaError as JsonSchemaError

from .capability_contracts import get_active_scope_targets
from .context import now
from .explore import configure, handoff, guard_reads, skill_scope, skill_summary
from .errors import AppError
from .execution import BudgetExceeded, ExecutionLedger, MAIN_RESERVED_MODEL_REQUESTS, SummaryModel, empty_notes, within_budget
from .media import RunMediaBuffer, ensure_media_buffer
from .research_intent import extract_fenced_json
from .scoped_worker import (
    DEFAULT_WORKER_CONCURRENCY,
    EPHEMERAL_WORKER_MAX_REQUESTS,
    MAX_WORKER_CONCURRENCY,
    READONLY_WORKER_CONTRACT,
    RUN_SCOPED_WORKER_MAX_REQUESTS,
    ScopedWorker,
    VALID_REASONING_EFFORTS,
    WORKER_DEFAULT_EXCLUDED_TOOLS,
    WorkerReceipt,
    WorkerSpec,
    build_scoped_worker_registry,
    collect_image_versions,
    collect_resource_versions,
    collect_skill_versions,
    collect_trusted_parent_refs,
    export_worker_evidence_to_parent,
    get_worker_pool,
    is_tool_write_delegatable,
    is_worker_write_enabled,
    is_worker_write_scope_revoked,
    normalize_confirmed_constraints,
    register_suspended_worker,
    resolve_worker_reasoning_effort,
)
from .skills import read_skill

WORKER_EXCLUDED_TOOLS = WORKER_DEFAULT_EXCLUDED_TOOLS


_MAX_RESULT_SCHEMA_BYTES = 65_536
_MAX_RESULT_SCHEMA_DEPTH = 16


def _inspect_schema_safety(node: Any, depth: int = 0) -> None:
    if depth > _MAX_RESULT_SCHEMA_DEPTH:
        raise AppError(f"resultSchema 嵌套深度超过限制（最多 {_MAX_RESULT_SCHEMA_DEPTH} 层）", "INVALID_ARGUMENT")
    if isinstance(node, dict):
        ref = node.get("$ref")
        if ref is not None:
            if not isinstance(ref, str) or not ref.startswith("#"):
                raise AppError(f"resultSchema 仅允许本地 $ref（以 # 开头），禁止外部引用：{ref}", "INVALID_ARGUMENT")
        for val in node.values():
            _inspect_schema_safety(val, depth + 1)
    elif isinstance(node, list):
        for elem in node:
            _inspect_schema_safety(elem, depth + 1)


def _validate_result_schema_definition(schema: Any) -> None:
    """Validate resultSchema syntax, size, nesting depth, and disallow remote $ref before dispatch."""
    if not isinstance(schema, dict):
        raise AppError("resultSchema 必须为 JSON Schema 对象", "INVALID_ARGUMENT")
    raw = json.dumps(schema, ensure_ascii=False)
    if len(raw.encode("utf-8")) > _MAX_RESULT_SCHEMA_BYTES:
        raise AppError(f"resultSchema 体积超过限制（最大 {_MAX_RESULT_SCHEMA_BYTES} 字节）", "INVALID_ARGUMENT")
    _inspect_schema_safety(schema, 0)
    try:
        Draft202012Validator.check_schema(schema)
    except JsonSchemaError as err:
        raise AppError(f"resultSchema 不是合法的 JSON Schema：{err.message}", "INVALID_ARGUMENT") from err


def _validate_json_schema(value: Any, schema: Any, path: str = "$") -> str | None:
    """Validate value against a full JSON Schema (Draft 2020-12 / Draft-07 compatible)."""
    if not isinstance(schema, dict):
        return None
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
    if not errors:
        return None
    first = errors[0]
    err_path = path
    for seg in first.absolute_path:
        err_path += f"[{seg}]" if isinstance(seg, int) else f".{seg}"
    return f"{err_path}: {first.message}"


async def _noop_async(*_args: Any, **_kwargs: Any) -> None:
    return None


def build_worker_registry(
    source_registry: Any,
    registry_cls: type | None = None,
    excluded_tools: set[str] | frozenset[str] | None = None,
    allowed_tools: set[str] | frozenset[str] | None = None,
    *,
    authorized_refs: set[str] | frozenset[str] | None = frozenset(),
    own_refs: set[str] | list[str] | None = None,
    recheck_on_call: bool = True,
    allow_write: bool = False,
    write_grant: dict[str, Any] | None = None,
    parent_run: dict[str, Any] | None = None,
) -> Any:
    """Create a permission-scoped ToolRegistry for parallel worker tasks (delegates to ScopedWorker)."""
    return build_scoped_worker_registry(
        source_registry,
        registry_cls=registry_cls,
        excluded_tools=excluded_tools,
        allowed_tools=allowed_tools,
        authorized_refs=authorized_refs,
        own_refs=own_refs,
        recheck_on_call=recheck_on_call,
        allow_write=allow_write,
        write_grant=write_grant,
        parent_run=parent_run,
    )


def _ensure_parent_write_lock(parent_rt: Any) -> asyncio.Lock:
    """Return the Run-scoped shared async write mutex owned by the parent runtime."""
    lock = getattr(parent_rt, "write_lock", None)
    if isinstance(lock, asyncio.Lock):
        return lock
    lock = asyncio.Lock()
    try:
        parent_rt.write_lock = lock
    except Exception:
        pass
    return lock


def _build_worker_write_grant(
    *,
    parent_context: Any,
    parent_settings: dict[str, Any],
    available_registry: Any,
    explore_mode: str | None,
    scope_id: str | None,
    requested_allowed_tools: frozenset[str] | None,
    requested_write_targets: tuple[str, ...],
) -> dict[str, Any] | None:
    """Construct a runtime-verified worker write grant when all three authorities permit it.

    Returns None when write delegation is disabled or not requested; raises AppError when
    a requested write delegation violates parent authorization or scope boundaries.
    """
    if explore_mode or not is_worker_write_enabled(parent_settings):
        return None
    clean_scope = str(scope_id or "").strip()
    if not clean_scope or requested_allowed_tools is None:
        return None
    parent_run = parent_context.run
    parent_mode = str(parent_run.get("mode") or "").strip().lower()
    if parent_mode in {"ask", "plan"}:
        return None
    if is_worker_write_scope_revoked(parent_run, clean_scope):
        raise AppError(f"写入作用域 {clean_scope} 已被撤销", "WORKER_PERMISSION")

    parent_tools = parent_context.tools
    parent_filter = getattr(parent_context, "active_tool_filter", None)
    granted_tools: list[str] = []
    namespaces: set[str] = set()
    for tool_name in sorted(requested_allowed_tools):
        if tool_name not in available_registry.entries or tool_name not in parent_tools.entries:
            continue
        if parent_filter is not None:
            entry = parent_tools.entries.get(tool_name)
            orig_name = entry[3] if entry and entry[3] else tool_name
            if not bool(parent_filter(tool_name, orig_name)):
                continue
        if not is_tool_write_delegatable(available_registry, tool_name):
            continue
        desc = available_registry.descriptor(tool_name)
        caps = desc.capabilities if desc and isinstance(desc.capabilities, dict) else {}
        ns = str(caps.get("resourceNamespace") or "").strip()
        if ns:
            namespaces.add(ns)
        granted_tools.append(tool_name)

    if not granted_tools:
        return None

    normalized_targets: set[str] = set()
    default_ns = next(iter(namespaces)) if len(namespaces) == 1 else ""
    for raw_t in requested_write_targets:
        clean_t = str(raw_t or "").strip().replace("\\", "/")
        if not clean_t:
            continue
        if default_ns and ":" not in clean_t:
            clean_t = f"{default_ns}:{clean_t}"
        normalized_targets.add(clean_t)

    parent_scope_targets = get_active_scope_targets(parent_run)
    if not parent_scope_targets or not normalized_targets:
        return None
    effective_targets = normalized_targets & parent_scope_targets
    if not effective_targets:
        raise AppError(
            "委派写入目标超出父任务当前有效授权范围",
            "SCOPE_VIOLATION",
            data={"scopeId": clean_scope, "allowedTargetIds": sorted(parent_scope_targets)},
        )

    return {
        "scopeId": clean_scope,
        "parentRunId": str(parent_run.get("runId") or ""),
        "profileId": str(parent_run.get("profileId") or ""),
        "chatId": str(parent_context.chat.get("id") or ""),
        "workspaceId": str(parent_run.get("workspaceId") or ""),
        "workspacePath": str(parent_run.get("workspacePath") or ""),
        "allowedTools": granted_tools,
        "allowedTargets": sorted(effective_targets),
        "revoked": False,
    }


def extract_worker_partial_findings(worker_chat: dict) -> str:
    snippets: list[str] = []
    total = 0
    for msg in worker_chat.get("messages") or []:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and msg["content"].strip():
            text = msg["content"].strip()[:400]
            if '"error"' in text[:80]:
                continue
            if total + len(text) > 1500:
                break
            snippets.append(text)
            total += len(text)
    return "\n---\n".join(snippets)


async def synthesize_worker_timeout(model_client: Any, model_cfg: dict, api_key: str, worker_chat: dict, *, ledger=None) -> str:
    tool_msgs = [
        m
        for m in (worker_chat.get("messages") or [])
        if m.get("role") == "tool" and str(m.get("content") or "").strip()
    ]
    if not tool_msgs or ledger is None:
        return ""
    synth_messages = [
        *worker_chat.get("messages", []),
        {
            "role": "user",
            "content": "当前子任务已达到执行预算上限，请立即仅基于上述已收集到的工具返回结果，输出精简、客观的结构化结论（明确标注未完成部分，禁止编造数据或调用任何工具）。",
        },
    ]
    try:
        async with asyncio.timeout(15):
            model = SummaryModel(model_client, ledger, purpose="worker_summary")
            resp = await within_budget(model.complete(model_cfg, api_key, synth_messages, [], _noop_async), ledger)
            return str((resp or {}).get("content") or "").strip()
    except Exception:
        return ""


async def fallback_incomplete_worker(
    *,
    parent_rt: Any,
    worker_model: dict,
    api_key: str,
    worker_chat: dict,
    item_id: str,
    entry: dict,
    started_mono: float,
    sync_parent: Any,
    reason: str,
    activity_on_synth: str,
    activity_on_fail: str,
    existing_answer: str = "",
    ledger=None,
    stop_reason: str = "incomplete",
) -> dict:
    """Converge an incomplete or budget-capped worker into partial output before failing."""
    synth = existing_answer.strip() if existing_answer and existing_answer.strip() else ""
    can_synthesize = (
        not synth
        and ledger is not None
        and not getattr(ledger, "is_exhausted", lambda **_: False)(model=True)
    )
    if can_synthesize:
        synth = await synthesize_worker_timeout(parent_rt.model, worker_model, api_key, worker_chat, ledger=ledger)
    partial_raw = "" if synth else extract_worker_partial_findings(worker_chat)
    entry["finishedAt"] = now()
    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
    if synth:
        entry["status"] = "succeeded"
        entry["activity"] = activity_on_synth
        entry["outputPreview"] = " ".join(synth.split())[:160]
        await sync_parent(force=True)
        return {
            "id": item_id,
            "ok": True,
            "status": "partial",
            "partial": True,
            "summary": synth[:600],
            "output": synth,
            "unresolved": [reason] if reason else [],
            "stopReason": stop_reason,
            "resumable": False,
        }
    entry["status"] = "failed"
    entry["activity"] = activity_on_fail
    entry["error"] = reason
    if partial_raw:
        entry["outputPreview"] = " ".join(partial_raw.split())[:160]
    await sync_parent(force=True)
    return {
        "id": item_id,
        "ok": False,
        "status": "partial" if partial_raw else "failed",
        "summary": partial_raw[:600] if partial_raw else "",
        "error": reason,
        "unresolved": [reason] if reason else [],
        "stopReason": stop_reason,
        "resumable": False,
        **({"partial": True, "partialOutput": partial_raw} if partial_raw else {}),
    }


class RunParallelTracker:
    """Tracks active child worker tasks for a single RunSession so parent stop cancels and awaits them."""

    def __init__(self) -> None:
        self.active_tasks: set[asyncio.Task[Any]] = set()

    def register(self, task: asyncio.Task[Any]) -> None:
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

    async def cancel_all(self) -> None:
        pending = [t for t in list(self.active_tasks) if not t.done()]
        for t in pending:
            if not t.cancelling():
                t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.active_tasks.clear()


def ensure_parallel_tracker(rt: Any) -> RunParallelTracker:
    tracker = getattr(rt, "parallel_tracker", None)
    if isinstance(tracker, RunParallelTracker):
        return tracker
    tracker = RunParallelTracker()
    try:
        rt.parallel_tracker = tracker
    except Exception:
        pass
    return tracker


_READONLY_WORKER_CONTRACT = READONLY_WORKER_CONTRACT


async def run_parallel_tasks(
    parent_context: Any,
    args: dict,
    *,
    explore_mode: str | None = None,
    executor_cls: type,
    registry_cls: type,
    context_cls: type,
) -> dict:
    """Execute independent read-only/planning subtasks concurrently via unified ScopedWorker."""
    if not isinstance(args, dict) or not isinstance(args.get("tasks"), list) or not (1 <= len(args["tasks"]) <= 20):
        raise AppError("tasks 必须为包含 1 到 20 个子任务的数组", "INVALID_ARGUMENT")
    tasks = []
    for item in args["tasks"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not item["id"].strip()
            or not isinstance(item.get("prompt"), str)
            or not item["prompt"].strip()
        ):
            raise AppError("每个子任务必须包含非空的 id 和 prompt 字符串", "INVALID_ARGUMENT")
        if explore_mode and (
            item.get("skillRefs") is not None
            or item.get("allowedTools") is not None
            or item.get("resumeWorkerId") is not None
            or item.get("scopeId") is not None
            or item.get("writeTargets") is not None
        ):
            raise AppError("Invalid exploration fields", "INVALID_ARGUMENT")
        raw_skills = item.get("skillRefs")
        skill_refs: list[str] | None = None
        if raw_skills is not None:
            if not isinstance(raw_skills, list) or len(raw_skills) > 5 or not all(isinstance(s, str) and s.strip() for s in raw_skills):
                raise AppError("skillRefs 必须为最多 5 个非空技能 ID 的数组", "INVALID_ARGUMENT")
            skill_refs = list(dict.fromkeys(s.strip() for s in raw_skills))
        raw_images = item.get("imageRefs")
        image_refs: list[str] = []
        if raw_images is not None:
            if not isinstance(raw_images, list) or len(raw_images) > 8 or not all(isinstance(i, str) and i.strip() for i in raw_images):
                raise AppError("imageRefs 必须为最多 8 个非空图片 ID 的数组", "INVALID_ARGUMENT")
            image_refs = list(dict.fromkeys(i.strip() for i in raw_images))
        raw_context_refs = item.get("contextRefs")
        context_refs: list[str] | None = None
        if raw_context_refs is not None:
            if not isinstance(raw_context_refs, list) or len(raw_context_refs) > 16 or not all(isinstance(r, str) and r.strip() for r in raw_context_refs):
                raise AppError("contextRefs 必须为最多 16 个非空引用 ID 的数组", "INVALID_ARGUMENT")
            context_refs = list(dict.fromkeys(r.strip() for r in raw_context_refs))
        raw_allowed_tools = item.get("allowedTools")
        allowed_tools: list[str] | None = None
        if raw_allowed_tools is not None:
            if not isinstance(raw_allowed_tools, list) or not all(isinstance(t, str) and t.strip() for t in raw_allowed_tools):
                raise AppError("allowedTools 必须为字符串数组", "INVALID_ARGUMENT")
            allowed_tools = list(dict.fromkeys(t.strip() for t in raw_allowed_tools))
        raw_scope_id = item.get("scopeId")
        scope_id: str | None = None
        if raw_scope_id is not None:
            if not isinstance(raw_scope_id, str) or not raw_scope_id.strip():
                raise AppError("scopeId 必须为非空字符串", "INVALID_ARGUMENT")
            scope_id = raw_scope_id.strip()
        raw_write_targets = item.get("writeTargets")
        write_targets: list[str] = []
        if raw_write_targets is not None:
            if not isinstance(raw_write_targets, list) or len(raw_write_targets) > 20 or not all(isinstance(t, str) and t.strip() for t in raw_write_targets):
                raise AppError("writeTargets 必须为最多 20 个非空目标字符串的数组", "INVALID_ARGUMENT")
            write_targets = list(dict.fromkeys(t.strip() for t in raw_write_targets))
        raw_lifecycle = str(item.get("lifecycle") or "ephemeral").strip().lower()
        if raw_lifecycle not in ("ephemeral", "run_scoped"):
            raise AppError("lifecycle 仅支持 ephemeral 或 run_scoped", "INVALID_ARGUMENT")
        if explore_mode:
            raw_lifecycle = "ephemeral"
        raw_effort = str(item.get("reasoningEffort") or "inherit").strip().lower()
        if raw_effort not in VALID_REASONING_EFFORTS:
            raise AppError(f"不支持的 reasoningEffort：{raw_effort}", "INVALID_ARGUMENT")
        raw_resume_id = item.get("resumeWorkerId")
        resume_worker_id = str(raw_resume_id).strip() if isinstance(raw_resume_id, str) and raw_resume_id.strip() else None
        if resume_worker_id:
            raw_lifecycle = "run_scoped"
        result_schema = item.get("resultSchema")
        if result_schema is not None:
            _validate_result_schema_definition(result_schema)
        tasks.append({
            "id": item["id"].strip(),
            "prompt": item["prompt"].strip(),
            "role": str(item.get("role") or "").strip(),
            "modelId": str(item.get("modelId") or "").strip(),
            "skillRefs": skill_refs,
            "exploreSkillIds": item.get("exploreSkillIds", []) if explore_mode else [],
            "exploreResourceRefs": item.get("exploreResourceRefs", []) if explore_mode else [],
            "imageRefs": image_refs,
            "_hasImageRefs": raw_images is not None,
            "contextRefs": context_refs,
            "allowedTools": allowed_tools,
            "scopeId": scope_id,
            "writeTargets": write_targets,
            "lifecycle": raw_lifecycle,
            "reasoningEffort": raw_effort,
            "_hasReasoningEffort": item.get("reasoningEffort") is not None,
            "resumeWorkerId": resume_worker_id,
            "resultSchema": copy.deepcopy(result_schema) if isinstance(result_schema, dict) else None,
            "_hasResultSchema": "resultSchema" in item and item.get("resultSchema") is not None,
        })
    if len({item["id"] for item in tasks}) != len(tasks):
        raise AppError("子任务 id 不得重复", "INVALID_ARGUMENT")
    raw_concurrency = args.get("maxConcurrency", DEFAULT_WORKER_CONCURRENCY)
    if type(raw_concurrency) is not int or raw_concurrency < 1:
        raise AppError("maxConcurrency 必须为正整数", "INVALID_ARGUMENT")
    max_concurrency = min(raw_concurrency, MAX_WORKER_CONCURRENCY)
    system_hint = args.get("systemHint")
    if system_hint is not None and not isinstance(system_hint, str):
        raise AppError("systemHint 必须为字符串", "INVALID_ARGUMENT")

    parent_rt = parent_context.runtime
    tracker = ensure_parallel_tracker(parent_rt)
    parent_settings = copy.deepcopy(getattr(getattr(parent_rt, "config", None), "settings", None) or {})
    # Pre-dispatch validation of skillRefs and imageRefs before spawning any worker tasks.
    enabled_parent_skills = [
        s for s in (parent_settings.get("skills") or [])
        if isinstance(s, dict) and s.get("enabled") and s.get("directory")
    ]
    if explore_mode:
        initial_scope = skill_scope(parent_rt, parent_settings)

        def authorized_skills():
            current = skill_scope(parent_rt, parent_rt.config.settings)
            return {sid: current[sid] for sid in initial_scope
                    if sid in current and current[sid]["directory"] == initial_scope[sid]["directory"]}

        for item in tasks:
            if any(ref not in initial_scope for ref in item["exploreSkillIds"]):
                raise AppError("Reference unavailable", "EXPLORE_PERMISSION")

    parent_media_preflight = ensure_media_buffer(parent_rt)
    for item in tasks:
        if item.get("skillRefs") is not None:
            for ref in item["skillRefs"]:
                if not any(ref in (s.get("id"), s.get("name")) for s in enabled_parent_skills):
                    raise AppError(f"子任务 {item['id']} 无权访问未启用或不存在的技能：{ref}", "SKILL_NOT_ALLOWED")
        if item.get("imageRefs"):
            for img_ref in item["imageRefs"]:
                parent_media_preflight._resolve_source_entry(img_ref)
    limits = dict(parent_settings.get("executionLimits") or {})
    configured_parent_req_limit = int(limits.get("maxModelRequests") or 0)
    default_worker_req_cap = EPHEMERAL_WORKER_MAX_REQUESTS if explore_mode else RUN_SCOPED_WORKER_MAX_REQUESTS
    limits["maxModelRequests"] = (
        min(configured_parent_req_limit, default_worker_req_cap)
        if configured_parent_req_limit > 0
        else default_worker_req_cap
    )
    parent_ledger = getattr(parent_rt, "execution", None)
    parent_remaining_reqs: int | None = None
    if parent_ledger is not None:
        parent_max_reqs = (
            parent_ledger.effective_max_requests()
            if hasattr(parent_ledger, "effective_max_requests")
            else int(getattr(parent_ledger, "limits", {}).get("maxModelRequests") or 0)
        )
        parent_used_reqs = (
            parent_ledger.total_model_requests()
            if hasattr(parent_ledger, "total_model_requests")
            else int((parent_context.run.get("metrics") or {}).get("modelRequests") or 0)
        )
        parent_remaining_reqs = max(0, parent_max_reqs - parent_used_reqs) if parent_max_reqs > 0 else None
        if parent_ledger.watermark_notified or (parent_remaining_reqs is not None and parent_remaining_reqs <= 2):
            raise AppError("当前主任务已进入收尾阶段或剩余请求轮数不足（需预留收尾额度），请直接基于现有数据收敛总结，不要再派生并发子任务。", "BUDGET_LOW")
    explicit_parent_ms = int(getattr(parent_ledger, "limits", {}).get("maxActiveMs") or 0) if parent_ledger is not None else 0
    configured_worker_ms = int(limits.get("maxActiveMs") or 0)
    if explicit_parent_ms > 0:
        parent_remaining = int(explicit_parent_ms - parent_ledger.active_ms())
        if parent_remaining < (1000 if explore_mode else 60_000):
            raise AppError(f"当前主任务剩余时间预算不足（约 {max(0, parent_remaining) // 1000} 秒），请直接基于现有数据收敛总结。", "BUDGET_LOW")
        limits["maxActiveMs"] = min(configured_worker_ms, parent_remaining) if configured_worker_ms > 0 else parent_remaining
    else:
        limits["maxActiveMs"] = configured_worker_ms if configured_worker_ms > 0 else 0
    if explore_mode:
        worker_avail = (
            max(0, parent_remaining_reqs - MAIN_RESERVED_MODEL_REQUESTS)
            if parent_remaining_reqs is not None
            else 4
        )
        limits["maxModelRequests"] = min(
            4,
            limits["maxModelRequests"],
            worker_avail,
        )
        limits["maxActiveMs"] = min(45000, limits["maxActiveMs"] or 45000)
    parent_settings["executionLimits"] = limits

    parent_checkpoint = getattr(parent_rt, "checkpoint", None)
    last_sync_at = 0.0

    async def sync_parent(force: bool = False) -> None:
        nonlocal last_sync_at
        if not callable(parent_checkpoint):
            return
        now_mono = time.monotonic()
        if not force and (now_mono - last_sync_at) < 0.4:
            return
        last_sync_at = now_mono
        await parent_checkpoint()

    worker_entries = [
        {
            "id": item["id"],
            "role": item["role"],
            "prompt": item["prompt"],
            "model": parent_context.model.get("model", ""),
            "status": "queued",
            "activity": "等待调度",
            "startedAt": None,
            "finishedAt": None,
            "durationMs": None,
            "recentActivity": [],
            "error": "",
            "outputPreview": "",
        }
        for item in tasks
    ]
    entry_by_id = {entry["id"]: entry for entry in worker_entries}
    parent_context.run["workers"] = worker_entries
    semaphore = asyncio.Semaphore(max_concurrency)
    defer_quota_check = bool(args.get("_deferQuotaCheck"))
    quota_verified = not defer_quota_check
    quota_lock = asyncio.Lock()

    async def ensure_parallel_quota_before_exec() -> None:
        nonlocal quota_verified
        if quota_verified or explore_mode or parent_ledger is None or not hasattr(parent_ledger, "check_parallel_quota"):
            return
        async with quota_lock:
            if quota_verified:
                return
            quota_error = parent_ledger.check_parallel_quota()
            if quota_error:
                raise AppError(quota_error, "QUOTA_EXCEEDED")
            quota_verified = True

    def cancel_entry(entry):
        if entry["status"] not in {"queued", "running"}:
            return
        entry.update(status="cancelled", activity="已取消", error="任务已取消", finishedAt=now())
        entry["durationMs"] = max(0, entry["finishedAt"] - entry["startedAt"]) if entry["startedAt"] is not None else 0

    async def run_one(item: dict) -> dict:
        entry = entry_by_id[item["id"]]
        try:
            sources = []
            result = await run_started(item, sources)
            if explore_mode:
                response = await handoff(result, sources, parent_context, entry)
                entry["exploreStatus"] = response["status"]
                entry["outputPreview"] = " ".join(response["findings"])[:160]
                return response
            return result
        except asyncio.CancelledError:
            cancel_entry(entry)
            raise
        except Exception as error:
            if isinstance(error, AppError) and error.code == "QUOTA_EXCEEDED":
                raise
            detail = str(error).strip()
            msg = detail if isinstance(error, AppError) else (f"{type(error).__name__}: {detail}"[:200] if detail else type(error).__name__)
            if entry["status"] in {"queued", "running"}:
                entry.update(status="failed", activity="失败", error=msg, finishedAt=now())
                entry["durationMs"] = max(0, entry["finishedAt"] - entry["startedAt"]) if entry["startedAt"] is not None else 0
            await sync_parent(force=True)
            if explore_mode and isinstance(error, AppError) and error.code == "EXPLORE_EMPTY":
                response = await handoff({"id": item["id"], "error": error.code}, sources, parent_context, entry)
                entry["exploreStatus"] = response["status"]
                return response
            if isinstance(error, AppError) and error.code == "SKILL_CAPACITY_EXCEEDED":
                return {
                    "id": item["id"],
                    "ok": False,
                    "status": "failed",
                    "error": msg,
                    "unresolved": [msg],
                    "stopReason": "capacity_exceeded",
                }
            return {"id": item["id"], "ok": False, "error": msg}

    async def run_started(item: dict, sources) -> dict:
        entry = entry_by_id[item["id"]]
        async with semaphore:
            started_mono = time.monotonic()
            entry["status"] = "running"
            entry["activity"] = "执行中"
            entry["startedAt"] = now()
            await sync_parent(force=True)

            lifecycle = item.get("lifecycle") or "ephemeral"
            trusted_parent_refs = collect_trusted_parent_refs(parent_context.run, parent_context.chat)
            if explore_mode:
                requested_refs = set(item.get("exploreResourceRefs") or ())
                authorized_refs_set = requested_refs & trusted_parent_refs
                context_refs = tuple(sorted(authorized_refs_set))
            else:
                requested_refs = set(item.get("contextRefs") or ())
                unauthorized_refs = requested_refs - trusted_parent_refs
                if unauthorized_refs:
                    raise AppError(
                        f"子任务 {item['id']} 请求了未授权或不存在的资源引用：{', '.join(sorted(unauthorized_refs)[:6])}",
                        "RESOURCE_ACCESS_DENIED",
                    )
                authorized_refs_set = requested_refs & trusted_parent_refs
                context_refs = tuple(r for r in (item.get("contextRefs") or ()) if r in authorized_refs_set)
            raw_allowed = item.get("allowedTools")
            worker_allowed = (
                frozenset(str(t).strip() for t in raw_allowed if isinstance(t, str) and t.strip())
                if isinstance(raw_allowed, list)
                else None
            )
            resume_id = item.get("resumeWorkerId")
            pool = get_worker_pool(parent_rt)
            resumed_worker: ScopedWorker | None = None
            resume_change_note = ""
            recreated_budget_spent = 0
            effective_system_hint = system_hint.strip() if isinstance(system_hint, str) else ""
            current_confirmed_constraints = normalize_confirmed_constraints(parent_context.run)

            if resume_id and not explore_mode:
                existing = pool.get(resume_id)
                if existing is None:
                    raise AppError(f"指定的 Worker 不存在或已被回收：{resume_id}", "WORKER_NOT_FOUND")
                if existing.active_lock.locked():
                    raise AppError(f"同一 Worker 禁止并发恢复执行：{resume_id}", "WORKER_BUSY")
                await existing.active_lock.acquire()
                try:
                    # Inherit omitted optional execution parameters from the suspended worker's effective config.
                    eff_role = item["role"] or existing.spec.role
                    eff_system_hint = system_hint.strip() if isinstance(system_hint, str) else existing.spec.system_hint
                    eff_model_id = item["modelId"] or existing.spec.model_id
                    eff_reasoning_effort = item["reasoningEffort"] if item.get("_hasReasoningEffort") else existing.spec.reasoning_effort
                    eff_result_schema = item["resultSchema"] if item.get("_hasResultSchema") else copy.deepcopy(existing.spec.result_schema)
                    eff_skill_refs = (
                        tuple(item["skillRefs"])
                        if item.get("skillRefs") is not None
                        else existing.spec.skill_refs
                    )
                    eff_image_refs = (
                        tuple(item["imageRefs"])
                        if item.get("_hasImageRefs")
                        else existing.spec.image_refs
                    )
                    eff_allowed_tools = (
                        worker_allowed
                        if worker_allowed is not None
                        else (frozenset(existing.spec.allowed_tools) if existing.spec.allowed_tools is not None else None)
                    )
                    live_make_tools = getattr(parent_rt, "make_tools", None)
                    probe_available = (
                        live_make_tools(existing.context.run, SimpleNamespace(
                            context=None,
                            checkpoint=_noop_async,
                            execution=existing.ledger,
                            permission=_noop_async,
                            runtime=parent_rt,
                            allowed_skills=existing.authorized_skills,
                            authorization_lock=getattr(parent_rt, "authorization_lock", asyncio.Lock()),
                        ))
                        if callable(live_make_tools) and existing.context is not None
                        else parent_context.tools
                    )
                    live_settings = getattr(getattr(parent_rt, "config", None), "settings", None) or {}
                    existing_write_grant = (
                        existing.context.run.get("_workerWriteGrant")
                        if existing.context is not None and isinstance(existing.context.run, dict)
                        else None
                    )
                    has_write_capability = bool(isinstance(existing_write_grant, dict) and existing_write_grant.get("allowedTools"))
                    write_revoked_or_disabled = False
                    if has_write_capability:
                        g_scope = str(existing_write_grant.get("scopeId") or "")
                        g_targets = {
                            str(t).strip()
                            for t in (existing_write_grant.get("allowedTargets") or ())
                            if isinstance(t, str) and t.strip()
                        }
                        live_parent_targets = get_active_scope_targets(parent_context.run)
                        live_parent_mode = str(parent_context.run.get("mode") or "").strip().lower()
                        if (
                            not is_worker_write_enabled(live_settings)
                            or live_parent_mode in {"ask", "plan"}
                            or is_worker_write_scope_revoked(parent_context.run, g_scope)
                            or not live_parent_targets
                            or not g_targets
                            or not (g_targets <= live_parent_targets)
                        ):
                            write_revoked_or_disabled = True
                    probe_reg = build_worker_registry(
                        probe_available,
                        registry_cls=registry_cls,
                        allowed_tools=eff_allowed_tools,
                        allow_write=has_write_capability and not write_revoked_or_disabled,
                        write_grant=existing_write_grant if (has_write_capability and not write_revoked_or_disabled) else None,
                        parent_run=parent_context.run,
                    )
                    current_allowed_names = frozenset(probe_reg.entries.keys())
                    current_enabled_skills = {
                        str(s["id"])
                        for s in live_settings.get("skills", [])
                        if isinstance(s, dict) and s.get("enabled") and s.get("directory") and s.get("id")
                    }
                    eligible, err_reason, shrank = existing.check_resume_eligibility(
                        parent_run=parent_context.run,
                        current_allowed_tools=current_allowed_names,
                        current_skills=current_enabled_skills,
                        chat_id=str(parent_context.chat.get("id") or ""),
                        current_trusted_refs=trusted_parent_refs,
                    )
                    if write_revoked_or_disabled:
                        shrank = True
                    if not eligible:
                        raise AppError(err_reason, "WORKER_RESUME_DENIED")
                    merged_refs = tuple(
                        r for r in dict.fromkeys([*existing.spec.context_refs, *context_refs])
                        if r in trusted_parent_refs
                    )
                    current_versions = collect_resource_versions(parent_context.run, merged_refs)
                    current_skill_versions = collect_skill_versions(
                        live_settings,
                        eff_skill_refs if eff_skill_refs is not None else existing.authorized_skills,
                    )
                    current_image_versions = collect_image_versions(parent_rt, eff_image_refs)
                    if not shrank:
                        changed, change_reason, must_recreate = existing.detect_effective_changes(
                            new_objective=item["prompt"],
                            new_context_refs=context_refs,
                            current_versions=current_versions,
                            new_result_schema=eff_result_schema,
                            new_role=eff_role,
                            new_system_hint=eff_system_hint,
                            new_reasoning_effort=eff_reasoning_effort,
                            new_model_id=eff_model_id,
                            new_confirmed_constraints=current_confirmed_constraints,
                            new_skill_refs=eff_skill_refs,
                            current_skill_versions=current_skill_versions,
                            new_image_refs=eff_image_refs,
                            current_image_versions=current_image_versions,
                        )
                        if not changed and existing.last_receipt is not None and not has_write_capability:
                            schema_valid = True
                            if eff_result_schema is not None:
                                if existing.last_receipt.structured is None:
                                    schema_valid = False
                                else:
                                    schema_valid = _validate_json_schema(existing.last_receipt.structured, eff_result_schema) is None
                            if schema_valid:
                                cached_receipt = copy.deepcopy(existing.last_receipt)
                                cached_receipt.cached = True
                                existing.last_used_at = time.monotonic()
                                entry["finishedAt"] = now()
                                entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                                entry["status"] = "succeeded" if cached_receipt.status == "completed" else "failed"
                                entry["activity"] = "复用已有回执"
                                entry["outputPreview"] = " ".join((cached_receipt.summary or cached_receipt.output).split())[:160]
                                await sync_parent(force=True)
                                existing.active_lock.release()
                                return cached_receipt.to_compat_dict(item["id"])
                            must_recreate = True
                        if not must_recreate:
                            resumed_worker = existing
                            resume_change_note = change_reason
                            effective_system_hint = eff_system_hint
                            item["role"] = eff_role
                            item["modelId"] = eff_model_id
                            item["reasoningEffort"] = eff_reasoning_effort
                            item["resultSchema"] = eff_result_schema
                            item["skillRefs"] = list(eff_skill_refs) if eff_skill_refs is not None else None
                            item["imageRefs"] = list(eff_image_refs)
                            worker_allowed = eff_allowed_tools
                        else:
                            shrank = True
                    if shrank:
                        recreated_budget_spent = existing.prior_budget_spent + int(
                            (existing.ledger.run.get("metrics") or {}).get("modelRequests") or 0
                        )
                        # Carry over inherited valid params and still-authorized refs when recreating.
                        effective_system_hint = eff_system_hint
                        item["role"] = eff_role
                        item["modelId"] = eff_model_id
                        item["reasoningEffort"] = eff_reasoning_effort
                        item["resultSchema"] = eff_result_schema
                        item["skillRefs"] = list(eff_skill_refs) if eff_skill_refs is not None else None
                        item["imageRefs"] = list(eff_image_refs)
                        worker_allowed = eff_allowed_tools
                        authorized_refs_set = set(merged_refs)
                        context_refs = merged_refs
                        existing.release()
                        pool.pop(resume_id, None)
                        existing.active_lock.release()
                except BaseException:
                    if existing.active_lock.locked():
                        existing.active_lock.release()
                    raise

            # Cache miss or new worker: verify parallel dispatch quota BEFORE executing any model calls.
            await ensure_parallel_quota_before_exec()

            if resumed_worker is not None:
                worker_obj = resumed_worker
                worker_id = worker_obj.worker_id
                worker_ctx = worker_obj.context
                worker_run = worker_ctx.run
                worker_chat = worker_ctx.chat
                worker_ledger = worker_obj.ledger
                worker_model = worker_ctx.model
                worker_key = worker_ctx.key
                worker_own_refs = worker_obj.own_refs
                model_error = None
                prev_metrics_snapshot = dict(worker_run.get("metrics") or {})
                merged_refs = tuple(r for r in dict.fromkeys([*worker_obj.spec.context_refs, *context_refs]) if r in trusted_parent_refs)
                worker_run["_authorizedRefs"] = sorted(merged_refs)
                worker_obj.spec = WorkerSpec(
                    objective=item["prompt"],
                    context_refs=merged_refs,
                    allowed_tools=worker_obj.spec.allowed_tools,
                    lifecycle="run_scoped",
                    reasoning_effort=item.get("reasoningEffort") or worker_obj.spec.reasoning_effort,
                    result_schema=item.get("resultSchema") if item.get("resultSchema") is not None else worker_obj.spec.result_schema,
                    scope_id=worker_obj.spec.scope_id,
                    role=item.get("role") or worker_obj.spec.role,
                    system_hint=effective_system_hint,
                    model_id=item.get("modelId") or worker_obj.spec.model_id,
                    skill_refs=tuple(item["skillRefs"]) if item.get("skillRefs") is not None else worker_obj.spec.skill_refs,
                    image_refs=tuple(item.get("imageRefs") or ()),
                    confirmed_constraints=current_confirmed_constraints,
                )
                worker_obj.resource_versions = collect_resource_versions(parent_context.run, merged_refs)
                worker_obj.status = "running"
                worker_run["status"] = "running"
                worker_run.pop("settled", None)
                worker_run.pop("executionOutcome", None)
                worker_run.pop("outcomeReason", None)
                if parent_ledger is not None and explicit_parent_ms > 0:
                    remaining_after_queue = int(explicit_parent_ms - parent_ledger.active_ms())
                    if remaining_after_queue <= 0:
                        worker_obj.active_lock.release()
                        raise BudgetExceeded("Parent deadline")
                    cur_worker_ms = int(worker_ledger.limits.get("maxActiveMs") or 0)
                    worker_ledger.limits["maxActiveMs"] = (
                        min(remaining_after_queue, cur_worker_ms) if cur_worker_ms > 0 else remaining_after_queue
                    )
                make_tools_fn = getattr(parent_rt, "make_tools", None)
                live_session = SimpleNamespace(
                    context=worker_ctx,
                    checkpoint=worker_ctx.runtime.checkpoint,
                    execution=worker_ledger,
                    permission=_noop_async,
                    plan_event=None,
                    plan_decision=None,
                    runtime=parent_rt,
                    media=worker_ctx.runtime.media,
                    image_store=worker_ctx.runtime.image_store,
                    allowed_skills=worker_obj.authorized_skills,
                    authorization_lock=getattr(parent_rt, "authorization_lock", asyncio.Lock()),
                )
                available = make_tools_fn(worker_run, live_session) if callable(make_tools_fn) else parent_context.tools
                resumed_write_grant = worker_run.get("_workerWriteGrant") if isinstance(worker_run.get("_workerWriteGrant"), dict) else None
                resumed_parent_targets = get_active_scope_targets(parent_context.run)
                resumed_grant_targets = (
                    {
                        str(t).strip()
                        for t in (resumed_write_grant.get("allowedTargets") or ())
                        if isinstance(t, str) and t.strip()
                    }
                    if isinstance(resumed_write_grant, dict)
                    else set()
                )
                resumed_allow_write = bool(
                    resumed_write_grant
                    and str(parent_context.run.get("mode") or "").strip().lower() not in {"ask", "plan"}
                    and is_worker_write_enabled(getattr(getattr(parent_rt, "config", None), "settings", None))
                    and not is_worker_write_scope_revoked(parent_context.run, resumed_write_grant.get("scopeId"))
                    and bool(resumed_parent_targets)
                    and bool(resumed_grant_targets)
                    and (resumed_grant_targets <= resumed_parent_targets)
                )
                if not resumed_allow_write:
                    worker_run.pop("_workerWriteGrant", None)
                worker_ctx.tools = build_worker_registry(
                    available,
                    registry_cls=registry_cls,
                    allowed_tools=worker_allowed if worker_allowed is not None else worker_obj.spec.allowed_tools,
                    authorized_refs=set(merged_refs),
                    own_refs=worker_own_refs,
                    allow_write=resumed_allow_write,
                    write_grant=resumed_write_grant if resumed_allow_write else None,
                    parent_run=parent_context.run,
                )
                resume_tail = f"[恢复执行变更说明] {resume_change_note}\n\n{item['prompt']}" if resume_change_note else item["prompt"]
                worker_chat["messages"].append({"role": "user", "content": resume_tail})
                worker_ctx.user_text = resume_tail
                request_phase = ("", "")
                phase_labels = {"thinking": "思考中", "generating": "生成回复", "tool_calls": "准备工具调用"}

                def update_worker_activity() -> bool:
                    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                    return False

            else:
                worker_id = f"worker_{uuid.uuid4().hex[:10]}"
                worker_own_refs: list[str] = []
                prev_metrics_snapshot = {}
                content_parts = []
                if effective_system_hint:
                    content_parts.append(effective_system_hint)
                worker_settings = copy.deepcopy(parent_settings)
                local_limits = dict(worker_settings.get("executionLimits") or {})
                if explore_mode or lifecycle != "run_scoped":
                    local_cap = EPHEMERAL_WORKER_MAX_REQUESTS
                else:
                    local_cap = RUN_SCOPED_WORKER_MAX_REQUESTS
                if configured_parent_req_limit > 0:
                    local_cap = min(configured_parent_req_limit, local_cap)
                if recreated_budget_spent > 0:
                    remaining_cap = local_cap - recreated_budget_spent
                    if remaining_cap <= 0:
                        raise BudgetExceeded("重建子任务时历史预算已耗尽，禁止通过重建重置预算")
                    local_cap = remaining_cap
                local_limits["maxModelRequests"] = local_cap
                worker_settings["executionLimits"] = local_limits

                worker_allowed_skills: set[str] | None = None
                if item.get("skillRefs") is not None:
                    from .reference_router import can_load_skill_file_inline

                    enabled_skills = [
                        s for s in (parent_settings.get("skills") or [])
                        if isinstance(s, dict) and s.get("enabled") and s.get("directory")
                    ]
                    resolved_skills = []
                    skill_blocks = []
                    accumulated_skill_chars = 0
                    worker_model_cfg = dict(parent_context.model)
                    req_mid = item.get("modelId") or ""
                    if req_mid and req_mid != worker_model_cfg.get("id"):
                        matched_m = next(
                            (m for m in (parent_settings.get("models") or []) if isinstance(m, dict) and m.get("id") == req_mid),
                            None,
                        )
                        if matched_m:
                            worker_model_cfg = dict(matched_m)
                    probe_ctx = SimpleNamespace(
                        model=worker_model_cfg,
                        chat={"messages": [{"role": "user", "content": item["prompt"]}]},
                        runtime=None,
                    )
                    for ref in item["skillRefs"]:
                        matched = next(
                            (s for s in enabled_skills if ref in (s.get("id"), s.get("name"))),
                            None,
                        )
                        if not matched:
                            raise AppError(f"子任务无权访问未启用或不存在的技能：{ref}", "SKILL_NOT_ALLOWED")
                        resolved_skills.append(matched)
                        try:
                            skill_doc = await asyncio.to_thread(read_skill, matched["directory"], "SKILL.md")
                        except Exception as read_err:
                            raise AppError(
                                f"子任务读取技能 {matched.get('id') or ref} 失败：{read_err}",
                                "SKILL_READ_FAILED",
                            ) from read_err
                        fits, avail_chars, _reason = can_load_skill_file_inline(
                            {},
                            accumulated_skill_chars + len(skill_doc),
                            context=probe_ctx,
                            is_worker=True,
                        )
                        if not fits:
                            raise AppError(
                                f"Worker 上下文容量不足，无法完整承载技能 {matched.get('id') or ref}（需 {accumulated_skill_chars + len(skill_doc)} 字符，可用 {avail_chars} 字符）；禁止截断或递归委派。",
                                "SKILL_CAPACITY_EXCEEDED",
                            )
                        accumulated_skill_chars += len(skill_doc)
                        skill_blocks.append(f"[已授权技能 {matched.get('id')}]\n{skill_doc}")
                    worker_settings["skills"] = resolved_skills
                    worker_allowed_skills = {str(s["id"]) for s in resolved_skills if s.get("id")}
                    if skill_blocks:
                        content_parts.append("\n\n".join(skill_blocks))
                content_parts.append(item["prompt"])
                if item.get("resultSchema") is not None:
                    schema_text = json.dumps(item["resultSchema"], ensure_ascii=False)
                    content_parts.append(
                        f"[结构化输出契约] 最终回复必须输出严格符合以下 JSON Schema 的合法 JSON（可置于 ```json 代码块中）：\n{schema_text}"
                    )
                content = "\n\n".join(content_parts)
                worker_media = RunMediaBuffer()
                if item.get("imageRefs"):
                    parent_media = ensure_media_buffer(parent_rt)
                    snapshot = parent_media.export_image_refs(item["imageRefs"])
                    worker_media.import_image_refs(snapshot)
                worker_chat = {
                    "id": f"{parent_context.chat.get('id', 'chat')}:worker:{item['id']}",
                    "messages": [{"role": "user", "content": content}],
                    "traces": [],
                    "context": {"tokens": 0, "limit": (parent_context.chat.get("context") or {}).get("limit", 128000)},
                }
                worker_run = {
                    "runId": f"{parent_context.run.get('runId', 'run')}:worker:{item['id']}",
                    "parentRunId": parent_context.run.get("runId", ""),
                    "workerId": worker_id,
                    "workerLifecycle": lifecycle,
                    "chatId": str(parent_context.chat.get("id") or ""),
                    "_ownResultRefs": worker_own_refs,
                    "_authorizedRefs": sorted(authorized_refs_set),
                    "tabId": parent_context.run.get("tabId", ""),
                    "profileId": parent_context.run.get("profileId", ""),
                    **({"workspaceId": parent_context.run["workspaceId"]} if parent_context.run.get("workspaceId") else {}),
                    **({"workspacePath": parent_context.run["workspacePath"]} if parent_context.run.get("workspacePath") else {}),
                    **({"deliverables": copy.deepcopy(parent_context.run["deliverables"])} if "deliverables" in parent_context.run else {}),
                    "confirmedConstraints": copy.deepcopy(parent_context.run.get("confirmedConstraints") or []),
                    "kind": "chat",
                    "mode": "ask",
                    "parentMode": parent_context.run.get("mode", "craft"),
                    "status": "running",
                    "taskState": empty_notes(),
                }

                request_phase = ("", "")
                phase_labels = {"thinking": "思考中", "generating": "生成回复", "tool_calls": "准备工具调用"}

                def update_worker_activity() -> bool:
                    positions = {
                        call["id"]: index
                        for index, message in enumerate(worker_chat["messages"])
                        for call in message.get("tool_calls") or []
                    }
                    records = [
                        (request, "model", request.get("messageIndex", 0))
                        for request in worker_run.get("modelRequests", [])
                    ]
                    records.extend(
                        (trace, "tool", positions.get(trace["id"], len(worker_chat["messages"])))
                        for trace in worker_chat["traces"]
                        if trace.get("source") != "system_preload"
                    )
                    records.sort(
                        key=lambda rec: (
                            rec[0].get("startedAt") or rec[0].get("endedAt") or 0,
                            rec[2],
                            rec[1] == "tool",
                        )
                    )
                    activity = []
                    for record, kind, _ in records[-5:]:
                        status = record.get("invocationStatus") or ("running" if record.get("status") == "执行中" else "cancelled")
                        if kind == "tool":
                            label = record["name"]
                        elif status == "running":
                            label = phase_labels.get(request_phase[1], "等待模型响应") if request_phase[0] == record["id"] else "等待模型响应"
                        else:
                            label = "模型请求"
                        activity.append(
                            {
                                "id": record["id"],
                                "kind": kind,
                                "label": label,
                                "status": status,
                                "durationMs": record.get("durationMs"),
                            }
                        )
                    current = [act for act in activity if act["status"] == "running"]
                    running = next((act for act in reversed(current) if act["kind"] == "tool"), current[-1] if current else None)
                    next_activity = "执行中"
                    if running:
                        next_activity = f"调用工具: {running['label']}" if running["kind"] == "tool" else running["label"]
                    changed = activity != entry["recentActivity"] or next_activity != entry["activity"]
                    entry["recentActivity"] = activity
                    entry["activity"] = next_activity
                    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                    return changed

                async def worker_checkpoint() -> None:
                    await sync_parent(force=update_worker_activity())

                async def worker_event(event_name: str, **payload: Any) -> None:
                    nonlocal request_phase
                    if event_name == "delta" and payload.get("phase") in phase_labels:
                        next_phase = (payload.get("modelRequestId"), payload["phase"])
                        if request_phase != next_phase:
                            request_phase = next_phase
                            await worker_checkpoint()

                shared_write_lock = _ensure_parent_write_lock(parent_rt)
                worker_rt = SimpleNamespace(
                    config=SimpleNamespace(settings=worker_settings),
                    model=parent_rt.model,
                    checkpoint=worker_checkpoint,
                    event=worker_event,
                    host=getattr(parent_rt, "host", None),
                    media=worker_media,
                    image_store=worker_media.image_store,
                    write_lock=shared_write_lock,
                    parent_run=parent_context.run,
                    parent_runtime=parent_rt,
                )
                worker_model = dict(parent_context.model)
                worker_key = parent_context.key
                req_model_id = item.get("modelId") or ""
                model_error = None
                if req_model_id and req_model_id != worker_model.get("id"):
                    matched_model = next(
                        (m for m in (parent_settings.get("models") or []) if isinstance(m, dict) and m.get("id") == req_model_id),
                        None,
                    )
                    worker_key = ""
                    if not matched_model:
                        model_error = AppError("子任务指定的模型不存在", "WORKER_MODEL_NOT_FOUND")
                    else:
                        worker_model = dict(matched_model)
                        entry["model"] = worker_model.get("model", "")
                        try:
                            worker_key = await parent_rt.config.secret("model:" + req_model_id, allow_shared_model_key=False)
                            if not isinstance(worker_key, str):
                                raise ValueError("Invalid credential")
                        except Exception:
                            model_error = AppError("无法读取子任务模型凭据", "WORKER_CREDENTIAL_UNAVAILABLE")
                resolve_worker_reasoning_effort(worker_model, item.get("reasoningEffort"), explore_mode=explore_mode)
                configure(worker_model, explore_mode, entry)
                if explore_mode:
                    worker_run["exploration"] = True
                    scope = authorized_skills()
                    worker_allowed_skills = set(item["exploreSkillIds"])
                    if not worker_allowed_skills <= scope.keys():
                        raise AppError("Reference unavailable", "EXPLORE_PERMISSION")
                    worker_settings["skills"] = [dict(skill_summary(scope[ref]), enabled=True) for ref in item["exploreSkillIds"]]
                worker_ledger = ExecutionLedger(
                    worker_run,
                    worker_settings,
                    waiting_source=parent_ledger.waiting_ms if parent_ledger else None,
                    parent_ledger=parent_ledger,
                )
                if parent_ledger is not None and explicit_parent_ms > 0:
                    remaining_after_queue = int(explicit_parent_ms - parent_ledger.active_ms())
                    if remaining_after_queue <= 0:
                        raise BudgetExceeded("Parent deadline")
                    cur_worker_ms = int(worker_ledger.limits.get("maxActiveMs") or 0)
                    worker_ledger.limits["maxActiveMs"] = (
                        min(remaining_after_queue, cur_worker_ms) if cur_worker_ms > 0 else remaining_after_queue
                    )
                make_tools_fn = getattr(parent_rt, "make_tools", None)
                worker_session = SimpleNamespace(
                    context=None,
                    checkpoint=worker_checkpoint,
                    execution=worker_ledger,
                    permission=_noop_async,
                    plan_event=None,
                    plan_decision=None,
                    runtime=parent_rt,
                    media=worker_media,
                    image_store=worker_media.image_store,
                    allowed_skills=worker_allowed_skills,
                    authorization_lock=getattr(parent_rt, "authorization_lock", asyncio.Lock()),
                )
                if explore_mode:
                    worker_session.explore_catalog = authorized_skills
                if explore_mode and parent_ledger and explicit_parent_ms > 0:
                    remaining = int(explicit_parent_ms - parent_ledger.active_ms())
                    if remaining <= 0:
                        raise BudgetExceeded("Parent deadline")
                    worker_ledger.limits["maxActiveMs"] = min(remaining, limits["maxActiveMs"])
                available = make_tools_fn(worker_run, worker_session) if callable(make_tools_fn) else parent_context.tools
                worker_write_grant = _build_worker_write_grant(
                    parent_context=parent_context,
                    parent_settings=parent_settings,
                    available_registry=available,
                    explore_mode=explore_mode,
                    scope_id=item.get("scopeId"),
                    requested_allowed_tools=worker_allowed,
                    requested_write_targets=tuple(item.get("writeTargets") or ()),
                )
                if worker_write_grant is not None:
                    worker_run["_workerWriteGrant"] = worker_write_grant
                    worker_run["mode"] = "craft"
                if explore_mode:
                    worker_registry = guard_reads(
                        available,
                        sources,
                        session=worker_session,
                        run=worker_run,
                        authorized_refs=set(authorized_refs_set),
                        own_refs=worker_own_refs,
                    )
                else:
                    worker_registry = build_worker_registry(
                        available,
                        registry_cls=registry_cls,
                        allowed_tools=worker_allowed,
                        authorized_refs=set(authorized_refs_set),
                        own_refs=worker_own_refs,
                        allow_write=worker_write_grant is not None,
                        write_grant=worker_write_grant,
                        parent_run=parent_context.run,
                    )
                worker_ctx = context_cls(
                    worker_run,
                    worker_chat,
                    worker_model,
                    worker_key,
                    worker_registry,
                    worker_rt,
                    skill=None,
                    user_text=content,
                )
                worker_session.context = worker_ctx
                worker_ctx.runtime = SimpleNamespace(**vars(worker_rt), execution=worker_ledger)
                spec = WorkerSpec(
                    objective=item["prompt"],
                    context_refs=context_refs,
                    allowed_tools=tuple(sorted(worker_allowed)) if worker_allowed is not None else None,
                    lifecycle=lifecycle,
                    reasoning_effort=item.get("reasoningEffort") or "inherit",
                    result_schema=item.get("resultSchema"),
                    scope_id=item.get("scopeId") or item["id"],
                    role=item.get("role") or "",
                    system_hint=effective_system_hint,
                    model_id=item.get("modelId") or "",
                    skill_refs=tuple(item["skillRefs"]) if item.get("skillRefs") is not None else None,
                    image_refs=tuple(item.get("imageRefs") or ()),
                    confirmed_constraints=current_confirmed_constraints,
                )
                worker_obj = ScopedWorker(
                    worker_id=worker_id,
                    spec=spec,
                    parent_run_id=str(parent_context.run.get("runId") or ""),
                    profile_id=str(parent_context.run.get("profileId") or ""),
                    workspace_id=str(parent_context.run.get("workspaceId") or ""),
                    chat_id=str(parent_context.chat.get("id") or ""),
                    workspace_path=str(parent_context.run.get("workspacePath") or ""),
                    context=worker_ctx,
                    ledger=worker_ledger,
                    own_refs=worker_own_refs,
                    authorized_skills=worker_allowed_skills,
                    allowed_tool_names=frozenset(worker_registry.entries.keys()),
                    resource_versions=collect_resource_versions(parent_context.run, context_refs),
                    image_versions=collect_image_versions(parent_rt, tuple(item.get("imageRefs") or ())),
                    skill_versions=collect_skill_versions(parent_settings, worker_allowed_skills),
                    prior_budget_spent=recreated_budget_spent,
                )
                worker_obj.status = "running"

            entry["workerId"] = worker_id
            keep_suspended = False
            try:
                if model_error:
                    raise model_error
                if explore_mode:
                    async with asyncio.timeout(worker_ledger.limits["maxActiveMs"] / 1000):
                        await within_budget(executor_cls().execute(worker_ctx), worker_ctx.runtime.execution)
                else:
                    await within_budget(executor_cls().execute(worker_ctx), worker_ctx.runtime.execution)
                update_worker_activity()
                last = next(
                    (m for m in reversed(worker_chat["messages"]) if m.get("role") == "assistant" and m.get("content")),
                    None,
                )
                entry["finishedAt"] = now()
                entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                if worker_run.get("executionOutcome") != "completed" or not last or not str(last["content"]).strip():
                    err = worker_run.get("outcomeReason") or "子任务未产生有效结果"
                    if explore_mode or item.get("resultSchema") is not None:
                        entry["status"] = "failed"
                        entry["activity"] = "结构化输出未完成"
                        entry["error"] = err
                        await sync_parent(force=True)
                        return {"id": item["id"], "workerId": worker_id, "ok": False, "error": err}
                    from .model_service import TOOL_LIMIT_NOTICE

                    raw_last_text = str(last["content"]).strip() if last and last.get("content") else ""
                    if raw_last_text == TOOL_LIMIT_NOTICE:
                        raw_last_text = ""
                    fallback_res = await fallback_incomplete_worker(
                        parent_rt=parent_rt,
                        worker_model=worker_model,
                        api_key=worker_key,
                        worker_chat=worker_chat,
                        item_id=item["id"],
                        entry=entry,
                        started_mono=started_mono,
                        sync_parent=sync_parent,
                        reason=err,
                        activity_on_synth="部分完成(降级收敛)",
                        activity_on_fail="失败",
                        existing_answer=raw_last_text,
                        ledger=worker_ledger,
                        stop_reason=str(worker_run.get("stopReason") or "incomplete"),
                    )
                    fallback_res["workerId"] = worker_id
                    if lifecycle == "run_scoped" and fallback_res.get("partial"):
                        partial_receipt = WorkerReceipt(
                            worker_id=worker_id,
                            status="partial",
                            summary=str(fallback_res.get("output") or fallback_res.get("partialOutput") or "")[:600],
                            output=str(fallback_res.get("output") or ""),
                            partial_output=str(fallback_res.get("partialOutput") or ""),
                            unresolved=[err],
                            stop_reason=str(worker_run.get("stopReason") or "incomplete"),
                            resumable=True,
                            error=str(fallback_res.get("error") or ""),
                        )
                        worker_obj.suspend(partial_receipt)
                        register_suspended_worker(parent_rt, worker_obj)
                        keep_suspended = True
                        fallback_res["resumable"] = True
                    return fallback_res
                structured_payload = None
                if item.get("resultSchema") is not None:
                    last_schema_exc: Exception | None = None
                    for attempt in range(2):
                        try:
                            parsed = extract_fenced_json(str(last["content"]))
                            schema_err = _validate_json_schema(parsed, item["resultSchema"])
                            if schema_err:
                                raise ValueError(schema_err)
                            structured_payload = parsed
                            last_schema_exc = None
                            break
                        except Exception as schema_exc:
                            last_schema_exc = schema_exc
                            if attempt == 0:
                                worker_max_reqs = int(getattr(worker_ledger, "limits", {}).get("maxModelRequests") or 8)
                                worker_used_reqs = int((worker_run.get("metrics") or {}).get("modelRequests") or 0)
                                has_budget = (
                                    (worker_max_reqs - worker_used_reqs) >= 1
                                    and not getattr(worker_ledger, "watermark_notified", False)
                                    and not worker_ledger.is_exhausted(model=True)
                                )
                                if has_budget:
                                    worker_chat["messages"].append({
                                        "role": "user",
                                        "content": (
                                            f"上一次输出未通过 JSON Schema 校验（{schema_exc}）。"
                                            "请严格按照既定 JSON Schema 重新输出合法 JSON，不要附加多余解释。"
                                        ),
                                    })
                                    try:
                                        await within_budget(executor_cls().execute(worker_ctx), worker_ctx.runtime.execution)
                                        update_worker_activity()
                                        retry_last = next(
                                            (m for m in reversed(worker_chat["messages"]) if m.get("role") == "assistant" and m.get("content")),
                                            None,
                                        )
                                        if retry_last and str(retry_last.get("content") or "").strip():
                                            last = retry_last
                                            continue
                                    except Exception:
                                        break
                            break
                    if last_schema_exc is not None:
                        err = f"STRUCTURED_OUTPUT_INVALID: {last_schema_exc}"
                        entry["status"] = "failed"
                        entry["activity"] = "输出校验失败"
                        entry["error"] = err
                        entry["outputPreview"] = " ".join(str(last["content"]).split())[:160]
                        await sync_parent(force=True)
                        return {"id": item["id"], "workerId": worker_id, "ok": False, "error": err, "output": last["content"]}
                preview = " ".join(str(last["content"]).split())[:160]
                entry["status"] = "succeeded"
                entry["activity"] = "已完成"
                entry["outputPreview"] = preview
                await sync_parent(force=True)
                combined_source_refs = list(dict.fromkeys([
                    *(worker_run.get("_writeEvidenceRefs") or []),
                    *list(worker_own_refs),
                ]))[:16]
                receipt = WorkerReceipt(
                    worker_id=worker_id,
                    status="completed",
                    summary=str(last["content"])[:600],
                    source_refs=combined_source_refs,
                    stop_reason=str(worker_run.get("stopReason") or "completed"),
                    resumable=(lifecycle == "run_scoped" and not explore_mode),
                    structured=structured_payload,
                    output=str(last["content"]),
                )
                export_worker_evidence_to_parent(
                    parent_context.run,
                    parent_call_id=str(getattr(parent_rt, "active_tool_call_id", "") or ""),
                    receipt=receipt,
                )
                if lifecycle == "run_scoped" and not explore_mode:
                    worker_obj.suspend(receipt)
                    register_suspended_worker(parent_rt, worker_obj)
                    keep_suspended = True
                else:
                    worker_obj.last_receipt = receipt
                    worker_obj.status = "completed"
                if explore_mode:
                    return {
                        "id": item["id"],
                        "workerId": worker_id,
                        "ok": True,
                        "output": last["content"],
                        **({"structured": structured_payload} if structured_payload is not None else {}),
                    }
                return receipt.to_compat_dict(item["id"])
            except asyncio.CancelledError:
                update_worker_activity()
                cancel_entry(entry)
                worker_obj.status = "cancelled"
                raise
            except BudgetExceeded as err:
                update_worker_activity()
                msg = str(err).strip() or "子任务达到运行预算上限，未能完成总结"
                if explore_mode:
                    entry.update(status="failed", error=msg, finishedAt=now())
                    return {"id": item["id"], "workerId": worker_id, "ok": False, "error": msg}
                fallback_res = await fallback_incomplete_worker(
                    parent_rt=parent_rt,
                    worker_model=worker_model,
                    api_key=worker_key,
                    worker_chat=worker_chat,
                    item_id=item["id"],
                    entry=entry,
                    started_mono=started_mono,
                    sync_parent=sync_parent,
                    reason=msg,
                    activity_on_synth="部分完成(超时收敛)",
                    activity_on_fail="超时",
                    ledger=worker_ledger,
                )
                fallback_res["workerId"] = worker_id
                return fallback_res
            except Exception as err:
                update_worker_activity()
                detail = str(err).strip()
                msg = detail if isinstance(err, AppError) else (f"{type(err).__name__}: {detail}"[:200] if detail else type(err).__name__)
                entry["finishedAt"] = now()
                entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                entry["status"] = "failed"
                entry["activity"] = "失败"
                entry["error"] = msg
                worker_obj.status = "failed"
                await sync_parent(force=True)
                return {"id": item["id"], "workerId": worker_id, "ok": False, "error": msg}
            finally:
                if explore_mode:
                    entry["metrics"] = dict(worker_run.get("metrics") or {})
                    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                totals = parent_context.run.setdefault("descendantMetrics", {})
                cur_metrics = worker_run.get("metrics") or {}
                for key in ("modelRequests", "promptTokens", "completionTokens", "cachedTokens", "modelMs", "toolMs", "toolCalls", "systemPreloads"):
                    val = cur_metrics.get(key)
                    prev_val = prev_metrics_snapshot.get(key, 0) if resumed_worker is not None else 0
                    if isinstance(val, (int, float)):
                        delta_v = val - (prev_val if isinstance(prev_val, (int, float)) else 0)
                        if delta_v > 0:
                            totals[key] = totals.get(key, 0) + delta_v
                if resumed_worker is None:
                    desc_m = worker_run.get("descendantMetrics") or {}
                    for key in ("modelRequests", "promptTokens", "completionTokens", "cachedTokens", "modelMs", "toolMs", "toolCalls", "systemPreloads"):
                        if isinstance(desc_m.get(key), (int, float)):
                            totals[key] = totals.get(key, 0) + desc_m[key]
                if resumed_worker is not None and resumed_worker.active_lock.locked():
                    resumed_worker.active_lock.release()
                if not keep_suspended:
                    worker_obj.release()

    spawned: list[asyncio.Task[Any]] = []
    ordered_results: list[Any] = [None] * len(tasks)
    try:
        await sync_parent(force=True)

        async def _run_indexed(idx: int, task_item: dict) -> tuple[int, dict]:
            res = await run_one(task_item)
            return idx, res

        spawned = [asyncio.create_task(_run_indexed(i, item)) for i, item in enumerate(tasks)]
        for task in spawned:
            tracker.register(task)
        for fut in asyncio.as_completed(spawned):
            idx, res = await fut
            ordered_results[idx] = res
            await sync_parent(force=False)
    except BaseException:
        for task in spawned:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*spawned, return_exceptions=True)
        for entry in worker_entries:
            cancel_entry(entry)
        raise
    finally:
        await sync_parent(force=True)
    all_cached = bool(ordered_results) and all(isinstance(r, dict) and r.get("cached") is True for r in ordered_results)
    out: dict[str, Any] = {"results": ordered_results}
    if all_cached:
        out["allCached"] = True
    return out


def register_parallel_tool(registry, session, runner) -> None:
    """Register `parallel_tasks` with parent quota checks and context delegation."""

    async def run_parallel(args):
        if not session.context:
            raise AppError("当前执行上下文不可用", "INVALID_STATE")
        ledger = getattr(session, "execution", None)
        tasks_arg = args.get("tasks") if isinstance(args, dict) else None
        has_resume_only = (
            isinstance(tasks_arg, list)
            and bool(tasks_arg)
            and all(isinstance(t, dict) and bool(t.get("resumeWorkerId")) for t in tasks_arg)
        )
        if ledger is not None and hasattr(ledger, "check_parallel_quota") and not has_resume_only:
            quota_error = ledger.check_parallel_quota()
            if quota_error:
                raise AppError(quota_error, "QUOTA_EXCEEDED")
        call_args = {**args, "_deferQuotaCheck": True} if has_resume_only and isinstance(args, dict) else args
        result = await runner(session.context, call_args)
        if ledger is not None and hasattr(ledger, "record_parallel_call"):
            if not (isinstance(result, dict) and result.get("allCached") is True):
                ledger.record_parallel_call()
        return result

    parallel_schema = {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "子任务唯一标识"},
                        "prompt": {"type": "string", "description": "独立子任务指令与所需上下文"},
                        "role": {"type": "string", "description": "可选，子任务角色标识"},
                        "modelId": {"type": "string", "description": "可选，指定轻量或专用模型 ID"},
                        "skillRefs": {"type": "array", "maxItems": 5, "items": {"type": "string"}, "description": "可选，传递父任务已启用的技能 ID 列表供子任务只读参考"},
                        "imageRefs": {"type": "array", "maxItems": 8, "items": {"type": "string"}, "description": "可选，传递父任务已加载的图片/裁剪图 ID 列表供子任务视觉分析"},
                        "contextRefs": {"type": "array", "maxItems": 16, "items": {"type": "string"}, "description": "可选，授权子任务读取的外存结果或资源引用列表"},
                        "allowedTools": {"type": "array", "items": {"type": "string"}, "description": "可选，显式限定子任务允许调用的工具名称列表"},
                        "scopeId": {"type": "string", "description": "可选，显式委派受控写入作用域 ID（需 Runtime 启用写入委派并配合 allowedTools 与 writeTargets）"},
                        "writeTargets": {"type": "array", "maxItems": 20, "items": {"type": "string"}, "description": "可选，显式声明受控写入的目标资源列表（受父任务当前有效授权范围约束）"},
                        "resumeWorkerId": {"type": "string", "description": "可选，显式恢复当前 Run 内挂起的可复用 Worker ID"},
                        "lifecycle": {"type": "string", "enum": ["ephemeral", "run_scoped"], "description": "可选，Worker 生命周期：ephemeral（默认一次性）或 run_scoped（Run 内可恢复）"},
                        "reasoningEffort": {"type": "string", "enum": ["inherit", "low", "medium", "high"], "description": "可选，子任务推理强度，默认 inherit（继承父任务）"},
                        "resultSchema": {"type": "object", "description": "可选，仅在确需机器字段校验时提供简短扁平 JSON Schema；普通调研摘要留空即可"},
                    },
                    "required": ["id", "prompt"],
                    "additionalProperties": False,
                },
            },
            "maxConcurrency": {"type": "integer", "minimum": 1, "maximum": 8, "description": "最大并发数，默认 3"},
            "systemHint": {"type": "string", "description": "可选，附加到每个子任务开头的通用约束提示"},
        },
        "required": ["tasks"],
        "additionalProperties": False,
    }
    registry.register(
        {
            "type": "function",
            "function": {
                "name": "parallel_tasks",
                "description": "并发执行多个彼此独立的只读调研/分析子任务（每个子任务拥有独立只读上下文，通过 web_search、web_fetch 等只读工具并发检索与抓取网页并向主对话返回精简结构化摘要）",
                "parameters": parallel_schema,
            },
        },
        run_parallel,
    )
