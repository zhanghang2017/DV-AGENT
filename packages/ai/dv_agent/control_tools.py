"""Explicit state-machine and user-interaction control tools."""

from __future__ import annotations

import asyncio
import copy

from .capability_contracts import get_active_scope_targets
from .context import now
from .errors import AppError
from .plan_control_tools import register_plan_control_tools
from .research_intent import normalize_public_origin
from .uncertain_action_tools import register_uncertain_action_tools


def _collect_trusted_resource_ids(run: dict | None) -> set[str]:
    """Collect resource IDs traceable to trusted tool observations, host state, deliverables, candidates, or prior constraints."""
    if not isinstance(run, dict):
        return set()
    trusted: set[str] = set()
    for key in ("trustedResourceIds", "trustedCandidateTargets"):
        for raw in run.get(key) or []:
            if isinstance(raw, str) and raw.strip():
                trusted.add(raw.strip())
    for item in run.get("deliverables") or []:
        if isinstance(item, dict) and isinstance(item.get("filename"), str) and item["filename"].strip():
            from .workspace_tools import _normalize_artifact_name

            norm = _normalize_artifact_name(item["filename"])
            if norm:
                trusted.add(f"workspace:{norm}")
    facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
    for res in facts.get("resources") or []:
        if isinstance(res, dict) and res.get("trustedTarget") is True and res.get("callId"):
            rid = res.get("resourceId")
            if isinstance(rid, str) and rid.strip():
                trusted.add(rid.strip())
    trusted.update(get_active_scope_targets(run) or ())
    return trusted


def _normalize_ask_questions(args: dict, *, run: dict | None = None) -> list[dict]:
    """Normalize single-question or multi-question `ask_user` arguments into a validated list."""
    if not isinstance(args, dict):
        raise AppError("ask_user 参数必须是对象", "INVALID_ARGUMENT")
    if "questions" in args:
        raw_questions = args.get("questions")
        if not isinstance(raw_questions, list) or not (1 <= len(raw_questions) <= 4):
            raise AppError("ask_user 的 questions 必须包含 1 到 4 个问题", "INVALID_ARGUMENT")
    else:
        raw_questions = [args]

    normalized = []
    seen_q_ids = set()
    for q_idx, raw_q in enumerate(raw_questions):
        if not isinstance(raw_q, dict) or not isinstance(raw_q.get("question"), str) or not raw_q["question"].strip():
            raise AppError("ask_user 每个问题都需要非空 question", "INVALID_ARGUMENT")
        qid = str(raw_q.get("id") or f"q_{q_idx + 1}").strip()
        if not qid or qid in seen_q_ids:
            raise AppError("ask_user 问题 id 不能重复或为空", "INVALID_ARGUMENT")
        seen_q_ids.add(qid)

        raw_options = raw_q.get("options")
        if not isinstance(raw_options, list) or not (2 <= len(raw_options) <= 8):
            raise AppError("ask_user 每个问题需要 2 到 8 个选项", "INVALID_ARGUMENT")
        options = []
        seen_opt_ids = set()
        for o_idx, opt in enumerate(raw_options):
            if isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip():
                oid = str(opt.get("id") or f"opt_{o_idx + 1}").strip()
                if not oid or oid in seen_opt_ids:
                    raise AppError("ask_user 选项 id 不能重复或为空", "INVALID_ARGUMENT")
                seen_opt_ids.add(oid)
                item = {"id": oid, "label": opt["label"].strip()}
                if isinstance(opt.get("description"), str) and opt["description"].strip():
                    item["description"] = opt["description"].strip()
                preference = opt.get("webSources")
                if preference is not None:
                    sources = preference.get("urls") if isinstance(preference, dict) else None
                    if (not isinstance(sources, list) or not 1 <= len(sources) <= 12
                            or preference.get("mode") not in ("prefer", "only")
                            or not all(normalize_public_origin(source) for source in sources)
                            or raw_q.get("multiSelect")):
                        raise AppError("网页来源选项需要单选及有效的来源范围", "INVALID_ARGUMENT")
                    item["webSources"] = {"mode": preference["mode"], "urls": sources}
                    scope_label = "仅限" if preference["mode"] == "only" else "优先"
                    item["description"] = f"{item.get('description', '')} {scope_label} {' · '.join(sources)}".strip()
                target = opt.get("documentTarget")
                if target is not None:
                    if not isinstance(target, dict) or target.get("format") not in ("docx", "xlsx", "pptx", "pdf"):
                        raise AppError("documentTarget 必须指定有效文档格式", "INVALID_ARGUMENT")
                    fmt = target["format"]
                    filename = target.get("filename")
                    if filename is not None and (not isinstance(filename, str) or not filename.strip()
                            or len(filename) > 150 or any(ord(c) < 32 for c in filename)
                            or any(c in filename for c in '/\\:*?"<>|')
                            or not filename.strip().casefold().endswith(f".{fmt}")):
                        raise AppError("documentTarget 文件名必须与格式匹配", "INVALID_ARGUMENT")
                    item["documentTarget"] = {"format": fmt}
                    if filename is not None:
                        item["documentTarget"]["filename"] = filename.strip()
                    detail = filename.strip() if filename else "自动命名"
                    item["description"] = f"{item.get('description', '')} 确认写入 {fmt.upper()} 文档（{detail}）".strip()
                targets = opt.get("documentTargets")
                if targets is not None:
                    if not isinstance(targets, list) or not (1 <= len(targets) <= 6):
                        raise AppError("documentTargets 必须是 1 到 6 项的数组", "INVALID_ARGUMENT")
                    norm_targets = []
                    for t_item in targets:
                        if not isinstance(t_item, dict) or t_item.get("format") not in ("docx", "xlsx", "pptx", "pdf"):
                            raise AppError("documentTargets 每项必须指定有效文档格式", "INVALID_ARGUMENT")
                        fmt = t_item["format"]
                        filename = t_item.get("filename")
                        if filename is not None and (not isinstance(filename, str) or not filename.strip()
                                or len(filename) > 150 or any(ord(c) < 32 for c in filename)
                                or any(c in filename for c in '/\\:*?"<>|')
                                or not filename.strip().casefold().endswith(f".{fmt}")):
                            raise AppError("documentTargets 文件名必须与格式匹配", "INVALID_ARGUMENT")
                        entry = {"format": fmt}
                        if filename is not None:
                            entry["filename"] = filename.strip()
                        norm_targets.append(entry)
                    item["documentTargets"] = norm_targets
                raw_allowed = opt.get("allowedTargetIds")
                if raw_allowed is not None:
                    if not isinstance(raw_allowed, list) or not (1 <= len(raw_allowed) <= 50):
                        raise AppError("allowedTargetIds 必须是 1 到 50 项的非空字符串数组", "INVALID_ARGUMENT")
                    norm_allowed: list[str] = []
                    for tid in raw_allowed:
                        if not isinstance(tid, str) or not tid.strip() or len(tid.strip()) > 200:
                            raise AppError("allowedTargetIds 每项必须为非空字符串（不超过 200 字符）", "INVALID_ARGUMENT")
                        clean_tid = tid.strip()
                        if clean_tid not in norm_allowed:
                            norm_allowed.append(clean_tid)
                    if run is not None:
                        trusted_ids = _collect_trusted_resource_ids(run)
                        untrusted = [tid for tid in norm_allowed if tid not in trusted_ids]
                        if untrusted:
                            raise AppError(
                                f"allowedTargetIds 包含未追溯到可信工具或宿主资源的标识：{', '.join(untrusted)}",
                                "INVALID_ARGUMENT",
                            )
                    item["allowedTargetIds"] = norm_allowed
                    visible_copy = f"{item['label']} {item.get('description', '')}"
                    if not all(tid in visible_copy for tid in norm_allowed):
                        scope_desc = f"允许操作范围：{'、'.join(norm_allowed)}"
                        item["description"] = f"{item.get('description', '')} {scope_desc}".strip()
                options.append(item)
            else:
                raise AppError("每个选项必须包含非空 id 与 label", "INVALID_ARGUMENT")

        q_item = {
            "id": qid,
            "question": raw_q["question"].strip(),
            "options": options,
            "multiSelect": bool(raw_q.get("multiSelect", False)),
            "allowCustom": bool(raw_q.get("allowCustom", True)),
        }
        if isinstance(raw_q.get("header"), str) and raw_q["header"].strip():
            q_item["header"] = raw_q["header"].strip()
        normalized.append(q_item)
    return normalized


async def handle_ask_user(session, args):
    """Handle `ask_user` structured single- or multi-question interaction with the user."""
    running = getattr(session, "running", None)
    questions = _normalize_ask_questions(args, run=running if isinstance(running, dict) else None)
    if sum(any("webSources" in option for option in q["options"]) for q in questions) > 1:
        raise AppError("每次问询最多包含一个来源范围问题", "INVALID_ARGUMENT")
    scoped_questions = [q for q in questions if any(o.get("allowedTargetIds") for o in q["options"])]
    if len(scoped_questions) > 1 or (scoped_questions and (running or {}).get("parentRunId")):
        raise AppError("仅主任务可在一次问询中确认一个操作范围", "INVALID_ARGUMENT")
    res = await session.wait_interaction("ask_user", {"questions": questions})
    if res.get("cancelled"):
        if not res.get("skipStep"):
            raise asyncio.CancelledError()
        return {"answered": False, "cancelled": True, "skipped": True}

    raw_answers = res.get("answers")
    answer_by_id: dict[str, dict] = {}
    if isinstance(raw_answers, list):
        for idx, item in enumerate(raw_answers):
            if isinstance(item, dict):
                qid = str(item.get("questionId") or item.get("id") or (questions[idx]["id"] if idx < len(questions) else "")).strip()
                if qid:
                    answer_by_id[qid] = item
    elif isinstance(raw_answers, dict):
        for qid, item in raw_answers.items():
            if isinstance(item, dict):
                answer_by_id[str(qid)] = item
    elif len(questions) == 1:
        answer_by_id[questions[0]["id"]] = {
            "selectedIds": res.get("selectedIds") or [],
            "customText": res.get("customText") or "",
        }

    answers = []
    selected_sources = []
    selected_documents = []
    any_input = False
    for q in questions:
        qid = q["id"]
        valid_ids = {o["id"] for o in q["options"]}
        label_map = {o["id"]: o["label"] for o in q["options"]}
        raw_ans = answer_by_id.get(qid, {})
        sel_ids = [str(s) for s in (raw_ans.get("selectedIds") or []) if str(s) in valid_ids]
        if not q["multiSelect"]:
            sel_ids = sel_ids[:1]
        c_text = str(raw_ans.get("customText") or "") if q["allowCustom"] else ""
        if sel_ids or c_text.strip():
            any_input = True
        selected_sources.extend(o["webSources"] for o in q["options"] if o["id"] in sel_ids and "webSources" in o)
        for o in q["options"]:
            if o["id"] not in sel_ids:
                continue
            if "documentTarget" in o and isinstance(o["documentTarget"], dict):
                selected_documents.append(o["documentTarget"])
            if "documentTargets" in o and isinstance(o["documentTargets"], list):
                selected_documents.extend(t for t in o["documentTargets"] if isinstance(t, dict))
        if not any("documentTarget" in o or "documentTargets" in o for o in q["options"] if o["id"] in sel_ids):
            from .workspace_tools import _requested_document_targets
            selected_text = " ".join([*(label_map[sid] for sid in sel_ids), c_text]).strip()
            if selected_text:
                parsed_targets = _requested_document_targets(f"生成 {selected_text}")
                selected_documents.extend(parsed_targets)
        answers.append({
            "id": qid,
            "question": q["question"],
            "selectedIds": sel_ids,
            "selectedLabels": [label_map[sid] for sid in sel_ids],
            "customText": c_text,
        })

    if not any_input:
        return {"answered": False, "cancelled": True}
    if session.running is not None:
        session.running["askUserCount"] = int(session.running.get("askUserCount") or 0) + 1
        task_state = session.running.get("taskState")
        if not isinstance(task_state, dict):
            from .execution import empty_notes
            task_state = empty_notes()
            session.running["taskState"] = task_state
        decisions = task_state.get("decisions")
        if not isinstance(decisions, list):
            decisions = []
            task_state["decisions"] = decisions
        session.running.setdefault("confirmedConstraints", [])
        run_profile_id = str(session.running.get("profileId") or "")
        run_workspace_key = str(session.running.get("workspaceId") or session.running.get("workspacePath") or "")
        question_by_id = {q["id"]: q for q in questions}
        for ans in answers:
            labels = [str(lbl).strip() for lbl in (ans.get("selectedLabels") or []) if str(lbl).strip()]
            custom = str(ans.get("customText") or "").strip()
            choice_parts = [*labels, *([custom] if custom else [])]
            choice_text = "；".join(choice_parts)[:300]
            if not choice_text:
                continue
            q_def = question_by_id.get(ans["id"], {})
            allowed_targets: list[str] = []
            for opt in q_def.get("options") or []:
                if opt.get("id") not in (ans.get("selectedIds") or []):
                    continue
                raw_tids = opt.get("allowedTargetIds")
                if isinstance(raw_tids, list):
                    for tid in raw_tids:
                        if isinstance(tid, str) and tid.strip() and tid.strip() not in allowed_targets:
                            allowed_targets.append(tid.strip())
            entry = {
                "source": "ask_user",
                "questionId": ans["id"],
                "question": str(ans.get("question") or "")[:300],
                "choice": choice_text,
                "rationale": f"用户通过 ask_user 确认：{str(ans.get('question') or ans['id'])[:180]}",
                "selectedIds": list(ans.get("selectedIds") or []),
                "selectedLabels": labels,
                **({"customText": custom[:300]} if custom else {}),
                **({"allowedTargetIds": allowed_targets} if allowed_targets else {}),
            }
            if allowed_targets:
                session.running["confirmedConstraints"] = [{
                    **copy.deepcopy(entry), "profileId": run_profile_id, "workspaceKey": run_workspace_key,
                    "confirmedAt": now(),
                }]
            decisions.append(entry)
        if len(decisions) > 30:
            del decisions[:-30]

    result = {
        "answered": True,
        "cancelled": False,
        "answers": answers,
    }
    if selected_sources and session.running and hasattr(session, "host"):
        preference = selected_sources[-1]
        await session.host("research.preference", {
            "runId": session.running["runId"], "mode": preference["mode"], "sources": preference["urls"],
        })
        session.running["webSourcePreference"] = preference
        result["webSources"] = preference
    if selected_documents and session.running is not None:
        confirmed = session.running.setdefault("confirmedDocumentTargets", [])
        for target in selected_documents:
            if target not in confirmed:
                confirmed.append(copy.deepcopy(target))
        from . import deliverables
        existing = list(session.running.get("deliverables") or [])
        merged = list(existing)
        existing_ids = {item["id"] for item in merged if isinstance(item, dict) and "id" in item}
        for idx, target in enumerate(confirmed):
            fmt = str(target.get("format") or "").strip().lower().lstrip(".")
            if not fmt:
                continue
            fname = str(target.get("filename") or "").strip()
            item_id = f"doc_{fmt}_{idx + 1}"
            if fname:
                already = any(isinstance(d, dict) and d.get("filename") == fname for d in merged)
            else:
                already = any(isinstance(d, dict) and d.get("extension") == f".{fmt}" for d in merged)
            if already:
                continue
            while item_id in existing_ids:
                item_id = f"{item_id}_x"
            existing_ids.add(item_id)
            entry = {
                "id": item_id,
                "requirement": f"生成并提交 {fname or fmt.upper()} 交付文件",
                "required": True,
                "extension": f".{fmt}",
                **({"filename": fname} if fname else {}),
            }
            merged.append(entry)
        if merged and len(merged) != len(existing):
            deliverables.apply(session.running, merged, require_clarification=False)
        result["documentTargets"] = selected_documents
    if len(answers) == 1:
        result["selectedIds"] = answers[0]["selectedIds"]
        result["selectedLabels"] = answers[0]["selectedLabels"]
        result["customText"] = answers[0]["customText"]
    return result


_ASK_QUESTION_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "可选问题标识，同一批内唯一"},
        "header": {"type": "string", "description": "简短维度标签（如“指标范围”“时间粒度”），建议不超过 12 字"},
        "question": {"type": "string", "description": "需要用户确认的完整问题"},
        "options": {
            "type": "array",
            "minItems": 2,
            "maxItems": 8,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "label": {"type": "string"},
                    "description": {"type": "string"},
                    "documentTarget": {
                        "type": "object",
                        "properties": {
                            "format": {"enum": ["docx", "xlsx", "pptx", "pdf"]},
                            "filename": {"type": "string"},
                        },
                        "required": ["format"],
                        "additionalProperties": False,
                        "description": "选择此项即确认写入指定格式的文档，可选文件名",
                    },
                    "documentTargets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 6,
                        "items": {
                            "type": "object",
                            "properties": {
                                "format": {"enum": ["docx", "xlsx", "pptx", "pdf"]},
                                "filename": {"type": "string"},
                            },
                            "required": ["format"],
                            "additionalProperties": False,
                        },
                        "description": "选择此项即确认写入多个指定格式的文档（如组合交付）",
                    },
                    "webSources": {
                        "type": "object",
                        "properties": {
                            "mode": {"enum": ["prefer", "only"]},
                            "urls": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string"}},
                        },
                        "required": ["mode", "urls"],
                        "additionalProperties": False,
                        "description": "仅用于单选来源偏好，prefer 表示优先，only 表示仅限",
                    },
                    "allowedTargetIds": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "items": {"type": "string"},
                        "description": "可选：选择此项后确认允许操作的资源范围标识列表（必须来自可信工具或宿主提供的资源信息）",
                    },
                },
                "required": ["id", "label"],
                "additionalProperties": False,
            },
        },
        "multiSelect": {"type": "boolean", "description": "该题是否允许多选，默认 false"},
        "allowCustom": {"type": "boolean", "description": "该题是否允许用户输入自定义补充说明，默认 true"},
    },
    "required": ["question", "options"],
    "additionalProperties": False,
}

_ASK_USER_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "description": "1 到 4 个相互正交的确认问题，将在同一张确认卡片中一次性呈现给用户",
            "items": _ASK_QUESTION_ITEM_SCHEMA,
        },
    },
    "required": ["questions"],
    "additionalProperties": False,
}


def register_control_tools(registry, session, run: dict) -> None:
    """Register explicit control contract tools (notes, todos, plan, verification, ask_user)."""
    register_plan_control_tools(registry, session, run)
    register_uncertain_action_tools(registry, session, run, ask_user_handler=handle_ask_user)
    registry.register(
        {
            "type": "function",
            "function": {
                "name": "ask_user",
                "description": "向用户发起结构化确认（支持单次 1 到 4 个独立单选或多选问题），用于一次性收口影响执行的不确定要求",
                "parameters": _ASK_USER_SCHEMA,
            },
        },
        lambda args: handle_ask_user(session, args),
    )
