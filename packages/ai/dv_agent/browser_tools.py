"""Browser, visual comparison, and human-handoff capability tools."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .artifact_receipts import restore_image_reference
from .browser_state import browser_url_key, safe_browser_url, set_browser_block
from .errors import AppError
from .tool_registry import ExecutionPolicy, default_browser_domain_update
from .visual_compare import compare_pngs, get_visual_state, record_visual_evidence, register_or_validate_visual_target, sync_visual_target


async def handle_browser_handoff(host, session, run, args):
    """Validate and initiate a browser handoff request."""
    if not isinstance(args, dict) or not isinstance(args.get("reason"), str) or not args["reason"].strip():
        raise AppError("browser_handoff 需要非空 reason", "INVALID_ARGUMENT")
    return await wait_browser_handoff(host, session, run, args)


async def wait_browser_handoff(host, session, run, args, *, user_initiated=False):
    """Acquire handoff lock and wait for user interaction on the blocked tab."""
    async with session.handoff_lock:
        return await _perform_browser_handoff(host, session, run, args, user_initiated)


async def _perform_browser_handoff(host, session, run, args, user_initiated):
    block = run.get("browserBlock")
    requested_tab = block["tabId"] if block else (None if user_initiated else run["tabId"])
    request = {"runId": run["runId"], **({"tabId": requested_tab} if requested_tab else {})}
    tab_info = await host("run.handoff.pending", request)
    tab_id = tab_info.get("tabId") if isinstance(tab_info, dict) else None
    if not tab_id or (requested_tab and requested_tab != tab_id):
        raise AppError("接管标签页已不可用", "HANDOFF_TAB_UNAVAILABLE")
    run["tabId"] = tab_id
    current_url = safe_browser_url(tab_info.get("currentUrl", ""))
    traces = session.context.chat["traces"]
    observed = session.browser_navigation.get(tab_id)
    target_url = args.get("url")
    if not isinstance(target_url, str) or not safe_browser_url(target_url):
        same_site = bool(observed and current_url and urlsplit(observed.get("landingUrl", "")).netloc == urlsplit(current_url).netloc)
        target_url = observed["requestedUrl"] if same_site else current_url
    if not block and not user_initiated:
        set_browser_block(run, traces, tab_id, target_url, current_url, args["reason"])
        block = run["browserBlock"]
    if block:
        block["state"] = "blocked"
    res = await session.wait_interaction(
        "handoff",
        {
            "reason": args["reason"].strip(),
            "tabId": tab_id,
            "url": current_url,
            "origin": tab_info.get("currentOrigin", ""),
            "title": tab_info.get("title", ""),
            "expectedState": str(args.get("expectedState") or "").strip(),
            "userInitiated": user_initiated,
        },
    )
    if res.get("cancelled") and not res.get("skipStep"):
        raise asyncio.CancelledError()
    if block and res.get("cancelled"):
        block["state"] = "skipped"
    latest = await host("browser.handoff_state", {"runId": run["runId"], "tabId": tab_id})
    if not isinstance(latest, dict) or latest.get("tabId") != tab_id:
        raise AppError("原接管标签页已不可用，无法核实网页任务", "HANDOFF_TAB_UNAVAILABLE")
    if res.get("cancelled"):
        return {"resumed": False, "cancelled": True, "skipped": True}
    curr_url = safe_browser_url(latest.get("currentUrl", ""))
    if block:
        block["afterTrace"] = len(traces)
        block["state"] = "rechecking"
    return {
        "resumed": True,
        "cancelled": False,
        "tabId": tab_id,
        "previousUrl": current_url,
        "currentUrl": curr_url,
        "currentOrigin": latest.get("currentOrigin", tab_info.get("currentOrigin", "")),
        "title": latest.get("title", ""),
        "urlChanged": bool(current_url and curr_url and current_url != curr_url),
        "notice": "接管期间的用户凭据与表单输入已隔离，未进入上下文。请先核对当前页面状态后再继续。",
    }


def register_browser_tools(registry, session, run: dict, host, browser_tools: list[dict]) -> None:
    """Register browser automation, visual comparison, handoff, and resolution tools."""

    async def compare_visual(args):
        compare_id = session.active_tool_call_id or ("cmp_" + uuid4().hex[:10])
        if args.get("runtimeVerified") is False:
            ev = {"status": "unverified", "reason": "当前页面非真实运行/预览页，无法作为视觉验收依据", "compareTraceId": compare_id}
            session.visual_compares[compare_id] = ev
            return ev
        media = getattr(session, "media", None)
        req_target_id_hint = str(args.get("targetId") or "").strip() or None

        def _is_direct_attachment_or_derived(entry: dict) -> bool:
            if entry.get("tool") == "direct_attachment" or entry.get("imageKind") in ("design_reference", "design_crop"):
                return True
            prov = entry.get("provenance")
            if isinstance(prov, dict):
                root_id = str(prov.get("rootSourceId") or prov.get("sourceId") or "").strip()
                root_entry = session.image_store.get(root_id) if root_id else None
                if isinstance(root_entry, dict) and (
                    root_entry.get("tool") == "direct_attachment"
                    or root_entry.get("imageKind") in ("design_reference", "design_crop")
                ):
                    return True
            return False

        def _is_disallowed_ref(img_id: str | None, entry: dict | None) -> bool:
            if not isinstance(entry, dict):
                return True
            raw_purpose = str(entry.get("purpose") or "").strip()
            if media is not None and img_id and hasattr(media, "effective_purpose"):
                eff_p = media.effective_purpose(img_id, target_id=req_target_id_hint)
                if eff_p == "reference":
                    return False
                if eff_p in ("sample", "observation"):
                    return True
                # Default 'asset': allow direct user attachments or derived crops of direct attachments
                return not _is_direct_attachment_or_derived(entry)
            if raw_purpose == "reference":
                return False
            if raw_purpose in ("sample", "observation"):
                return True
            if raw_purpose == "asset":
                return not _is_direct_attachment_or_derived(entry)
            kind = str(entry.get("imageKind") or "")
            tool = str(entry.get("tool") or "")
            return kind in ("skill_sample", "browser_screenshot") or tool in (
                "skill_image_read",
                "browser_screenshot",
                "browser_visual_compare",
            )

        ref_id = args.get("referenceId")
        allow_explicit_role = bool(args.get("useAsReference", False))
        if ref_id:
            ref_entry = session.image_store.get(ref_id)
            if (not ref_entry or not ref_entry.get("b64")) and media is not None and hasattr(media, "_resolve_source_entry"):
                try:
                    ref_id, ref_entry = media._resolve_source_entry(ref_id)
                except AppError:
                    ref_entry = None
            if ref_entry:
                if allow_explicit_role and media is not None and hasattr(media, "bind_image_purpose"):
                    media.bind_image_purpose(ref_id, "reference", target_id=req_target_id_hint)
                elif _is_disallowed_ref(ref_id, ref_entry):
                    raise AppError("组件样例图、页面截图、普通素材或其裁剪图默认不可作为参考基准图；如需将其设为参考基准（如视觉回归或样例对比），请显式传入 useAsReference=true", "INVALID_ARGUMENT")
        else:
            if req_target_id_hint and media is not None and isinstance(getattr(media, "image_bindings", None), dict):
                target_map = media.image_bindings.get(req_target_id_hint)
                if isinstance(target_map, dict):
                    bound_for_target = [
                        img_id for img_id, role in target_map.items()
                        if role == "reference" and isinstance(session.image_store.get(img_id), dict) and session.image_store[img_id].get("b64")
                    ]
                    if len(bound_for_target) == 1:
                        ref_id = bound_for_target[0]
            transient = getattr(media, "transient_images", None) if media is not None else None
            if not ref_id and isinstance(transient, dict):
                for key, entry in reversed(list(transient.items())):
                    if isinstance(entry, dict) and entry.get("is_active_reference") and isinstance(key, str):
                        cand = entry.get("resource_id") or (key[len("active_reference:"):] if key.startswith("active_reference:") else key)
                        cand_entry = session.image_store.get(cand)
                        if cand_entry and cand_entry.get("b64") and not _is_disallowed_ref(cand, cand_entry):
                            ref_id = cand
                            break
            if not ref_id and media is not None and getattr(media, "task_purposes", None):
                bound_refs = [
                    img_id for img_id, role in media.task_purposes.items()
                    if role == "reference" and isinstance(session.image_store.get(img_id), dict) and session.image_store[img_id].get("b64")
                ]
                if len(bound_refs) == 1:
                    ref_id = bound_refs[0]
            if not ref_id:
                candidates = []
                for k in reversed(list(session.image_store.keys())):
                    ent = session.image_store.get(k)
                    if isinstance(ent, dict) and ent.get("b64") and not _is_disallowed_ref(k, ent):
                        candidates.append((k, ent))
                if not candidates and media is not None and getattr(media, "direct_images", None):
                    for direct_id in reversed(list(media.direct_images.keys())):
                        if hasattr(media, "_resolve_source_entry"):
                            try:
                                cand_id, cand_entry = media._resolve_source_entry(direct_id)
                                if cand_entry and cand_entry.get("b64") and not _is_disallowed_ref(cand_id, cand_entry):
                                    candidates.append((cand_id, cand_entry))
                            except AppError:
                                continue
                original_refs = [
                    (k, ent) for k, ent in candidates
                    if ent.get("kind") != "derived" and ent.get("imageKind") != "design_crop"
                ]
                pool = original_refs if original_refs else candidates
                if len(pool) == 1:
                    ref_id = pool[0][0]
                elif len(pool) > 1:
                    candidate_info = [
                        {
                            "id": k,
                            "version": ent.get("version") or f"{k}:r0",
                            "width": ent.get("width") or 0,
                            "height": ent.get("height") or 0,
                            "kind": ent.get("kind") or "original",
                            "purpose": ent.get("purpose") or "asset",
                            **({"origin": ent["origin"]} if isinstance(ent.get("origin"), dict) else {}),
                        }
                        for k, ent in pool[:8]
                    ]
                    raise AppError(
                        "存在多个候选参考图且未明确指定，请从 candidateReferences 中选择并显式传入 referenceId",
                        "AMBIGUOUS_REFERENCE",
                        {"candidateReferences": candidate_info},
                    )
            ref_entry = session.image_store.get(ref_id) if ref_id else None
        if not ref_entry or not ref_entry.get("b64"):
            raise AppError("未找到可用的参考基准图 referenceId，请先加载或上传参考图", "INVALID_ARGUMENT")
        zone_id = str(args.get("zoneId") or "__full_page__").strip() or "__full_page__"
        raw_selector = args.get("selector").strip() if isinstance(args.get("selector"), str) and args["selector"].strip() else ""
        raw_target_kind = str(args.get("targetKind") or "").strip()
        if raw_target_kind and raw_target_kind not in ("full_page", "viewport", "element", "canvas", "region"):
            raise AppError("targetKind 仅支持 full_page / viewport / element / canvas / region", "INVALID_ARGUMENT")
        if raw_target_kind:
            target_kind = raw_target_kind
        elif zone_id != "__full_page__":
            target_kind = "region"
        elif raw_selector:
            target_kind = "canvas"
        else:
            target_kind = "full_page"
        if target_kind in ("canvas", "element") and not raw_selector:
            raise AppError(f"{target_kind} 目标对比必须提供目标元素/画布容器 selector", "INVALID_ARGUMENT")
        if target_kind == "region" and zone_id == "__full_page__":
            raise AppError("region 局部对比必须提供非 __full_page__ 的 zoneId", "INVALID_ARGUMENT")
        if target_kind == "full_page" and raw_selector:
            raise AppError("full_page 整页对比不得传局部 selector；若对比指定容器/元素请使用 targetKind='canvas' 或 'element'", "INVALID_ARGUMENT")
        shot_tool_name = "browser_take_screenshot"
        shot_args: dict[str, object] = {"scale": "css"}
        if target_kind == "full_page":
            shot_args["fullPage"] = True
        elif target_kind == "viewport":
            shot_args["fullPage"] = False
        if raw_selector:
            shot_args["target"] = raw_selector
        req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
        if req_tab_id:
            shot_args["tabId"] = req_tab_id
        shot_req = {"runId": run["runId"], "name": shot_tool_name, "args": shot_args}
        try:
            shot_resp = await host("browser.run", shot_req)
            shot = shot_resp.get("result") if isinstance(shot_resp, dict) and isinstance(shot_resp.get("result"), dict) else shot_resp
        except Exception as err:
            ev = {"status": "unverified", "reason": f"无法截取真实渲染页：{err}", "compareTraceId": compare_id}
            session.visual_compares[compare_id] = ev
            return ev
        shot_tab_id = str((shot.get("tabId") if isinstance(shot, dict) else "") or "").strip()
        if req_tab_id and shot_tab_id and shot_tab_id != req_tab_id:
            ev = {
                "status": "unverified",
                "reason": f"截图返回标签页 {shot_tab_id} 与请求目标 {req_tab_id} 不一致，已拒绝作为视觉验收依据",
                "compareTraceId": compare_id,
            }
            session.visual_compares[compare_id] = ev
            return ev
        cur_parts = shot.get("content") if isinstance(shot, dict) else None
        cur_b64 = None
        if isinstance(cur_parts, list):
            for part in cur_parts:
                if isinstance(part, dict) and part.get("type") == "image" and isinstance(part.get("data"), str) and part["data"]:
                    cur_b64 = part["data"]
                    break
            if not cur_b64 and cur_parts and isinstance(cur_parts[0], dict) and isinstance(cur_parts[0].get("data"), str):
                cur_b64 = cur_parts[0]["data"]
        if not cur_b64:
            ev = {"status": "unverified", "reason": "截图未返回有效图像数据", "compareTraceId": compare_id}
            session.visual_compares[compare_id] = ev
            return ev
        cur_tab_id = shot_tab_id or req_tab_id or str(
            (shot_resp.get("tabId") if isinstance(shot_resp, dict) else "") or run.get("tabId") or ""
        ).strip()
        vs = get_visual_state(
            run,
            cur_tab_id or None,
            create=True,
            set_current=(not req_tab_id or cur_tab_id == str(run.get("tabId") or "").strip()),
        )
        vs["active"] = True
        cur_page_key = str(shot.get("pageKey") or browser_url_key(shot.get("url") or ""))
        cur_page_rev = int(shot.get("pageRevision") if "pageRevision" in shot else (shot.get("revision") or 0))
        sync_visual_target(vs, tab_id=cur_tab_id or None, page_key=cur_page_key or None, page_revision=cur_page_rev)
        zone_rev = int((vs.get("zoneRevisions") or {}).get(zone_id, 0))
        host_scope = shot.get("captureScope") if isinstance(shot, dict) and isinstance(shot.get("captureScope"), str) and shot["captureScope"].strip() else ""
        if host_scope:
            capture_scope = host_scope.strip()
        elif raw_selector:
            capture_scope = f"selector:{raw_selector}"
        elif isinstance(shot, dict) and isinstance(shot.get("fullPage"), bool):
            capture_scope = "full_page" if shot["fullPage"] else "viewport"
        else:
            capture_scope = "full_page" if shot_args.get("fullPage") else "viewport"
        ref_provenance = ref_entry.get("provenance") if isinstance(ref_entry.get("provenance"), dict) else None
        target_ok, target_err, target_rec = register_or_validate_visual_target(
            run,
            target_id=args.get("targetId"),
            kind=target_kind,
            tab_id=cur_tab_id,
            zone_id=zone_id,
            selector=raw_selector,
            reference_id=ref_id,
            reference_version=ref_entry["version"],
            parent_target_id=args.get("parentTargetId"),
            reference_provenance=ref_provenance,
        )
        if not target_ok:
            raise AppError(target_err, "INVALID_ARGUMENT")
        if media is not None and isinstance(target_rec, dict) and target_rec.get("id"):
            if hasattr(media, "bind_image_purpose"):
                try:
                    media.bind_image_purpose(ref_id, "reference", target_id=target_rec["id"])
                except AppError:
                    pass
            elif hasattr(media, "pin_resource"):
                media.pin_resource(ref_id)
        diff = compare_pngs(base64.b64decode(ref_entry["b64"]), base64.b64decode(cur_b64))
        step_id = str(args.get("stepId") or "").strip()
        obs_id = str((shot.get("attachmentId") if isinstance(shot, dict) else "") or f"obs:{compare_id}").strip()
        obs_ver = f"{obs_id}:p{cur_page_rev}:i{vs.get('implRevision', 0)}"
        ev = {
            "status": "compared",
            "compareTraceId": compare_id,
            "targetId": target_rec["id"] if isinstance(target_rec, dict) else f"target:{cur_tab_id or 'default'}:{target_kind}:{raw_selector or zone_id}",
            "runId": str(run.get("runId") or ""),
            "profileId": str(vs.get("profileId") or ""),
            "tabId": cur_tab_id,
            "zoneId": zone_id,
            "targetKind": target_kind,
            "captureScope": capture_scope,
            "referenceId": ref_id,
            "referenceVersion": ref_entry["version"],
            "observationId": obs_id,
            "observationVersion": obs_ver,
            "pageKey": cur_page_key,
            "pageRevision": cur_page_rev,
            "implRevision": vs.get("implRevision", 0),
            "zoneRevision": zone_rev,
            **({"stepId": step_id} if step_id else {}),
            **({"referenceProvenance": ref_provenance} if ref_provenance else {}),
        }
        session.visual_compares[compare_id] = ev
        record_visual_evidence(run, ev, status="compared")
        from .state_machine import activate_visual_verification_policy
        activate_visual_verification_policy(run, target_id=ev["targetId"])
        await session.checkpoint()
        ratio_hint = (
            "当前整页截图与参考图宽高比差异较大（可能包含设计器侧边栏/工具栏），建议传入纯净画布容器的 selector（如画布根节点）或切换到预览页重新对比"
            if diff.get("ratioMismatch") and not raw_selector
            else None
        )
        return {
            **ev,
            "refSize": diff["refSize"],
            "curSize": diff["curSize"],
            "ratioMismatch": diff["ratioMismatch"],
            "ratioDiffPct": diff["ratioDiffPct"],
            "similarityScore": diff["similarityScore"],
            "geometryDiff": diff["geometryDiff"],
            "colorDiff": diff["colorDiff"],
            "topDiffCells": diff["topDiffCells"],
            **({"hint": ratio_hint} if ratio_hint else {}),
            **({"health": shot["health"]} if shot.get("health") else {}),
            "content": [
                {"type": "image", "mimeType": "image/png", "data": diff["refAlignedB64"]},
                {"type": "image", "mimeType": "image/png", "data": diff["curAlignedB64"]},
                {"type": "image", "mimeType": "image/png", "data": diff["diffHeatmapB64"]},
            ],
        }

    async def resolve_browser_task(args):
        block = run.get("browserBlock")
        if not block or block["state"] == "skipped":
            raise AppError("当前没有可核实的网页阻塞", "INVALID_STATE")
        summary, refs = args.get("summary"), args.get("references")
        alternative = args.get("alternative") is True
        if not isinstance(summary, str) or not summary.strip() or not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs):
            raise AppError("请提供结果摘要和新读取的证据引用", "INVALID_ARGUMENT")
        latest_by_tab = {}
        for trace in session.context.chat["traces"][block["afterTrace"]:]:
            if trace.get("runId") == run["runId"] and trace.get("invocationStatus") == "succeeded" and trace.get("browserTabId") and trace.get("browserEvidence"):
                latest_by_tab[trace["browserTabId"]] = trace
        reads = {trace["id"]: trace["browserEvidence"] for trace in latest_by_tab.values() if trace.get("browserEvidence")}
        target = urlsplit(block["targetUrl"])
        for ref in refs:
            evidence = reads.get(ref) or {}
            page = urlsplit(evidence.get("url", ""))
            key = evidence.get("pageKey")
            exact = evidence.get("tabId") == block["tabId"] and key == block["targetKey"]
            equivalent = alternative and block["state"] == "rechecking" and (page.scheme, page.netloc) == (target.scheme, target.netloc)
            if not key or key == block["challengeKey"] or not (exact or equivalent):
                raise AppError("证据必须来自归还控制权后成功读取的目标网页或同站点等效页面", "INVALID_ARGUMENT")
        run["browserResolution"] = {"summary": summary.strip(), "references": refs}
        del run["browserBlock"]
        return {"ok": True, **run["browserResolution"]}

    compare_schema = {
        "type": "object",
        "properties": {
            "referenceId": {"type": "string", "description": "参考基准图 ID；省略时优先使用当前明确绑定的参考图"},
            "useAsReference": {"type": "boolean", "description": "可选：显式将指定图片（如页面截图或技能样例图）绑定为本次对比的参考基准图"},
            "zoneId": {"type": "string", "description": "当前对比的区域 ID；整页/可见区域/元素/画布对比可省略"},
            "targetId": {"type": "string", "description": "可选：任务级视觉目标 ID，绑定后锁定 selector 与 referenceId 范围"},
            "parentTargetId": {"type": "string", "description": "可选：局部区域目标关联的父级画布/整页视觉目标 ID"},
            "targetKind": {"type": "string", "enum": ["full_page", "viewport", "element", "canvas", "region"], "description": "可选：视觉对比目标类型（full_page 整页 / viewport 浏览器可见区域 / element 指定元素 / canvas 指定画布容器 / region 局部区域）"},
            "stepId": {"type": "string", "description": "可选：关联的结构化 Todo 步骤 ID"},
            "selector": {"type": "string", "description": "可选：目标元素、画布或局部模块的 CSS 选择器"},
            "tabId": {"type": "string", "description": "可选：目标运行页标签 ID"},
            "runtimeVerified": {"type": "boolean", "description": "可选：若明确非真实运行/预览页请传 false"},
        },
        "additionalProperties": False,
    }
    handoff_schema = {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "需要人工接管的原因（如：请完成账号登录与短信验证码验证）"},
            "url": {"type": "string", "description": "可选，目标网页 URL"},
            "expectedState": {"type": "string", "description": "可选，接管完成后期望达成的状态说明"},
        },
        "required": ["reason"],
        "additionalProperties": False,
    }
    resolve_schema = {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "页面证据支持的任务结果"},
            "references": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "成功的页面读取工具（如 browser_snapshot）调用 ID"},
            "alternative": {"type": "boolean", "description": "证据来自同站点的其他页面，且已经满足原任务目标"},
        },
        "required": ["summary", "references"],
        "additionalProperties": False,
    }

    def _browser_pre_dispatch(*, run, tool_name, classification, **_kw):
        if run.get("browserBlock") and (
            tool_name in ("browser_eval", "browser_evaluate", "browser_screenshot", "browser_take_screenshot")
            or (classification == "side_effect" and tool_name != "browser_select")
        ):
            raise AppError("网页控制权归还后须先读取并核实网页任务状态", "BROWSER_RECHECK_REQUIRED")

    registry.register({"type": "function", "function": {"name": "browser_visual_compare", "description": "将当前页面/画布与参考设计稿做等比视觉对比，输出对齐图、差异热力图、网格差异分与 compareTraceId；完成页面或模块搭建后优先用本工具精准定位视觉差异（设计器内建议传画布 selector 排除工具栏）", "parameters": compare_schema}}, compare_visual, pre_dispatch=_browser_pre_dispatch, domain_update=default_browser_domain_update, streak_scoped=True)
    registry.register({"type": "function", "function": {"name": "browser_handoff", "description": "当遇到登录墙、验证码、2FA 或支付等需要人工亲自操作的页面时，切出标签页请用户接管；接管期间用户凭据严格隔离", "parameters": handoff_schema}}, lambda args: handle_browser_handoff(host, session, run, args), pre_dispatch=_browser_pre_dispatch, domain_update=default_browser_domain_update, streak_scoped=True)
    registry.register({"type": "function", "function": {"name": "browser_task_resolve", "description": "核实待完成网页任务。引用归还控制权后成功的页面读取（如 browser_snapshot），并概述已经核实的任务结果。", "parameters": resolve_schema}}, resolve_browser_task, visibility_check=lambda r: bool(r.get("browserBlock")), domain_update=default_browser_domain_update, streak_scoped=True)

    for definition in browser_tools:
        name = definition["function"]["name"]
        if name == "browser_run_code_unsafe":
            continue

        async def browser(args, name=name):
            if name in ("readImage", "readimage") and isinstance(args, dict):
                media = getattr(session, "media", None)
                source = args.get("source")
                if isinstance(source, dict) and source.get("type") == "file" and isinstance(source.get("path"), str):
                    if media is not None and hasattr(media, "resolve_file_for_read"):
                        cached_file = media.resolve_file_for_read(source["path"])
                        if cached_file is not None:
                            return cached_file
                if isinstance(source, dict) and source.get("type") in ("attachment", "imageRef") and isinstance(source.get("id"), str):
                    if source.get("type") == "imageRef":
                        await restore_image_reference(session, run, host, source["id"])
                        media = session.media
                    if media is not None and hasattr(media, "resolve_image_for_read"):
                        resolved = media.resolve_image_for_read(source["id"])
                        if resolved is not None:
                            return resolved
                    if source.get("type") == "imageRef":
                        try:
                            fallback_args = {**args, "source": {"type": "attachment", "id": source["id"]}}
                            fallback_resp = await host(
                                "browser.run",
                                {"runId": run["runId"], "name": name, "args": fallback_args, "environment": run.get("browserEnvironment")},
                                timeout=0,
                            )
                            run["tabId"] = fallback_resp["tabId"]
                            if session.context and isinstance(fallback_resp.get("tabContext"), list):
                                session.context.tab_context = fallback_resp["tabContext"]
                            return fallback_resp["result"]
                        except AppError as err:
                            if err.code in ("PERMISSION_DENIED", "FORBIDDEN"):
                                raise
                            avail = media.list_available_image_ids() if media is not None and hasattr(media, "list_available_image_ids") else []
                            raise AppError(
                                f"未找到可引用的图片 ID：{source['id']}",
                                "IMAGE_REF_NOT_FOUND",
                                {"availableImageIds": avail},
                            )
                        except Exception:
                            avail = media.list_available_image_ids() if media is not None and hasattr(media, "list_available_image_ids") else []
                            raise AppError(
                                f"未找到可引用的图片 ID：{source['id']}",
                                "IMAGE_REF_NOT_FOUND",
                                {"availableImageIds": avail},
                            )
            dispatch_args = args
            if name == "browser_evaluate" and isinstance(args, dict) and isinstance(args.get("files"), list):
                media = getattr(session, "media", None)
                resolved_files = []
                for item in args["files"]:
                    if not isinstance(item, dict):
                        resolved_files.append(item)
                        continue
                    source = item.get("source")
                    if isinstance(source, dict) and source.get("type") == "imageRef" and isinstance(source.get("id"), str):
                        ref_id = source["id"].strip()
                        if ref_id:
                            await restore_image_reference(session, run, host, ref_id)
                            media = getattr(session, "media", None)
                            if media is not None and hasattr(media, "_resolve_source_entry"):
                                try:
                                    resolved_id, entry = media._resolve_source_entry(ref_id)
                                    b64 = entry.get("b64")
                                    if isinstance(b64, str) and b64:
                                        mime_type = str(entry.get("mimeType") or "image/png")
                                        ext = mime_type.split("/")[-1].replace("jpeg", "jpg").replace("svg+xml", "svg")
                                        default_name = str(entry.get("name") or f"{resolved_id}.{ext}")
                                        resolved_files.append({
                                            "key": item.get("key"),
                                            "filename": item.get("filename") or default_name,
                                            "mimeType": mime_type,
                                            "dataBase64": b64,
                                        })
                                        continue
                                except AppError:
                                    pass
                    resolved_files.append(item)
                dispatch_args = {**args, "files": resolved_files}
            started = time.monotonic()
            response = await host("browser.run", {"runId": run["runId"], "name": name, "args": dispatch_args, "environment": run.get("browserEnvironment")}, timeout=0)
            run["tabId"] = response["tabId"]
            if session.context and isinstance(response.get("tabContext"), list):
                session.context.tab_context = response["tabContext"]
            result = response["result"]
            logging.getLogger(__name__).info("browser.run run=%s tool=%s context=%s status=%s elapsed_ms=%d",
                run["runId"], name, response.get("executionContext"), result.get("requestStatus") if isinstance(result, dict) else None,
                (time.monotonic() - started) * 1000)
            if name in ("readImage", "readimage") and isinstance(args, dict) and isinstance(result, dict):
                media = getattr(session, "media", None)
                source = args.get("source")
                if isinstance(source, dict) and source.get("type") == "file" and isinstance(source.get("path"), str):
                    disk_path = source["path"].strip()
                    if disk_path:
                        result = {**result, "path": disk_path}
                        if isinstance(result.get("meta"), dict) and not result["meta"].get("path"):
                            result["meta"] = {**result["meta"], "path": disk_path}
                    origin_info = media.lookup_path_origin(source["path"]) if media is not None and hasattr(media, "lookup_path_origin") else None
                    if isinstance(origin_info, dict):
                        resolved_purpose = origin_info.get("purpose", "asset")
                        result = {
                            **result,
                            "kind": origin_info.get("kind", "original"),
                            "purpose": resolved_purpose,
                            "imageKind": origin_info.get("imageKind", "design_reference" if resolved_purpose == "reference" else "other"),
                            "isReference": resolved_purpose == "reference",
                            **({"origin": origin_info["origin"]} if isinstance(origin_info.get("origin"), dict) else {}),
                            **({"transform": origin_info["transform"]} if isinstance(origin_info.get("transform"), dict) else {}),
                        }
            evidence = result.get("researchEvidence") if isinstance(result, dict) else None
            if isinstance(evidence, dict) and isinstance(evidence.get("id"), str) and "researchEvidence" in run:
                records = run["researchEvidence"]
                if len(records) < 12:
                    records[evidence["id"]] = evidence
            return result

        mcp_source = definition.get("mcpSource")
        is_hosted_mcp = isinstance(mcp_source, str) and bool(mcp_source)
        registry.register(
            definition,
            browser,
            protocol="mcp" if is_hosted_mcp else None,
            execution=ExecutionPolicy("host"),
            source=mcp_source if is_hosted_mcp else None,
            pre_dispatch=_browser_pre_dispatch,
            domain_update=default_browser_domain_update,
            streak_scoped=True,
        )
