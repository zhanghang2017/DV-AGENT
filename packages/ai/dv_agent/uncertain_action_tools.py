"""Verification and uncertain-action resolution control tools."""

from __future__ import annotations

from .context import now
from .errors import AppError
from .uncertain_actions import find_candidate_evidence_calls, verify_evidence_for_action
from .visual_compare import get_visual_state

_VERIFICATION_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "summary": {"type": "string"},
        "references": {"type": "array", "items": {"type": "string", "description": "成功的只读工具调用 ID"}},
        "zoneId": {"type": "string", "description": "可选：区域 ID（整页终验传 __full_page__）"},
        "tabId": {"type": "string", "description": "可选：验收目标标签页 ID（默认使用当前任务标签页）"},
        "compareTraceId": {"type": "string", "description": "可选：browser_visual_compare 返回的 compareTraceId"},
        "referenceId": {"type": "string"},
        "referenceVersion": {"type": "string"},
    },
    "required": ["passed", "summary", "references"],
    "additionalProperties": False,
}

_UNCERTAIN_RESOLVE_SCHEMA = {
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


def register_uncertain_action_tools(registry, session, run: dict, *, ask_user_handler) -> None:
    """Register `verification_submit` and `uncertain_action_resolve` tools."""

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
            req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
            target_tab_id = req_tab_id or (str(run.get("tabId") or "").strip())
            vs = get_visual_state(run, target_tab_id or None, create=False)
            if not isinstance(vs, dict):
                raise AppError("当前缺少活跃的 visualState", "INVALID_STATE")
            ev_tab_id = str(ev.get("tabId") or "").strip()
            vs_tab_id = str(vs.get("tabId") or "").strip()
            if (target_tab_id and ev_tab_id and ev_tab_id != target_tab_id) or (ev_tab_id != vs_tab_id):
                raise AppError("视觉对比证据来自其他标签页，请重新对比", "INVALID_ARGUMENT")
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
                if is_zone_verify and zone_id != "__full_page__":
                    vs.setdefault("verifiedZones", {})[zone_id] = {
                        "zoneRevision": ev.get("zoneRevision", 0),
                        "compareTraceId": compare_trace_id,
                        "verifiedAt": now(),
                    }
                else:
                    vs["fullPageVerifiedRevision"] = ev.get("implRevision", vs.get("implRevision", 0))
        verification_record = {
            "passed": args["passed"],
            "summary": args["summary"].strip(),
            "references": refs,
            **({"zoneId": zone_id.strip()} if is_zone_verify else {}),
            **({"compareTraceId": compare_trace_id} if compare_trace_id else {}),
        }
        if is_zone_verify:
            run.setdefault("zoneVerifications", {})[zone_id.strip()] = verification_record
        else:
            run["verification"] = verification_record
        await session.checkpoint()
        return {"ok": True, "passed": args["passed"], **({"zoneId": zone_id.strip()} if is_zone_verify else {})}

    async def resolve_uncertain_action(args):
        if not isinstance(args, dict):
            raise AppError("uncertain_action_resolve 参数必须为对象", "INVALID_ARGUMENT")
        action_id = str(args.get("actionId") or "").strip()
        conclusion = str(args.get("conclusion") or "").strip()
        evidence_call_id = str(args.get("evidenceCallId") or "").strip()
        if not action_id or conclusion not in {"applied", "not_applied", "reauthorize"}:
            raise AppError("uncertain_action_resolve 需要有效 actionId 与 conclusion", "INVALID_ARGUMENT")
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
            ask_res = await ask_user_handler(session, {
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
            ask_res = await ask_user_handler(session, {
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

    for name, handler, description, parameters in (
        ("verification_submit", submit_verification, "提交结构化验收结论；passed=true 时 references 须填写本轮最后一次副作用操作之后成功的只读工具调用 ID；区域视觉验收需提供 zoneId 与 compareTraceId", _VERIFICATION_SCHEMA),
        ("uncertain_action_resolve", resolve_uncertain_action, "逐项核实并解除上轮中断遗留的未知写操作锁定：提供本次恢复后匹配目标的只读证据 call_id 进行自动核实，或省略 evidenceCallId 发起结构化人工确认。", _UNCERTAIN_RESOLVE_SCHEMA),
    ):
        registry.register({"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}, handler)
