"""Plan, todo, and task-state control tools."""

from __future__ import annotations

import asyncio
import copy
from urllib.parse import urlsplit

from . import deliverables
from .browser_state import browser_block_reason
from .errors import AppError
from .execution import NOTE_FIELDS, OPTIONAL_NOTE_FIELDS, build_task_snapshot, empty_notes, ensure_execution_facts, validate_notes
from .research_intent import normalize_public_origin
from .state_machine import resolve_mode_policy
from .visual_compare import validate_visual_evidence


def _validate_visual_todo_evidence(
    run: dict,
    *,
    step_id: str,
    zone_id: str | None = None,
    result_ref: str | None,
    refs: list[str],
    visual_compares: dict | None = None,
    image_store: dict | None = None,
    claimed_evidence: dict[str, str] | None = None,
) -> str:
    """Require a real passed verification record matching stepId, zoneId, and current visualState."""
    candidates: list[str] = []
    if result_ref:
        candidates.append(result_ref)
    candidates.extend(refs)
    if not candidates:
        raise AppError("声明为 visual 验收的步骤标记 done 时必须提供已通过的视觉验收证据引用（compareTraceId）", "INVALID_ARGUMENT")

    passed_records: list[dict] = []
    zv = run.get("zoneVerifications")
    if isinstance(zv, dict):
        for rec in zv.values():
            if isinstance(rec, dict) and rec.get("passed") is True:
                passed_records.append(rec)
    gv = run.get("verification")
    if isinstance(gv, dict) and gv.get("passed") is True:
        passed_records.append(gv)

    matched_rec = None
    matched_cmp_id = ""
    for cand in candidates:
        for rec in passed_records:
            cmp_id = str(rec.get("compareTraceId") or "").strip()
            if cmp_id and cmp_id == cand:
                matched_rec = rec
                matched_cmp_id = cmp_id
                break
        if matched_rec:
            break
    if not matched_rec:
        raise AppError(
            "视觉验收步骤的 resultRef/references 必须引用真实已通过的 verification_submit 记录（compareTraceId），禁止使用未通过或虚构的引用",
            "INVALID_ARGUMENT",
        )
    rec_step = str(matched_rec.get("stepId") or "").strip()
    if rec_step and rec_step != step_id:
        raise AppError(f"视觉验收记录绑定的步骤（{rec_step}）与当前步骤（{step_id}）不一致，禁止复用其他步骤的验收证据", "INVALID_ARGUMENT")
    rec_zone = str(matched_rec.get("zoneId") or "").strip()
    if zone_id and rec_zone and rec_zone != zone_id:
        raise AppError(f"视觉验收记录所属区域（{rec_zone}）与当前步骤区域（{zone_id}）不一致，禁止使用其他区域证据", "INVALID_ARGUMENT")
    if isinstance(claimed_evidence, dict):
        owner_step = claimed_evidence.get(matched_cmp_id)
        if owner_step and owner_step != step_id:
            raise AppError(f"视觉验收证据 {matched_cmp_id} 已被步骤 {owner_step} 绑定，禁止复用于步骤 {step_id}", "INVALID_ARGUMENT")
        claimed_evidence[matched_cmp_id] = step_id
    if isinstance(visual_compares, dict) and matched_cmp_id in visual_compares:
        ev = visual_compares[matched_cmp_id]
        ok, err_msg, _ = validate_visual_evidence(
            run,
            ev,
            expected_zone=zone_id or (rec_zone or None),
            expected_step_id=step_id,
            image_store=image_store,
        )
        if not ok:
            raise AppError(err_msg, "INVALID_ARGUMENT")
    return matched_cmp_id


def _normalize_todos_payload(
    raw_todos,
    run: dict,
    traces: list[dict],
    *,
    visual_compares: dict | None = None,
    image_store: dict | None = None,
) -> list[dict]:
    """Validate and normalize todo_update items against existing run todos and succeeded traces."""
    if not isinstance(raw_todos, list) or len(raw_todos) > 50:
        raise AppError("todos 必须为最多 50 项的数组", "INVALID_ARGUMENT")
    existing = run.get("todos") or []
    existing_by_id = {t["id"]: t for t in existing if isinstance(t, dict) and t.get("id")}
    valid_refs = {t["id"] for t in traces if isinstance(t, dict) and t.get("invocationStatus") == "succeeded"}
    normalized: list[dict] = []
    claimed_evidence: dict[str, str] = {}
    for prev_t in existing:
        if (
            isinstance(prev_t, dict)
            and prev_t.get("verification") == "visual"
            and prev_t.get("status") == "done"
            and isinstance(prev_t.get("resultRef"), str)
            and prev_t["resultRef"].strip()
        ):
            claimed_evidence[prev_t["resultRef"].strip()] = str(prev_t.get("id") or "")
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
        prev_item = existing_by_id.get(tid, {})
        raw_deps = item.get("dependsOn") if "dependsOn" in item else prev_item.get("dependsOn")
        depends_on: list[str] | None = None
        if raw_deps is not None:
            if not isinstance(raw_deps, list) or not all(isinstance(d, str) and d.strip() for d in raw_deps):
                raise AppError("dependsOn 必须为非空步骤 ID 字符串数组", "INVALID_ARGUMENT")
            depends_on = list(dict.fromkeys(d.strip() for d in raw_deps))
        raw_inputs = item.get("inputRefs") if "inputRefs" in item else prev_item.get("inputRefs")
        input_refs: list[str] | None = None
        if raw_inputs is not None:
            if not isinstance(raw_inputs, list) or not all(isinstance(r, str) and r.strip() for r in raw_inputs):
                raise AppError("inputRefs 必须为非空字符串数组", "INVALID_ARGUMENT")
            input_refs = list(dict.fromkeys(r.strip() for r in raw_inputs))
        raw_res_ref = item.get("resultRef") if "resultRef" in item else prev_item.get("resultRef")
        result_ref: str | None = None
        if raw_res_ref is not None:
            if not isinstance(raw_res_ref, str):
                raise AppError("resultRef 必须为字符串或 null", "INVALID_ARGUMENT")
            result_ref = raw_res_ref.strip() or None
        prev_ver = prev_item.get("verification")
        raw_ver = item.get("verification") if "verification" in item else prev_ver
        if prev_ver == "visual" and raw_ver != "visual":
            raise AppError(f"步骤 {tid} 已建立 visual 验收要求，禁止删除或降级 verification 字段", "INVALID_ARGUMENT")
        verification: str | None = None
        if raw_ver is not None:
            if raw_ver not in ("none", "readonly", "visual"):
                raise AppError("verification 仅支持 none / readonly / visual", "INVALID_ARGUMENT")
            verification = raw_ver
        raw_zone_id = item.get("zoneId") if "zoneId" in item else prev_item.get("zoneId")
        todo_zone_id = str(raw_zone_id).strip() if isinstance(raw_zone_id, str) and raw_zone_id.strip() else None
        raw_target_id = item.get("targetId") if "targetId" in item else prev_item.get("targetId")
        todo_target_id = str(raw_target_id).strip() if isinstance(raw_target_id, str) and raw_target_id.strip() else None
        raw_ev_id = item.get("evidenceId") if "evidenceId" in item else prev_item.get("evidenceId")
        todo_ev_id = str(raw_ev_id).strip() if isinstance(raw_ev_id, str) and raw_ev_id.strip() else None
        if status == "done" and verification == "visual":
            matched_cmp = _validate_visual_todo_evidence(
                run,
                step_id=tid,
                zone_id=todo_zone_id,
                result_ref=todo_ev_id or result_ref,
                refs=refs,
                visual_compares=visual_compares,
                image_store=image_store,
                claimed_evidence=claimed_evidence,
            )
            if not result_ref:
                result_ref = matched_cmp
            todo_ev_id = matched_cmp
        entry = {"id": tid, "title": title, "status": status, "result": result.strip(), "references": refs}
        if depends_on is not None:
            entry["dependsOn"] = depends_on
        if input_refs is not None:
            entry["inputRefs"] = input_refs
        if "resultRef" in item or "resultRef" in prev_item or (status == "done" and verification == "visual" and result_ref):
            entry["resultRef"] = result_ref
        if verification is not None:
            entry["verification"] = verification
        if todo_zone_id is not None:
            entry["zoneId"] = todo_zone_id
        if todo_target_id is not None:
            entry["targetId"] = todo_target_id
        if todo_ev_id is not None:
            entry["evidenceId"] = todo_ev_id
        if status == "done" and verification == "visual":
            entry["verificationStatus"] = "verified"
        elif verification == "visual":
            entry["verificationStatus"] = prev_item.get("verificationStatus") or "pending"
        normalized.append(entry)
    if len({t["id"] for t in normalized}) != len(normalized):
        raise AppError("todo id 不得重复", "INVALID_ARGUMENT")
    has_approved_plan = (run.get("plan") or {}).get("status") == "approved"
    existing_ids = {t["id"] for t in existing}
    if existing:
        unknown_ids = [t["id"] for t in normalized if t["id"] not in existing_ids]
        if has_approved_plan and unknown_ids:
            raise AppError("todo_update 不得增删计划步骤；请通过 plan_submit 重新规划", "INVALID_ARGUMENT")
        # Prevent deleting established visual verification todos to bypass completion gates.
        new_ids = {t["id"] for t in normalized}
        dropped_visual = [
            t["id"] for t in existing
            if isinstance(t, dict) and t.get("verification") == "visual" and t.get("id") not in new_ids
        ]
        if dropped_visual and unknown_ids:
            raise AppError(f"禁止删除已建立的视觉验收步骤（{', '.join(dropped_visual)}）以绕过验收要求", "INVALID_ARGUMENT")
        if not unknown_ids and len(normalized) < len(existing):
            updates = {t["id"]: t for t in normalized}
            normalized = [updates.get(t["id"], t) for t in existing]
    by_id = {t["id"]: t for t in normalized}
    for t in normalized:
        for dep in t.get("dependsOn") or []:
            if dep == t["id"]:
                raise AppError(f"步骤 {t['id']} 不能依赖自身", "INVALID_ARGUMENT")
            if dep not in by_id:
                raise AppError(f"步骤 {t['id']} 依赖的前置步骤 {dep} 不存在", "INVALID_ARGUMENT")
            if t["status"] == "done":
                dep_item = by_id[dep]
                if dep_item.get("status") != "done":
                    raise AppError(f"前置依赖步骤 {dep} 尚未完成，不能将 {t['id']} 标记为 done", "INVALID_STATE")
                if dep_item.get("verification") == "visual" and dep_item.get("verificationStatus") != "verified":
                    raise AppError(f"前置视觉依赖步骤 {dep} 尚未通过当前视觉验收（状态：{dep_item.get('verificationStatus')}），不能将 {t['id']} 标记为 done", "INVALID_STATE")
    # Cycle detection (3-color DFS)
    visit_state: dict[str, int] = {}

    def _dfs(node_id: str) -> None:
        state = visit_state.get(node_id, 0)
        if state == 1:
            raise AppError("todo 依赖关系存在循环依赖", "INVALID_ARGUMENT")
        if state == 2:
            return
        visit_state[node_id] = 1
        for dep in by_id[node_id].get("dependsOn") or []:
            _dfs(dep)
        visit_state[node_id] = 2

    for t in normalized:
        if visit_state.get(t["id"], 0) == 0:
            _dfs(t["id"])
    if any(isinstance(t, dict) and t.get("verification") == "visual" for t in normalized):
        from .state_machine import activate_visual_verification_policy
        activate_visual_verification_policy(run)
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
        **{
            key: {"type": "string"} if key in ("goal", "currentStep") else {"type": "array", "items": {"type": "string"}}
            for key in empty_notes()
        },
        "decisions": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "choice": {"type": "string"},
                    "rationale": {"type": "string"},
                    "supersedes": {"type": "string"},
                },
                "required": ["choice"],
                "additionalProperties": False,
            },
        },
        "openQuestions": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "question": {"type": "string"},
                    "status": {"type": "string", "enum": ["open", "resolved"]},
                    "resolution": {"type": "string"},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        },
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
                    "dependsOn": {"type": "array", "items": {"type": "string"}, "description": "可选：前置依赖步骤 ID 列表"},
                    "inputRefs": {"type": "array", "items": {"type": "string"}, "description": "可选：关联的输入引用 ID（如裁剪图、参考图或前置结果 ref）"},
                    "resultRef": {"type": ["string", "null"], "description": "可选：本步骤产出的结构化结果或视觉对比引用 ID"},
                    "targetId": {"type": "string", "description": "可选：关联的任务级视觉目标 ID"},
                    "evidenceId": {"type": ["string", "null"], "description": "可选：已通过视觉验收的 compareTraceId"},
                    "zoneId": {"type": "string", "description": "可选：视觉验收步骤绑定的区域 ID"},
                    "verification": {"type": "string", "enum": ["none", "readonly", "visual"], "description": "可选：验收级别要求（none / readonly / visual）"},
                },
                "required": ["status"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["todos"],
    "additionalProperties": False,
}

_REQUIREMENTS_SCHEMA = {
    "type": "array",
    "maxItems": 30,
    "description": "可选：显式登记的任务交付要求（answer / mutation / artifact / verification）",
    "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "kind": {"type": "string", "enum": ["answer", "mutation", "artifact", "verification"]},
            "resourceId": {"type": "string", "description": "可选：绑定的目标资源 ID（如标签页 ID、文件路径或视觉目标 ID）"},
            "description": {"type": "string"},
            "required": {"type": "boolean"},
        },
        "required": ["kind", "description"],
        "additionalProperties": False,
    },
}

_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "计划总览与目标说明"},
        "deliverables": deliverables.SCHEMA,
        "requirements": _REQUIREMENTS_SCHEMA,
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
        note_keys = NOTE_FIELDS | OPTIONAL_NOTE_FIELDS
        allowed_keys = {"state", "deliverables", "requirements"} | note_keys
        if set(args) - allowed_keys:
            raise AppError(
                "存在不支持的字段；请传入 state（含 goal/currentStep/completed/pending/blockers/references，可选 decisions/openQuestions）、deliverables 或 requirements",
                "INVALID_ARGUMENT",
            )
        raw_state = args.get("state")
        if raw_state is None and any(k in args for k in note_keys):
            raw_state = {k: args[k] for k in note_keys if k in args}
        if raw_state is None and "deliverables" not in args and "requirements" not in args:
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
        if "requirements" in args:
            from .state_machine import register_task_requirements
            register_task_requirements(run, args["requirements"])
        if state is not None:
            run["taskState"] = state
        await session.checkpoint()
        return {
            "state": copy.deepcopy(run["taskState"]),
            "snapshot": build_task_snapshot(run, session.context.chat),
            "source": "model",
            **({"deliverables": deliverables.snapshot(run)} if "deliverables" in run else {}),
            **({"requirements": copy.deepcopy(run["taskRequirements"])} if "taskRequirements" in run else {}),
        }

    async def update_todos(args):
        raw_todos = args.get("todos") if isinstance(args, dict) else None
        normalized = _normalize_todos_payload(
            raw_todos,
            run,
            session.context.chat.get("traces", []),
            visual_compares=getattr(session, "visual_compares", None),
            image_store=getattr(session, "image_store", None),
        )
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
            if "requirements" in args:
                from .state_machine import register_task_requirements
                register_task_requirements(run, args["requirements"])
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
        if approved and "requirements" in args:
            from .state_machine import register_task_requirements
            register_task_requirements(run, args["requirements"])
        if feedback:
            run["plan"]["feedback"] = feedback
        await session.checkpoint()
        if approved:
            return {"approved": True, "feedback": feedback, "message": "用户已确认执行计划。请按步骤执行，并调用 todo_update 实时更新进度。"}
        return {"approved": False, "feedback": feedback, "message": "用户未批准当前计划，请根据反馈调整计划或停止。"}

    async def submit_completion(args):
        if not isinstance(args, dict):
            raise AppError("completion_submit 参数必须为对象", "INVALID_ARGUMENT")
        status = args.get("status")
        summary = args.get("summary")
        if status not in ("completed", "incomplete") or not isinstance(summary, str) or not summary.strip():
            raise AppError("completion_submit 需要有效的 status（completed / incomplete）和非空 summary", "INVALID_ARGUMENT")
        refs = args.get("references", [])
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            raise AppError("references 必须为非空字符串数组", "INVALID_ARGUMENT")
        remaining = args.get("remaining", [])
        if not isinstance(remaining, list) or not all(isinstance(r, str) and r.strip() for r in remaining):
            raise AppError("remaining 必须为非空字符串数组", "INVALID_ARGUMENT")

        traces = session.context.chat.get("traces", [])
        valid_ids = {
            t["id"]
            for t in traces
            if isinstance(t, dict) and t.get("runId") == run.get("runId") and t.get("invocationStatus") == "succeeded"
        }
        invalid_refs = [r for r in refs if r not in valid_ids]
        if invalid_refs:
            raise AppError(f"completion_submit 引用了无效或未成功的工具调用 ID：{', '.join(invalid_refs)}", "INVALID_ARGUMENT")

        if status == "completed":
            facts = ensure_execution_facts(run)
            active_blockers = [b for b in facts["blockers"] if isinstance(b, dict) and b.get("active", True)]
            if run.get("unresolvedUncertainActions") or facts["uncertainCalls"]:
                raise AppError("存在尚未核实的未知副作用操作，不能提交 completed；请先核实或以 incomplete 提交", "INVALID_STATE")
            if run.get("browserBlock") or active_blockers:
                msg = browser_block_reason(run) or str(active_blockers[0].get("message") or "存在未解决阻塞项")
                raise AppError(f"存在未解决阻塞项（{msg}），不能提交 completed；请先恢复或以 incomplete 提交", "INVALID_STATE")
            delivery = deliverables.summary(run)
            if delivery and delivery.get("missing"):
                raise AppError("存在尚未提交的交付物：" + "、".join(delivery["missing"]), "INVALID_STATE")
            todos = [t for t in (run.get("todos") or []) if isinstance(t, dict)]
            unfinished = [t for t in todos if t.get("status") != "done"]
            if unfinished:
                titles = "、".join(str(t.get("title") or t.get("id")) for t in unfinished[:3])
                raise AppError(f"仍有未完成的 todo 步骤（{titles}），不能提交 completed", "INVALID_STATE")
            reqs = [r for r in (run.get("taskRequirements") or []) if isinstance(r, dict) and r.get("required", True)]
            unfulfilled = [r for r in reqs if r.get("status") != "fulfilled"]
            if unfulfilled:
                descs = "、".join(str(r.get("description") or r.get("id")) for r in unfulfilled[:3])
                raise AppError(f"仍有未满足的 taskRequirements（{descs}），不能提交 completed", "INVALID_STATE")
            if facts["appliedMutations"] and not (refs or facts["verifiedRefs"]):
                raise AppError("本轮执行了外部写操作，提交 completed 必须提供或已完成适用的核验证据引用", "INVALID_STATE")

        submission = {
            "status": status,
            "summary": summary.strip(),
            "references": list(dict.fromkeys(r.strip() for r in refs)),
            "remaining": [r.strip() for r in remaining],
        }
        run["completionSubmission"] = submission
        await session.checkpoint()
        return {"ok": True, **submission, "snapshot": build_task_snapshot(run, session.context.chat)}

    _COMPLETION_SCHEMA = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["completed", "incomplete"]},
            "summary": {"type": "string", "description": "本次任务的最终结果或阶段进展摘要"},
            "references": {"type": "array", "items": {"type": "string"}, "description": "关键工具调用或核验证据 ID（纯分析可为空）"},
            "remaining": {"type": "array", "items": {"type": "string"}, "description": "status 为 incomplete 时说明遗留或阻塞项"},
        },
        "required": ["status", "summary"],
        "additionalProperties": False,
    }

    for name, handler, description, parameters in (
        ("task_state_update", update_notes, "更新本轮任务笔记（含可选方案决策 decisions 与未决问题 openQuestions）、交付要求 requirements 或登记用户明确要求的必须文件 deliverables", {"type": "object", "properties": {"state": _NOTE_SCHEMA, "deliverables": deliverables.SCHEMA, "requirements": _REQUIREMENTS_SCHEMA}, "additionalProperties": False}),
        ("todo_update", update_todos, "创建或实时更新当前任务的 Todo 步骤清单与进度；按已有 id 更新状态时可省略 title", _TODO_SCHEMA),
        ("plan_submit", submit_plan, "在 Plan 或 Craft 模式下使用：提交结构化执行计划（Plan 模式等待用户确认，Craft 模式自动批准并进入分步执行与重规划验收）", _PLAN_SCHEMA),
        ("completion_submit", submit_completion, "在 Craft 模式结束前显式提交任务最终结构化结果（completed 或 incomplete）及证据引用", _COMPLETION_SCHEMA),
    ):
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler)
