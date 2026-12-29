"""Parallel read-only worker orchestration, budget attribution, and parent-child cancellation."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft202012Validator, SchemaError as JsonSchemaError

from .browser_state import PAGE_MUTATING_TOOLS
from .context import now
from .explore import configure, handoff, guard_reads, skill_scope, skill_summary
from .errors import AppError
from .execution import BudgetExceeded, ExecutionLedger, SummaryModel, empty_notes, within_budget
from .media import RunMediaBuffer, ensure_media_buffer
from .research_intent import extract_fenced_json
from .skills import read_skill

WORKER_EXCLUDED_TOOLS = PAGE_MUTATING_TOOLS | {
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_find",
    "browser_wait_for",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_tabs",
    "parallel_tasks",
    "explore",
    "task_state_update",
    "task_state_read",
    "plan_submit",
    "todo_update",
}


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
) -> Any:
    """Create a read-only ToolRegistry for parallel worker tasks."""
    cls = registry_cls or type(source_registry)
    excluded = WORKER_EXCLUDED_TOOLS if excluded_tools is None else excluded_tools
    worker_registry = cls()
    for name, (definition, handler, limit_key, legacy_name) in source_registry.entries.items():
        if allowed_tools is not None and name not in allowed_tools:
            continue
        desc = source_registry.descriptor(name) if hasattr(source_registry, "descriptor") else None
        caps = desc.capabilities if desc and isinstance(desc.capabilities, dict) else {}
        if (
            name in excluded
            or (excluded_tools is None and name.startswith("browser_"))
            or caps.get("mutatesPage") is True
        ):
            continue
        cls_name = source_registry.classifications.get(name)
        if cls_name != "readonly":
            continue
        protocol = source_registry.protocols.get(name, "builtin")
        source = source_registry.sources.get(name)
        worker_registry.register(
            definition,
            handler,
            limit_key,
            legacy_name,
            protocol=protocol,
            classification="readonly",
            source=source,
            capabilities=caps or None,
        )
    return worker_registry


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
) -> dict:
    """Converge an incomplete or budget-capped worker into partial output before failing."""
    synth = existing_answer.strip() if existing_answer and existing_answer.strip() else ""
    if not synth:
        synth = await synthesize_worker_timeout(parent_rt.model, worker_model, api_key, worker_chat, ledger=ledger)
    entry["finishedAt"] = now()
    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
    if synth:
        entry["status"] = "succeeded"
        entry["activity"] = activity_on_synth
        entry["outputPreview"] = " ".join(synth.split())[:160]
        await sync_parent(force=True)
        return {"id": item_id, "ok": True, "partial": True, "output": synth}
    partial_raw = extract_worker_partial_findings(worker_chat)
    entry["status"] = "failed"
    entry["activity"] = activity_on_fail
    entry["error"] = reason
    if partial_raw:
        entry["outputPreview"] = " ".join(partial_raw.split())[:160]
    await sync_parent(force=True)
    return {
        "id": item_id,
        "ok": False,
        "error": reason,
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


_READONLY_WORKER_CONTRACT = (
    "[子任务通用契约]\n"
    "1. 工具纪律：先看结构骨架，优先用 tool_result_read(expr/query) 精准筛选，禁止盲目从头分页通读。\n"
    "2. 原值保真：ID、路径、坐标、数值、枚举值、错误码必须原样保留，禁止概括或润色。\n"
    "3. 可回溯坐标：关键条目附带 sourceRef（JSON 用 <ref>#<path>，文本/日志用 <ref>#L<start>-L<end>），供主代理按需核验。\n"
    "4. 输出纪律：有 resultSchema 时严格输出紧凑 JSON；显式声明省略项与不确定项，禁止编造。"
)


async def run_parallel_tasks(
    parent_context: Any,
    args: dict,
    *,
    explore_mode: str | None = None,
    executor_cls: type,
    registry_cls: type,
    context_cls: type,
) -> dict:
    """Execute independent read-only/planning subtasks concurrently with bounded concurrency."""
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
        if explore_mode and (item.get("skillRefs") is not None or item.get("allowedTools") is not None):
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
            "imageRefs": image_refs,
            "resultSchema": copy.deepcopy(result_schema) if isinstance(result_schema, dict) else None,
        })
    if len({item["id"] for item in tasks}) != len(tasks):
        raise AppError("子任务 id 不得重复", "INVALID_ARGUMENT")
    raw_concurrency = args.get("maxConcurrency", 5)
    if type(raw_concurrency) is not int or raw_concurrency < 1:
        raise AppError("maxConcurrency 必须为正整数", "INVALID_ARGUMENT")
    max_concurrency = min(raw_concurrency, 8)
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
    limits["maxModelRequests"] = min(int(limits.get("maxModelRequests") or 8), 8)
    parent_ledger = getattr(parent_rt, "execution", None)
    if parent_ledger is not None:
        parent_max_reqs = int(getattr(parent_ledger, "limits", {}).get("maxModelRequests") or 0) or 45
        parent_used_reqs = int((parent_context.run.get("metrics") or {}).get("modelRequests") or 0)
        if parent_ledger.watermark_notified or (parent_max_reqs - parent_used_reqs) <= 3:
            raise AppError("当前主任务已进入收尾阶段或剩余请求轮数不足，请直接基于现有数据收敛总结，不要再派生并发子任务。", "BUDGET_LOW")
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
        limits["maxModelRequests"] = min(4, limits["maxModelRequests"], parent_max_reqs - parent_used_reqs if parent_ledger else 4)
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
            return {"id": item["id"], "ok": False, "error": msg}

    async def run_started(item: dict, sources) -> dict:
        entry = entry_by_id[item["id"]]
        async with semaphore:
            started_mono = time.monotonic()
            entry["status"] = "running"
            entry["activity"] = "执行中"
            entry["startedAt"] = now()
            await sync_parent(force=True)

            content_parts = []
            if isinstance(system_hint, str) and system_hint.strip():
                content_parts.append(system_hint.strip())
            worker_settings = copy.deepcopy(parent_settings)
            worker_allowed_skills: set[str] | None = None
            if item.get("skillRefs") is not None:
                enabled_skills = [
                    s for s in (parent_settings.get("skills") or [])
                    if isinstance(s, dict) and s.get("enabled") and s.get("directory")
                ]
                resolved_skills = []
                skill_blocks = []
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
                        skill_blocks.append(f"[已授权技能 {matched.get('id')}]\n{skill_doc}")
                    except Exception:
                        pass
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
                "tabId": parent_context.run.get("tabId", ""),
                "kind": "chat",
                "mode": "ask",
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

            worker_rt = SimpleNamespace(
                config=SimpleNamespace(settings=worker_settings),
                model=parent_rt.model,
                checkpoint=worker_checkpoint,
                event=worker_event,
                host=getattr(parent_rt, "host", None),
                media=worker_media,
                image_store=worker_media.image_store,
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
            if str(worker_model.get("reasoningEffort") or "").strip().lower() in ("medium", "high", "xhigh"):
                worker_model["reasoningEffort"] = "low"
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
                parent_settings,
                waiting_source=parent_ledger.waiting_ms if parent_ledger else None,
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
            raw_allowed = item.get("allowedTools")
            worker_allowed = (
                frozenset(str(t).strip() for t in raw_allowed if isinstance(t, str) and t.strip())
                if isinstance(raw_allowed, list) and raw_allowed
                else None
            )
            if explore_mode and parent_ledger and explicit_parent_ms > 0:
                remaining = int(explicit_parent_ms - parent_ledger.active_ms())
                if remaining <= 0:
                    raise BudgetExceeded("Parent deadline")
                worker_ledger.limits["maxActiveMs"] = min(remaining, limits["maxActiveMs"])
            available = make_tools_fn(worker_run, worker_session) if callable(make_tools_fn) else parent_context.tools
            if explore_mode:
                worker_registry = guard_reads(available, sources, session=worker_session, run=worker_run)
            else:
                worker_registry = build_worker_registry(available, registry_cls=registry_cls, allowed_tools=worker_allowed)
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
                        return {"id": item["id"], "ok": False, "error": err}
                    return await fallback_incomplete_worker(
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
                        existing_answer=str(last["content"]) if last and last.get("content") else "",
                        ledger=worker_ledger,
                    )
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
                                has_budget = (worker_max_reqs - worker_used_reqs) >= 1 and not getattr(worker_ledger, "watermark_notified", False)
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
                        return {"id": item["id"], "ok": False, "error": err, "output": last["content"]}
                preview = " ".join(str(last["content"]).split())[:160]
                entry["status"] = "succeeded"
                entry["activity"] = "已完成"
                entry["outputPreview"] = preview
                await sync_parent(force=True)
                return {
                    "id": item["id"],
                    "ok": True,
                    "output": last["content"],
                    **({"structured": structured_payload} if structured_payload is not None else {}),
                }
            except asyncio.CancelledError:
                update_worker_activity()
                cancel_entry(entry)
                raise
            except BudgetExceeded as err:
                update_worker_activity()
                msg = str(err).strip() or "子任务达到运行预算上限，未能完成总结"
                if explore_mode:
                    entry.update(status="failed", error=msg, finishedAt=now())
                    return {"id": item["id"], "ok": False, "error": msg}
                return await fallback_incomplete_worker(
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
            except Exception as err:
                update_worker_activity()
                detail = str(err).strip()
                msg = detail if isinstance(err, AppError) else (f"{type(err).__name__}: {detail}"[:200] if detail else type(err).__name__)
                entry["finishedAt"] = now()
                entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                entry["status"] = "failed"
                entry["activity"] = "失败"
                entry["error"] = msg
                await sync_parent(force=True)
                return {"id": item["id"], "ok": False, "error": msg}
            finally:
                # This finally runs once per started worker. Never charge descendants
                # to the parent's own request limits or convergence counters.
                if explore_mode:
                    entry["metrics"] = dict(worker_run.get("metrics") or {})
                    entry["durationMs"] = int((time.monotonic() - started_mono) * 1000)
                totals = parent_context.run.setdefault("descendantMetrics", {})
                for metrics in (worker_run.get("metrics") or {}, worker_run.get("descendantMetrics") or {}):
                    for key in ("modelRequests", "promptTokens", "completionTokens", "cachedTokens", "modelMs", "toolMs", "toolCalls", "systemPreloads"):
                        if isinstance(metrics.get(key), (int, float)):
                            totals[key] = totals.get(key, 0) + metrics[key]
                worker_media = getattr(worker_ctx.runtime, "media", None)
                if worker_media is not None:
                    worker_media.clear()

    spawned = []
    try:
        await sync_parent(force=True)
        spawned = [asyncio.create_task(run_one(item)) for item in tasks]
        for task in spawned:
            tracker.register(task)
        results = await asyncio.gather(*spawned)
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
    return {"results": results}


def register_parallel_tool(registry, session, runner) -> None:
    """Register `parallel_tasks` with parent quota checks and context delegation."""

    async def run_parallel(args):
        if not session.context:
            raise AppError("当前执行上下文不可用", "INVALID_STATE")
        ledger = getattr(session, "execution", None)
        if ledger is not None and hasattr(ledger, "check_parallel_quota"):
            quota_error = ledger.check_parallel_quota()
            if quota_error:
                raise AppError(quota_error, "QUOTA_EXCEEDED")
            ledger.record_parallel_call()
        return await runner(session.context, args)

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
                        "resultSchema": {"type": "object", "description": "可选，仅在确需机器字段校验时提供简短扁平 JSON Schema；普通调研摘要留空即可"},
                    },
                    "required": ["id", "prompt"],
                    "additionalProperties": False,
                },
            },
            "maxConcurrency": {"type": "integer", "minimum": 1, "maximum": 8, "description": "最大并发数，默认 5"},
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
