"""Plan, todo, and task-state control tools."""

from __future__ import annotations

import asyncio
import copy
from urllib.parse import urlsplit

from . import deliverables
from .browser_state import browser_block_reason
from .errors import AppError
from .execution import empty_notes, validate_notes
from .research_intent import normalize_public_origin
from .state_machine import resolve_mode_policy


def _normalize_todos_payload(raw_todos, run: dict, traces: list[dict]) -> list[dict]:
    """Validate and normalize todo_update items against existing run todos and succeeded traces."""
    if not isinstance(raw_todos, list) or len(raw_todos) > 50:
        raise AppError("todos 必须为最多 50 项的数组", "INVALID_ARGUMENT")
    existing = run.get("todos") or []
    existing_by_id = {t["id"]: t for t in existing if isinstance(t, dict) and t.get("id")}
    valid_refs = {t["id"] for t in traces if isinstance(t, dict) and t.get("invocationStatus") == "succeeded"}
    normalized: list[dict] = []
    for idx, item in enumerate(raw_todos):
        if not isinstance(item, dict):
            raise AppError("每个 todo 必须为对象", "INVALID_ARGUMENT")
        tid = str(item.get("id") or (idx + 1))
        raw_title = item.get("title")
        title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else (existing_by_id.get(tid, {}).get("title") or "")
        )
        if not title:
            raise AppError("每个 todo 必须包含非空 title", "INVALID_ARGUMENT")
        raw_status = item.get("status")
        status = (
            raw_status
            if raw_status in ("pending", "in_progress", "done", "failed")
            else existing_by_id.get(tid, {}).get("status", "pending")
        )
        result = item.get("result", "")
        refs = item.get("references", [])
        if (
            not isinstance(result, str)
            or not isinstance(refs, list)
            or not all(isinstance(ref, str) and ref in valid_refs for ref in refs)
        ):
            raise AppError("步骤结果或证据引用无效", "INVALID_ARGUMENT")
        if status == "done":
            block = run.get("browserBlock")
            if block and existing_by_id.get(tid, {}).get("status") != "done" and block["stepId"] in (None, tid):
                raise AppError(browser_block_reason(run), "BROWSER_RECHECK_REQUIRED")
            if not result.strip():
                raise AppError("完成步骤时必须提供非空 result；有工具证据时请附 references", "INVALID_ARGUMENT")
        normalized.append({"id": tid, "title": title, "status": status, "result": result.strip(), "references": refs})
    if len({t["id"] for t in normalized}) != len(normalized):
        raise AppError("todo id 不得重复", "INVALID_ARGUMENT")
    has_approved_plan = (run.get("plan") or {}).get("status") == "approved"
    existing_ids = {t["id"] for t in existing}
    if existing:
        unknown_ids = [t["id"] for t in normalized if t["id"] not in existing_ids]
        if has_approved_plan and unknown_ids:
            raise AppError("todo_update 不得增删计划步骤；请通过 plan_submit 重新规划", "INVALID_ARGUMENT")
        if not unknown_ids and len(normalized) < len(existing):
            updates = {t["id"]: t for t in normalized}
            normalized = [updates.get(t["id"], t) for t in existing]
    return normalized


def _parse_plan_steps(raw_steps) -> list[dict[str, str]]:
    """Validate and normalize plan_submit steps array."""
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 30):
        raise AppError("steps 必须为包含 1 到 30 步的数组", "INVALID_ARGUMENT")
    steps: list[dict[str, str]] = []
    for idx, step in enumerate(raw_steps):
        if isinstance(step, str) and step.strip():
            steps.append({"id": str(idx + 1), "title": step.strip()})
        elif isinstance(step, dict) and isinstance(step.get("title"), str) and step["title"].strip():
            steps.append({"id": str(step.get("id") or (idx + 1)), "title": step["title"].strip()})
        else:
            raise AppError("每个步骤必须包含非空标题", "INVALID_ARGUMENT")
    return steps


_NOTE_SCHEMA = {
    "type": "object",
    "properties": {
        key: {"type": "string"} if key in ("goal", "currentStep") else {"type": "array", "items": {"type": "string"}}
        for key in empty_notes()
    },
    "required": list(empty_notes()),
    "additionalProperties": False,
}
_NOTE_SCHEMA["properties"]["references"]["description"] = (
    "仅填写已有工具调用的 tool_call_id，不是业务对象 ID；没有需要引用的调用时填写空数组。"
)

_TODO_SCHEMA = {
    "type": "object",
    "properties": {
        "todos": {
            "type": "array",
            "maxItems": 50,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "done", "failed"]},
                    "result": {"type": "string", "description": "done 时必填，说明具体完成结果"},
                    "references": {"type": "array", "items": {"type": "string"}, "description": "已有成功工具调用 ID；纯分析步骤可为空"},
                },
                "required": ["status"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["todos"],
    "additionalProperties": False,
}

_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "计划总览与目标说明"},
        "deliverables": deliverables.SCHEMA,
        "researchOrigins": {
            "type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string"},
            "description": "公开网页调研的来源网站，用户确认后才能启动后台调研",
        },
        "researchUrls": {
            "type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string"},
            "description": "仅允许具体页面时列出完整 URL",
        },
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "items": {"type": "string"},
            "description": "按执行顺序排列的步骤标题列表",
        },
    },
    "required": ["summary", "steps"],
    "additionalProperties": False,
}


def register_plan_control_tools(registry, session, run: dict) -> None:
    """Register `task_state_update`, `todo_update`, and `plan_submit` tools."""

    async def update_notes(args):
        if not isinstance(args, dict) or not args:
            raise AppError("请提供任务笔记或交付要求", "INVALID_ARGUMENT")
        note_keys = set(empty_notes())
        allowed_keys = {"state", "deliverables"} | note_keys
        if set(args) - allowed_keys:
            raise AppError(
                "存在不支持的字段；请传入 state（含 goal/currentStep/completed/pending/blockers/references）或 deliverables",
                "INVALID_ARGUMENT",
            )
        raw_state = args.get("state")
        if raw_state is None and any(k in args for k in note_keys):
            raw_state = {k: args[k] for k in empty_notes() if k in args}
        if raw_state is None and "deliverables" not in args:
            raise AppError("请提供任务笔记或交付要求", "INVALID_ARGUMENT")
        if isinstance(raw_state, dict) and raw_state and set(raw_state) <= note_keys:
            base_notes = run.get("taskState") if isinstance(run.get("taskState"), dict) else empty_notes()
            raw_state = {**empty_notes(), **base_notes, **raw_state}
        state = validate_notes(raw_state, session.context.chat) if raw_state is not None else None
        if "deliverables" in args:
            policy = resolve_mode_policy(run.get("mode"))
            if not policy.allow_mutating:
                raise AppError("当前模式仅支持问答", "INVALID_STATE")
            if policy.require_plan_confirm or run.get("mode") == "plan" or (run.get("plan") or {}).get("status") == "approved":
                raise AppError("请通过计划确认交付要求的变更", "INVALID_STATE")
            deliverables.apply(run, deliverables.validate(args["deliverables"]), require_clarification=True)
        if state is not None:
            run["taskState"] = state
        await session.checkpoint()
        return {
            "state": copy.deepcopy(run["taskState"]),
            "source": "model",
            **({"deliverables": deliverables.snapshot(run)} if "deliverables" in run else {}),
        }

    async def update_todos(args):
        raw_todos = args.get("todos") if isinstance(args, dict) else None
        normalized = _normalize_todos_payload(raw_todos, run, session.context.chat.get("traces", []))
        run["todos"] = normalized
        run["_lastTodoUpdateToolCalls"] = int((run.get("metrics") or {}).get("toolCalls") or 0)
        task_state = run.get("taskState")
        if isinstance(task_state, dict) and normalized:
            task_state["completed"] = [t["title"] for t in normalized if t["status"] == "done"]
            task_state["pending"] = [t["title"] for t in normalized if t["status"] == "pending"]
            task_state["currentStep"] = next((t["title"] for t in normalized if t["status"] == "in_progress"), "")
        await session.checkpoint()
        return {"ok": True, "count": len(normalized)}

    async def submit_plan(args):
        if not isinstance(args, dict) or not isinstance(args.get("summary"), str) or not args["summary"].strip():
            raise AppError("plan_submit 需要非空 summary", "INVALID_ARGUMENT")
        steps = _parse_plan_steps(args.get("steps"))
        is_replanning = (run.get("plan") or {}).get("status") == "replanning"
        policy = resolve_mode_policy(run.get("mode"))
        sources = args.get("researchOrigins")
        exact_urls = args.get("researchUrls")
        if exact_urls is not None:
            if (sources is None or not isinstance(exact_urls, list) or not 1 <= len(exact_urls) <= 12
                    or not all(normalize_public_origin(url) for url in exact_urls)):
                raise AppError("指定网页范围需要 1–12 个公开 URL 和对应来源网站", "INVALID_ARGUMENT")
        origins = []
        if sources is not None:
            if not isinstance(sources, list) or not 1 <= len(sources) <= 12:
                raise AppError("公开调研需要在确认计划中指定 1–12 个来源网站", "INVALID_ARGUMENT")
            for source in sources:
                try:
                    url = urlsplit(source)
                    if url.scheme not in ("http", "https") or not url.hostname or "." not in url.hostname or url.username or url.password or url.port is not None:
                        raise ValueError()
                    origin = f"{url.scheme}://{url.hostname.encode('idna').decode('ascii')}"
                except (TypeError, ValueError, AttributeError, UnicodeError):
                    raise AppError("调研来源需使用公开网站的 HTTP(S) 地址", "INVALID_ARGUMENT") from None
                if origin not in origins:
                    origins.append(origin)
        if exact_urls and any(normalize_public_origin(url) not in origins for url in exact_urls):
            raise AppError("指定网页不在拟批准来源内", "INVALID_ARGUMENT")
        proposed = deliverables.validate(args["deliverables"]) if "deliverables" in args else run.get("deliverables")
        if run.get("researchAuto") and (proposed or sources is None):
            raise AppError("公开调研阶段不允许未经确认转为文件交付计划，请保留研究来源或直接基于已核实证据总结", "INVALID_ARGUMENT")
        if sources is not None and proposed:
            raise AppError("公开调研首版在对话中提交带引用的报告", "INVALID_ARGUMENT")
        summary = args["summary"].strip()
        if proposed:
            summary += "\n交付要求：" + "、".join(
                ("" if item["required"] else "可选 ")
                + item["requirement"]
                + (f"（{constraint}）" if (constraint := item.get("filename") or item.get("extension")) else "")
                for item in proposed
            )
        revision = int(run.get("planRevision", 0)) + 1
        run["planRevision"] = revision
        plan_details = {"summary": summary, "steps": steps, "revision": revision}
        if sources is not None:
            plan_details["researchOrigins"] = origins
        if exact_urls:
            plan_details["researchUrls"] = list(dict.fromkeys(exact_urls))
        if proposed is not None:
            plan_details["deliverables"] = copy.deepcopy(proposed)
        if is_replanning:
            done_todos = [t for t in (run.get("todos") or []) if t.get("status") == "done"]
            new_todos = [{"id": f"r{run.get('replanCount', 1)}-{s['id']}", "title": s["title"], "status": "pending"} for s in steps]
            run["todos"] = [*done_todos, *new_todos]
        else:
            run["todos"] = [{"id": s["id"], "title": s["title"], "status": "pending"} for s in steps]
        must_confirm = policy.require_plan_confirm or bool(run.get("researchAuto")) or sources is not None
        if not must_confirm:
            run["plan"] = {"status": "approved", "approvalSource": "auto", **plan_details}
            if proposed is not None:
                deliverables.apply(run, proposed)
            await session.checkpoint()
            return {"approved": True, "message": "计划已自动确认，进入分步执行阶段。"}
        if sources is not None and hasattr(session, "host"):
            try:
                await session.host("research.lock", {"runId": run["runId"], "locked": True})
            except AppError:
                pass
        run["graphNode"] = "await_confirm"
        run["plan"] = {"status": "pending", **plan_details}
        session.plan_event = asyncio.Event()
        session.plan_decision = None
        if session.execution:
            session.execution.permission(True)
        await session.checkpoint()
        try:
            await session.plan_event.wait()
        finally:
            session.plan_event = None
            if session.execution:
                session.execution.permission(False)
        decision = session.plan_decision or {"approved": False, "feedback": ""}
        approved = bool(decision.get("approved"))
        feedback = str(decision.get("feedback") or "").strip()
        run["plan"]["status"] = "approved" if approved else "rejected"
        if approved:
            run["plan"]["approvalSource"] = "user"
        if not approved and sources is not None and hasattr(session, "host"):
            try:
                await session.host("research.lock", {"runId": run["runId"], "locked": True})
            except AppError:
                pass
        if approved and sources is not None:
            run["researchEvidence"] = {
                key: item for key, item in (run.get("researchEvidence") or {}).items()
                if item.get("origin") in origins
            }
        if approved and proposed is not None:
            deliverables.apply(run, proposed)
        if feedback:
            run["plan"]["feedback"] = feedback
        await session.checkpoint()
        if approved:
            return {"approved": True, "feedback": feedback, "message": "用户已确认执行计划。请按步骤执行，并调用 todo_update 实时更新进度。"}
        return {"approved": False, "feedback": feedback, "message": "用户未批准当前计划，请根据反馈调整计划或停止。"}

    for name, handler, description, parameters in (
        ("task_state_update", update_notes, "更新本轮任务笔记或登记用户明确要求的必须文件 deliverables", {"type": "object", "properties": {"state": _NOTE_SCHEMA, "deliverables": deliverables.SCHEMA}, "additionalProperties": False}),
        ("todo_update", update_todos, "创建或实时更新当前任务的 Todo 步骤清单与进度；按已有 id 更新状态时可省略 title", _TODO_SCHEMA),
        ("plan_submit", submit_plan, "在 Plan 或 Craft 模式下使用：提交结构化执行计划（Plan 模式等待用户确认，Craft 模式自动批准并进入分步执行与重规划验收）", _PLAN_SCHEMA),
    ):
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler)
