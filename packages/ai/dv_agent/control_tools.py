"""Explicit state-machine and user-interaction control tools."""

from __future__ import annotations

import asyncio
import copy

from . import deliverables
from .browser_state import browser_block_reason
from .context import now
from .errors import AppError
from .execution import empty_notes, validate_notes
from .state_machine import resolve_mode_policy
from .research_intent import normalize_public_origin
from .uncertain_actions import find_candidate_evidence_calls, verify_evidence_for_action


def _normalize_ask_questions(args: dict) -> list[dict]:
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
    questions = _normalize_ask_questions(args)
    if sum(any("webSources" in option for option in q["options"]) for q in questions) > 1:
        raise AppError("每次问询最多包含一个来源范围问题", "INVALID_ARGUMENT")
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
    if len(answers) == 1:
        result["selectedIds"] = answers[0]["selectedIds"]
        result["selectedLabels"] = answers[0]["selectedLabels"]
        result["customText"] = answers[0]["customText"]
    return result


def register_control_tools(registry, session, run: dict) -> None:
    """Register explicit control contract tools (notes, todos, plan, verification, ask_user)."""

    async def read_notes(_args):
        return {
            "current": copy.deepcopy(run["taskState"]),
            "previous": copy.deepcopy(run.get("previousTaskState")),
        }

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
        if not isinstance(raw_todos, list) or len(raw_todos) > 50:
            raise AppError("todos 必须为最多 50 项的数组", "INVALID_ARGUMENT")
        existing = run.get("todos") or []
        existing_by_id = {t["id"]: t for t in existing if isinstance(t, dict) and t.get("id")}
        normalized = []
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
            valid_refs = {
                t["id"]
                for t in session.context.chat.get("traces", [])
                if t.get("invocationStatus") == "succeeded"
            }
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
        run["todos"] = normalized
        run["_lastTodoUpdateToolCalls"] = int((run.get("metrics") or {}).get("toolCalls") or 0)
        task_state = run.get("taskState")
        if isinstance(task_state, dict) and normalized:
            task_state["completed"] = [t["title"] for t in normalized if t["status"] == "done"]
            task_state["pending"] = [t["title"] for t in normalized if t["status"] == "pending"]
            task_state["currentStep"] = next((t["title"] for t in normalized if t["status"] == "in_progress"), "")
        await session.checkpoint()
        return {"ok": True, "count": len(normalized)}

    async def submit_verification(args):
        zone_id = args.get("zoneId")
        compare_trace_id = args.get("compareTraceId")
        is_zone_verify = isinstance(zone_id, str) and bool(zone_id.strip())
        if not is_zone_verify and run.get("graphNode") != "verify_node":
            raise AppError("仅可在验收阶段提交全局验收结果（区域验收请传 zoneId）", "TOOL_NOT_ALLOWED")
        if is_zone_verify and run.get("graphNode") not in {"craft_node", "executor_node", "verify_node"}:
            raise AppError("当前执行阶段不允许提交区域验收", "TOOL_NOT_ALLOWED")
        if type(args.get("passed")) is not bool or not isinstance(args.get("summary"), str) or not args["summary"].strip():
            raise AppError("验收结果须包含 passed 和非空 summary", "INVALID_ARGUMENT")
        refs = args.get("references")
        traces = session.context.chat.get("traces", [])
        last_change = max(
            (
                i
                for i, t in enumerate(traces)
                if t.get("runId") == run["runId"] and registry.classifications.get(t.get("name")) in {"side_effect", "unknown"}
            ),
            default=-1,
        )
        valid_list = [
            t["id"]
            for i, t in enumerate(traces)
            if i > last_change
            and t.get("runId") == run["runId"]
            and t.get("invocationStatus") == "succeeded"
            and registry.classifications.get(t.get("name")) == "readonly"
            and t.get("name") != "parallel_tasks"
        ]
        valid = set(valid_list)
        if args["passed"] and not valid:
            raise AppError(
                "当前在最后一次页面/副作用操作之后尚无成功的只读核实调用，请先调用只读工具核实结果，再引用该次工具调用 ID 作为 references 提交",
                "INVALID_ARGUMENT",
            )
        if not isinstance(refs, list) or not all(isinstance(ref, str) and ref in valid for ref in refs):
            sample_ids = ", ".join(valid_list[-5:]) if valid_list else "请先调用只读核实工具获取工具调用 ID"
            raise AppError(
                f"references 必须引用本轮最后一次副作用操作之后成功的只读工具调用 id（例如：{sample_ids}）",
                "INVALID_ARGUMENT",
            )
        if args["passed"] and not refs:
            raise AppError("验收通过必须提供工具证据引用", "INVALID_ARGUMENT")
        if is_zone_verify or compare_trace_id is not None:
            if not isinstance(compare_trace_id, str) or not compare_trace_id.strip():
                raise AppError("区域视觉验收必须提供有效的 compareTraceId", "INVALID_ARGUMENT")
            ev = session.visual_compares.get(compare_trace_id)
            if not ev:
                raise AppError("未找到对应的视觉对比证据 compareTraceId，请先调用 browser_visual_compare", "INVALID_ARGUMENT")
            if ev.get("status") != "compared":
                raise AppError("不可使用 unverified 或失败的比较证据提交验收", "INVALID_ARGUMENT")
            vs = run.get("visualState")
            if not isinstance(vs, dict):
                raise AppError("当前缺少活跃的 visualState", "INVALID_STATE")
            if ev.get("pageKey") != vs.get("pageKey") or ev.get("pageRevision") != vs.get("pageRevision"):
                raise AppError("视觉对比证据来自其他页面或已过期的页面版本，请重新对比", "INVALID_ARGUMENT")
            if ev.get("implRevision") != vs.get("implRevision"):
                raise AppError("页面已发生修改（implRevision 已变化），请重新调用 browser_visual_compare 对比后再提交验收", "INVALID_ARGUMENT")
            req_ref_id = args.get("referenceId")
            req_ref_ver = args.get("referenceVersion")
            if (req_ref_id and req_ref_id != ev.get("referenceId")) or (req_ref_ver and req_ref_ver != ev.get("referenceVersion")):
                raise AppError("验收绑定与 compareTraceId 的参考图版本不一致", "INVALID_ARGUMENT")
            if is_zone_verify and zone_id != "__full_page__":
                cur_zone_rev = (vs.get("zoneRevisions") or {}).get(zone_id, 0)
                if ev.get("zoneRevision") != cur_zone_rev:
                    raise AppError("该区域在对比后已发生修改，请重新调用 browser_visual_compare 对比", "INVALID_ARGUMENT")
            if args["passed"]:
                vs["active"] = True
                if zone_id == "__full_page__":
                    vs["fullPageVerifiedRevision"] = vs.get("implRevision", 0)
                elif is_zone_verify:
                    vs.setdefault("verifiedZones", {})[zone_id] = {
                        "referenceId": ev["referenceId"],
                        "referenceVersion": ev["referenceVersion"],
                        "implRevision": ev["implRevision"],
                        "zoneRevision": ev["zoneRevision"],
                        "compareTraceId": compare_trace_id,
                        "verifiedAt": now(),
                    }
        if not is_zone_verify or zone_id == "__full_page__":
            run["verification"] = {"passed": args["passed"], "summary": args["summary"].strip(), "references": refs}
        await session.checkpoint()
        return {"ok": True, **({"zoneId": zone_id} if is_zone_verify else {})}

    async def resolve_uncertain_action(args):
        if not isinstance(args, dict):
            raise AppError("uncertain_action_resolve 参数必须为对象", "INVALID_ARGUMENT")
        action_id = str(args.get("actionId") or "").strip()
        conclusion = str(args.get("conclusion") or "").strip()
        evidence_call_id = str(args.get("evidenceCallId") or "").strip()
        if not action_id or conclusion not in {"applied", "not_applied", "reauthorize"}:
            raise AppError("需提供有效 actionId 及 conclusion（applied / not_applied / reauthorize）", "INVALID_ARGUMENT")

        unresolved = run.get("unresolvedUncertainActions") or []
        action = next((item for item in unresolved if isinstance(item, dict) and item.get("id") == action_id), None)

        if conclusion == "reauthorize":
            target_fp = ""
            if action and action.get("fingerprint"):
                target_fp = str(action["fingerprint"])
            else:
                resolved_map = run.get("resolvedUncertainActions") or {}
                prev_info = resolved_map.get(action_id)
                if isinstance(prev_info, dict):
                    target_fp = str(prev_info.get("fingerprint") or "")
            if not target_fp or target_fp not in set(run.get("appliedActionFingerprints") or []):
                raise AppError("仅可对已确认生效并被防重锁定的操作申请重新授权", "INVALID_ARGUMENT")
            ask_res = await handle_ask_user(session, {
                "question": f"操作 {action_id} 此前已确认生效。是否明确授权再次执行该操作？",
                "options": [
                    {"id": "reauthorize", "label": "授权再次执行该操作"},
                    {"id": "cancel", "label": "取消（保持防重复锁定）"},
                ],
                "multiSelect": False,
                "allowCustom": False,
            })
            selected = ask_res.get("selectedIds") or []
            if ask_res.get("cancelled") or not ask_res.get("answered") or selected != ["reauthorize"]:
                return {"ok": False, "reauthorized": False, "actionId": action_id, "status": "kept_locked"}
            reauth = run.setdefault("reauthorizedFingerprints", [])
            if target_fp not in reauth:
                reauth.append(target_fp)
            await session.checkpoint()
            return {"ok": True, "reauthorized": True, "actionId": action_id}

        if not action:
            raise AppError(f"未找到待核实的未知操作 {action_id}", "INVALID_ARGUMENT")

        via = "evidence"
        traces = session.context.chat.get("traces", [])
        last_url = str((getattr(session.browser_state, "last_known_url", "") if hasattr(session, "browser_state") else "") or "")
        if evidence_call_id:
            evidence_trace = next((t for t in traces if isinstance(t, dict) and t.get("id") == evidence_call_id), None)
            ok, err_msg = verify_evidence_for_action(action, evidence_trace, run, registry, last_known_url=last_url)
            if not ok:
                candidates = find_candidate_evidence_calls(action, traces, run, registry, last_known_url=last_url)
                if candidates:
                    err_msg = f"{err_msg}；当前可用的只读证据调用 ID：{', '.join(candidates)}"
                raise AppError(err_msg, "INVALID_ARGUMENT")
        else:
            declined = run.setdefault("_declinedUncertainConfirmations", [])
            if action_id in declined:
                candidates = find_candidate_evidence_calls(action, traces, run, registry, last_known_url=last_url)
                hint = (
                    f"；若已有匹配的只读核查调用，请传入 evidenceCallId（例如：{', '.join(candidates)}）"
                    if candidates
                    else "；请仅使用只读工具或直接向用户说明当前锁定状态后结束本轮"
                )
                raise AppError(
                    f"用户本轮已选择暂不解除操作 {action_id} 的锁定，禁止重复发起人工确认{hint}",
                    "UNCERTAIN_CONFIRMATION_DECLINED",
                )
            via = "user_confirmation"
            summary_label = f"{action.get('name') or '未知工具'}"
            if action.get("detail"):
                summary_label += f"（{str(action['detail'])[:80]}）"
            ask_res = await handle_ask_user(session, {
                "question": f"请确认上轮中断的未知操作 {summary_label}（ID: {action_id}）是否已经生效：",
                "options": [
                    {"id": "applied", "label": "确认已生效（解除锁定，禁止自动重复提交）"},
                    {"id": "not_applied", "label": "确认未生效（解除锁定，允许重新尝试）"},
                    {"id": "cancel", "label": "暂不解除 / 保持锁定"},
                ],
                "multiSelect": False,
                "allowCustom": False,
            })
            selected = ask_res.get("selectedIds") or []
            if ask_res.get("cancelled") or not ask_res.get("answered") or len(selected) != 1 or selected[0] not in {"applied", "not_applied"}:
                if action_id not in declined:
                    declined.append(action_id)
                return {"ok": False, "resolved": False, "actionId": action_id, "status": "kept_locked"}
            conclusion = selected[0]

        run["unresolvedUncertainActions"] = [
            item for item in unresolved if not (isinstance(item, dict) and item.get("id") == action_id)
        ]
        fp = str(action.get("fingerprint") or "")
        run.setdefault("resolvedUncertainActions", {})[action_id] = {
            "conclusion": conclusion,
            "resolvedAt": now(),
            "evidenceCallId": evidence_call_id or None,
            "fingerprint": fp,
            "via": via,
        }
        if conclusion == "applied" and fp:
            applied = run.setdefault("appliedActionFingerprints", [])
            if fp not in applied:
                applied.append(fp)
        await session.checkpoint()
        return {
            "ok": True,
            "resolved": True,
            "actionId": action_id,
            "conclusion": conclusion,
            "via": via,
            "remainingCount": len(run["unresolvedUncertainActions"]),
        }

    async def submit_plan(args):
        if not isinstance(args, dict) or not isinstance(args.get("summary"), str) or not args["summary"].strip():
            raise AppError("plan_submit 需要非空 summary", "INVALID_ARGUMENT")
        raw_steps = args.get("steps")
        if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 30):
            raise AppError("steps 必须为包含 1 到 30 步的数组", "INVALID_ARGUMENT")
        steps = []
        for idx, step in enumerate(raw_steps):
            if isinstance(step, str) and step.strip():
                steps.append({"id": str(idx + 1), "title": step.strip()})
            elif isinstance(step, dict) and isinstance(step.get("title"), str) and step["title"].strip():
                steps.append({"id": str(step.get("id") or (idx + 1)), "title": step["title"].strip()})
            else:
                raise AppError("每个步骤必须包含非空标题", "INVALID_ARGUMENT")
        is_replanning = (run.get("plan") or {}).get("status") == "replanning"
        policy = resolve_mode_policy(run.get("mode"))
        sources = args.get("researchOrigins")
        exact_urls = args.get("researchUrls")
        if exact_urls is not None:
            if (sources is None or not isinstance(exact_urls, list) or not 1 <= len(exact_urls) <= 12
                    or not all(normalize_public_origin(url) for url in exact_urls)):
                raise AppError("指定网页范围需要 1–12 个公开 URL 和对应来源网站", "INVALID_ARGUMENT")
        if sources is not None:
            from urllib.parse import urlsplit
            if not isinstance(sources, list) or not 1 <= len(sources) <= 12:
                raise AppError("公开调研需要在确认计划中指定 1–12 个来源网站", "INVALID_ARGUMENT")
            origins = []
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
            plan_details["deliverables"] = proposed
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

    note_schema = {
        "type": "object",
        "properties": {
            key: {"type": "string"} if key in ("goal", "currentStep") else {"type": "array", "items": {"type": "string"}}
            for key in empty_notes()
        },
        "required": list(empty_notes()),
        "additionalProperties": False,
    }
    note_schema["properties"]["references"]["description"] = (
        "仅填写已有工具调用的 tool_call_id，不是业务对象 ID；没有需要引用的调用时填写空数组。"
    )
    todo_schema = {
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
    plan_schema = {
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
    ask_question_item_schema = {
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
    ask_user_schema = {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "description": "1 到 4 个相互正交的确认问题，将在同一张确认卡片中一次性呈现给用户",
                "items": ask_question_item_schema,
            },
        },
        "required": ["questions"],
        "additionalProperties": False,
    }
    verification_schema = {
        "type": "object",
        "properties": {
            "passed": {"type": "boolean"},
            "summary": {"type": "string"},
            "references": {"type": "array", "items": {"type": "string", "description": "成功的只读工具调用 ID"}},
            "zoneId": {"type": "string", "description": "可选：区域 ID（整页终验传 __full_page__）"},
            "compareTraceId": {"type": "string", "description": "可选：browser_visual_compare 返回的 compareTraceId"},
            "referenceId": {"type": "string"},
            "referenceVersion": {"type": "string"},
        },
        "required": ["passed", "summary", "references"],
        "additionalProperties": False,
    }

    uncertain_resolve_schema = {
        "type": "object",
        "properties": {
            "actionId": {"type": "string", "description": "待核实未知操作的 call id"},
            "conclusion": {
                "type": "string",
                "enum": ["applied", "not_applied", "reauthorize"],
                "description": "核实结论：applied（已生效，保留防重指纹）、not_applied（未生效，允许重试）、reauthorize（申请用户授权再次执行已生效操作）",
            },
            "evidenceCallId": {"type": "string", "description": "可选：本次恢复后成功执行的对应只读核查工具调用 id；缺少可靠自动核查适配器或历史记录缺目标信息时可省略以发起人工确认"},
            "reason": {"type": "string", "description": "可选：核实说明"},
        },
        "required": ["actionId", "conclusion"],
        "additionalProperties": False,
    }

    for name, handler, description, parameters in (
        ("task_state_update", update_notes, "更新本轮任务笔记或登记用户明确要求的必须文件 deliverables", {"type": "object", "properties": {"state": note_schema, "deliverables": deliverables.SCHEMA}, "additionalProperties": False}),
        ("verification_submit", submit_verification, "提交结构化验收结论；passed=true 时 references 须填写本轮最后一次副作用操作之后成功的只读工具调用 ID；区域视觉验收需提供 zoneId 与 compareTraceId", verification_schema),
        ("todo_update", update_todos, "创建或实时更新当前任务的 Todo 步骤清单与进度；按已有 id 更新状态时可省略 title", todo_schema),
        ("plan_submit", submit_plan, "在 Plan 或 Craft 模式下使用：提交结构化执行计划（Plan 模式等待用户确认，Craft 模式自动批准并进入分步执行与重规划验收）", plan_schema),
        ("ask_user", lambda args: handle_ask_user(session, args), "向用户发起结构化确认（支持单次 1 到 4 个独立单选或多选问题），用于一次性收口影响执行的不确定要求", ask_user_schema),
        ("uncertain_action_resolve", resolve_uncertain_action, "逐项核实并解除上轮中断遗留的未知写操作锁定：提供本次恢复后匹配目标的只读证据 call_id 进行自动核实，或省略 evidenceCallId 发起结构化人工确认。", uncertain_resolve_schema),
    ):
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler)
