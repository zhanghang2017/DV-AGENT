"""Verification and uncertain-action resolution control tools."""

from __future__ import annotations

from .context import now
from .errors import AppError
from .uncertain_actions import find_candidate_evidence_calls, verify_evidence_for_action
from .visual_verification import record_visual_evidence, update_visual_target_status, validate_visual_evidence

_VERIFICATION_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "summary": {"type": "string"},
        "references": {"type": "array", "items": {"type": "string", "description": "成功的只读工具调用 ID"}},
        "zoneId": {"type": "string", "description": "可选：区域 ID（整页/画布终验传 __full_page__）"},
        "targetId": {"type": "string", "description": "可选：任务级视觉目标 ID"},
        "targetKind": {"type": "string", "enum": ["full_page", "viewport", "element", "canvas", "region"], "description": "可选：视觉验收目标类型"},
        "stepId": {"type": "string", "description": "可选：关联的结构化 Todo 步骤 ID"},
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
        is_visual_verify = is_zone_verify or (isinstance(compare_trace_id, str) and bool(compare_trace_id.strip()))
        node_name = run.get("graphNode")
        if not is_visual_verify and node_name != "verify_node":
            raise AppError("仅可在验收阶段提交全局验收结果（区域/视觉验收请传 zoneId 与 compareTraceId）", "TOOL_NOT_ALLOWED")
        if is_visual_verify and node_name not in {"craft_node", "executor_node", "verify_node"}:
            raise AppError("当前执行阶段不允许提交视觉验收", "TOOL_NOT_ALLOWED")
        if is_visual_verify and node_name == "executor_node" and (not is_zone_verify or zone_id.strip() == "__full_page__"):
            raise AppError("Executor 阶段仅允许提交局部区域验收（请传非 __full_page__ 的 zoneId），整页验收请于最终验收阶段提交", "TOOL_NOT_ALLOWED")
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
            and t.get("name") not in ("parallel_tasks", "explore")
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
        step_id = str(args.get("stepId") or "").strip()
        req_target_kind = str(args.get("targetKind") or "").strip() or None
        ev = None
        if is_zone_verify or compare_trace_id is not None:
            if not isinstance(compare_trace_id, str) or not compare_trace_id.strip():
                raise AppError("区域视觉验收必须提供有效的 compareTraceId", "INVALID_ARGUMENT")
            ev = session.visual_compares.get(compare_trace_id)
            if not ev:
                raise AppError("未找到对应的视觉对比证据 compareTraceId，请先调用 browser_visual_compare", "INVALID_ARGUMENT")
            req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
            target_tab_id = req_tab_id or str(run.get("tabId") or "").strip()
            live_tab_state = None
            host_fn = getattr(session, "host", None) or getattr(getattr(session, "runtime", None), "host", None)
            if callable(host_fn) and target_tab_id:
                try:
                    resp = await host_fn(
                        "tab.state",
                        {
                            "runId": run.get("runId") or "",
                            "tabId": target_tab_id,
                            **({"profileId": run.get("profileId")} if run.get("profileId") else {}),
                        },
                    )
                except Exception as err:
                    # Host unavailable: preserve existing evidence and return explicit unverified status.
                    return {
                        "ok": False,
                        "status": "unverified",
                        "passed": False,
                        "reason": f"宿主页面状态查询不可用（{err}），已保留已有证据，请重新核查",
                        "compareTraceId": compare_trace_id,
                    }
                if isinstance(resp, dict) and ("exists" in resp or "pageRevision" in resp or "revision" in resp):
                    live_tab_state = resp
                elif resp != {}:
                    return {
                        "ok": False,
                        "status": "unverified",
                        "passed": False,
                        "reason": "宿主页面状态返回格式无效，已保留已有证据，请重新核查",
                        "compareTraceId": compare_trace_id,
                    }
            expected_zone = zone_id.strip() if is_zone_verify else "__full_page__"
            ok, err_msg, vs = validate_visual_evidence(
                run,
                ev,
                expected_zone=expected_zone,
                expected_tab_id=target_tab_id or None,
                expected_step_id=step_id or None,
                expected_target_kind=req_target_kind,
                req_ref_id=args.get("referenceId"),
                req_ref_ver=args.get("referenceVersion"),
                image_store=getattr(session, "image_store", None),
                live_tab_state=live_tab_state,
            )
            if not ok:
                code = "INVALID_STATE" if vs is None and "visualState" in err_msg else "INVALID_ARGUMENT"
                raise AppError(err_msg, code)
            req_target_id = str(args.get("targetId") or "").strip()
            ev_target_id = str(ev.get("targetId") or "").strip()
            if req_target_id and ev_target_id and req_target_id != ev_target_id:
                raise AppError(f"视觉对比证据所属目标（{ev_target_id}）与验收目标（{req_target_id}）不一致", "INVALID_ARGUMENT")
            ev_ref_ver = ev.get("referenceVersion")
            eff_step_id = step_id or str(ev.get("stepId") or "").strip()
            record_visual_evidence(run, ev, status="verified" if args["passed"] else "failed")
            if ev_target_id:
                update_visual_target_status(
                    run,
                    ev_target_id,
                    status="verified" if args["passed"] else "failed",
                    evidence_ref=compare_trace_id,
                    step_id=eff_step_id or None,
                )
            if args["passed"] and isinstance(vs, dict):
                vs["active"] = True
                if is_zone_verify and expected_zone != "__full_page__":
                    vs.setdefault("verifiedZones", {})[expected_zone] = {
                        "zoneRevision": ev.get("zoneRevision", 0),
                        "compareTraceId": compare_trace_id,
                        "captureScope": ev.get("captureScope", "full_page"),
                        "targetKind": ev.get("targetKind", "region"),
                        "referenceVersion": ev_ref_ver,
                        **({"stepId": step_id} if step_id else {}),
                        "verifiedAt": now(),
                    }
                    from .state_machine import PlanExecuteStateMachine, fulfill_task_requirement
                    if ev_target_id:
                        fulfill_task_requirement(run, "verification", evidence_ref=compare_trace_id, resource_id=ev_target_id)
                    if not PlanExecuteStateMachine._has_incomplete_visual_state(run):
                        fulfill_task_requirement(run, "verification", req_id="req-visual-verification", evidence_ref=compare_trace_id)
                else:
                    vs["fullPageVerifiedRevision"] = ev.get("implRevision", vs.get("implRevision", 0))
                    from .state_machine import PlanExecuteStateMachine, fulfill_task_requirement
                    if ev_target_id:
                        fulfill_task_requirement(run, "verification", evidence_ref=compare_trace_id, resource_id=ev_target_id)
                    if not PlanExecuteStateMachine._has_incomplete_visual_state(run):
                        fulfill_task_requirement(
                            run,
                            "verification",
                            req_id="req-visual-verification",
                            evidence_ref=compare_trace_id,
                        )
                        fulfill_task_requirement(
                            run,
                            "verification",
                            evidence_ref=compare_trace_id,
                            resource_id=ev_target_id or target_tab_id or None,
                            verification_method="visual",
                        )
        ev_region = ev.get("region") if isinstance(ev, dict) and ev.get("region") is not None else None
        verification_record = {
            "passed": args["passed"],
            "summary": args["summary"].strip(),
            "references": refs,
            **({"zoneId": zone_id.strip()} if is_zone_verify else {}),
            **({"region": ev_region} if ev_region is not None else {}),
            **({"targetKind": req_target_kind} if req_target_kind else {}),
            **({"stepId": step_id} if step_id else {}),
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

    def _verification_visible(r: dict) -> bool:
        if r.get("graphNode") == "verify_node":
            return True
        from .state_machine import get_verification_policy
        return get_verification_policy(r)["mode"] == "visual"

    registry.register(
        {
            "type": "function",
            "function": {
                "name": "verification_submit",
                "description": "提交结构化验收结论；passed=true 时 references 须填写本轮最后一次副作用操作之后成功的只读工具调用 ID；区域视觉验收需提供 zoneId 与 compareTraceId",
                "parameters": _VERIFICATION_SCHEMA,
            },
        },
        submit_verification,
        visibility_check=_verification_visible,
    )
    registry.register(
        {
            "type": "function",
            "function": {
                "name": "uncertain_action_resolve",
                "description": "逐项核实并解除上轮中断遗留的未知写操作锁定：提供本次恢复后匹配目标的只读证据 call_id 进行自动核实，或省略 evidenceCallId 发起结构化人工确认。",
                "parameters": _UNCERTAIN_RESOLVE_SCHEMA,
            },
        },
        resolve_uncertain_action,
    )
