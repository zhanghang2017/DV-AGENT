"""Parallel read-only worker orchestration, budget attribution, and parent-child cancellation."""

from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace
from typing import Any

from .browser_state import PAGE_MUTATING_TOOLS, wrap_untrusted_content
from .context import now
from .errors import AppError
from .execution import BudgetExceeded, ExecutionLedger, SummaryModel, empty_notes, within_budget

WORKER_ISOLATED_BROWSER_TOOLS = frozenset({
    "browser_navigate",
    "browser_read",
    "browser_wait",
    "browser_screenshot",
})

WORKER_EXCLUDED_TOOLS = PAGE_MUTATING_TOOLS | {
    "browser_navigate",
    "browser_open",
    "browser_read",
    "browser_scroll",
    "browser_search",
    "browser_tabs",
    "browser_wait",
    "browser_screenshot",
    "parallel_tasks",
    "task_state_update",
    "task_state_read",
    "plan_submit",
    "todo_update",
}


async def _noop_async(*_args: Any, **_kwargs: Any) -> None:
    return None


def build_worker_registry(
    source_registry: Any,
    registry_cls: type | None = None,
    excluded_tools: set[str] | frozenset[str] | None = None,
    *,
    allow_isolated_browser: bool = False,
) -> Any:
    """Create a read-only/isolated ToolRegistry for parallel worker tasks."""
    cls = registry_cls or type(source_registry)
    excluded = WORKER_EXCLUDED_TOOLS if excluded_tools is None else excluded_tools
    worker_registry = cls()
    for name, (definition, handler, limit_key, legacy_name) in source_registry.entries.items():
        if allow_isolated_browser and name not in WORKER_ISOLATED_BROWSER_TOOLS:
            continue
        if not allow_isolated_browser and name in excluded:
            continue
        cls_name = source_registry.classifications.get(name)
        if allow_isolated_browser and name in WORKER_ISOLATED_BROWSER_TOOLS:
            target_cls = "navigation" if name == "browser_navigate" else "readonly"
        elif cls_name == "readonly":
            target_cls = "readonly"
        else:
            continue
        protocol = source_registry.protocols.get(name, "builtin")
        worker_registry.register(
            definition,
            handler,
            limit_key,
            legacy_name,
            protocol=protocol,
            classification=target_cls,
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


async def run_parallel_tasks(
    parent_context: Any,
    args: dict,
    *,
    executor_cls: type,
    registry_cls: type,
    context_cls: type,
) -> dict:
    """Execute independent read-only/planning subtasks concurrently with bounded concurrency."""
    if not isinstance(args, dict) or not isinstance(args.get("tasks"), list) or not (1 <= len(args["tasks"]) <= 20):
        raise AppError("tasks 必须为包含 1 到 20 个子任务的数组", "INVALID_ARGUMENT")
    plan = parent_context.run.get("plan") or {}
    research = plan.get("status") == "approved" and bool(plan.get("researchOrigins"))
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
        if item.get("tabIsolation", False) and not research:
            raise AppError("后台网页调研需要先确认包含来源的网站计划", "RESEARCH_SCOPE_REQUIRED")
        if research and item.get("modelId") not in (None, "", parent_context.model.get("id")):
            raise AppError("公开调研使用启动本任务时选择的模型", "INVALID_ARGUMENT")
        tasks.append({
            "id": item["id"].strip(),
            "prompt": item["prompt"].strip(),
            "role": str(item.get("role") or "").strip(),
            "modelId": str(item.get("modelId") or "").strip(),
            "tabIsolation": research,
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
        if parent_remaining < 60_000:
            raise AppError(f"当前主任务剩余时间预算不足（约 {max(0, parent_remaining) // 1000} 秒），请直接基于现有数据收敛总结。", "BUDGET_LOW")
        limits["maxActiveMs"] = min(configured_worker_ms, parent_remaining) if configured_worker_ms > 0 else parent_remaining
    else:
        limits["maxActiveMs"] = configured_worker_ms if configured_worker_ms > 0 else 0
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
            "tabIsolation": item["tabIsolation"],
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
            return await run_started(item)
        except asyncio.CancelledError:
            cancel_entry(entry)
            raise
        except Exception as error:
            if entry["status"] in {"queued", "running"}:
                entry.update(status="failed", activity="失败", error=str(error), finishedAt=now())
                entry["durationMs"] = max(0, entry["finishedAt"] - entry["startedAt"]) if entry["startedAt"] is not None else 0
            raise

    async def run_started(item: dict) -> dict:
        entry = entry_by_id[item["id"]]
        async with semaphore:
            started_mono = time.monotonic()
            entry["status"] = "running"
            entry["activity"] = "执行中"
            entry["startedAt"] = now()
            await sync_parent(force=True)

            content = f"{system_hint.strip()}\n\n{item['prompt']}" if isinstance(system_hint, str) and system_hint.strip() else item["prompt"]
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
                **({"researchEvidence": {}} if research else {}),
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
                if research:
                    entry["sourceSites"] = list(dict.fromkeys(
                        item["origin"] for item in worker_run["researchEvidence"].values()
                    ))
                await sync_parent(force=update_worker_activity())

            async def worker_event(event_name: str, **payload: Any) -> None:
                nonlocal request_phase
                if event_name == "delta" and payload.get("phase") in phase_labels:
                    next_phase = (payload.get("modelRequestId"), payload["phase"])
                    if request_phase != next_phase:
                        request_phase = next_phase
                        await worker_checkpoint()

            worker_rt = SimpleNamespace(
                config=SimpleNamespace(settings=parent_settings),
                model=parent_rt.model,
                checkpoint=worker_checkpoint,
                event=worker_event,
                host=getattr(parent_rt, "host", None),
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
            )
            allow_isolated = bool(item.get("tabIsolation"))
            if callable(make_tools_fn):
                worker_registry = build_worker_registry(
                    make_tools_fn(worker_run, worker_session),
                    registry_cls=registry_cls,
                    allow_isolated_browser=allow_isolated,
                )
            else:
                if allow_isolated:
                    raise AppError("调研子任务需要独立工具上下文", "WORKER_TOOLS_UNAVAILABLE")
                worker_registry = build_worker_registry(
                    parent_context.tools,
                    registry_cls=registry_cls,
                    allow_isolated_browser=allow_isolated,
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
            isolated_tab_id = ""
            try:
                if model_error:
                    raise model_error
                if allow_isolated:
                    created = await parent_rt.host("tab.createIsolated", {"runId": worker_run["runId"]})
                    isolated_tab_id = created.get("tabId") if isinstance(created, dict) else None
                    if not isinstance(isolated_tab_id, str) or not isolated_tab_id:
                        raise AppError("无法创建子任务的隔离标签页", "WORKER_TAB_UNAVAILABLE")
                    worker_run["tabId"] = isolated_tab_id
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
                preview = " ".join(str(last["content"]).split())[:160]
                entry["status"] = "succeeded"
                entry["activity"] = "已完成"
                entry["outputPreview"] = preview
                await sync_parent(force=True)
                return {"id": item["id"], "ok": True, "output": last["content"]}
            except asyncio.CancelledError:
                update_worker_activity()
                cancel_entry(entry)
                raise
            except BudgetExceeded as err:
                update_worker_activity()
                msg = str(err).strip() or "子任务达到运行预算上限，未能完成总结"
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
                if research and worker_run["researchEvidence"]:
                    evidence = worker_run["researchEvidence"]
                    parent_evidence = parent_context.run.setdefault("researchEvidence", {})
                    for key, item in evidence.items():
                        if len(parent_evidence) >= 60:
                            break
                        parent_evidence[key] = item
                if isolated_tab_id and callable(getattr(parent_rt, "host", None)):
                    try:
                        await asyncio.shield(parent_rt.host("tab.closeIsolated", {"runId": worker_run["runId"]}))
                    except Exception:
                        pass
                # This finally runs once per started worker. Never charge descendants
                # to the parent's own request limits or convergence counters.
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
    if research:
        evidence = parent_context.run.get("researchEvidence") or {}
        return {
            "results": [
                {**item, "output": wrap_untrusted_content(item["output"])}
                if isinstance(item.get("output"), str) else item
                for item in results
            ],
            "sources": [{**item, "excerpt": wrap_untrusted_content(item["excerpt"])} for item in evidence.values()],
        }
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
                        "tabIsolation": {"type": "boolean", "description": "仅用于已批准来源范围的公开调研；该计划下每个子任务自动获得独立后台标签页"},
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
