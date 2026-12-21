"""Browser, visual comparison, and human-handoff capability tools."""

from __future__ import annotations

import asyncio
import base64
from urllib.parse import urlsplit
from uuid import uuid4

from .browser_state import browser_url_key, safe_browser_url, set_browser_block
from .errors import AppError
from .tool_registry import default_browser_domain_update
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
        def _is_disallowed_ref(entry: dict | None) -> bool:
            if not isinstance(entry, dict):
                return True
            purpose = str(entry.get("purpose") or "").strip()
            if purpose:
                return purpose != "reference"
            kind = str(entry.get("imageKind") or "")
            tool = str(entry.get("tool") or "")
            return kind in ("skill_sample", "browser_screenshot") or tool in (
                "skill_image_read",
                "browser_screenshot",
                "browser_visual_compare",
            )

        media = getattr(session, "media", None)
        ref_id = args.get("referenceId")
        if ref_id:
            ref_entry = session.image_store.get(ref_id)
            if (not ref_entry or not ref_entry.get("b64")) and media is not None and hasattr(media, "_resolve_source_entry"):
                try:
                    ref_id, ref_entry = media._resolve_source_entry(ref_id)
                except AppError:
                    ref_entry = None
            if ref_entry and _is_disallowed_ref(ref_entry):
                raise AppError("组件样例图、页面截图或其裁剪图不可作为设计稿参考基准图，请传入设计稿或其裁剪图 ID", "INVALID_ARGUMENT")
        else:
            transient = getattr(media, "transient_images", None) if media is not None else None
            if isinstance(transient, dict):
                for key, entry in reversed(list(transient.items())):
                    if isinstance(entry, dict) and entry.get("is_active_reference") and isinstance(key, str):
                        cand = key[len("active_reference:"):] if key.startswith("active_reference:") else key
                        cand_entry = session.image_store.get(cand)
                        if cand_entry and cand_entry.get("b64") and not _is_disallowed_ref(cand_entry):
                            ref_id = cand
                            break
            if not ref_id and media is not None and getattr(media, "direct_images", None):
                for direct_id in reversed(list(media.direct_images.keys())):
                    if hasattr(media, "_resolve_source_entry"):
                        try:
                            cand_id, cand_entry = media._resolve_source_entry(direct_id)
                            if cand_entry and cand_entry.get("b64") and not _is_disallowed_ref(cand_entry):
                                ref_id = cand_id
                                break
                        except AppError:
                            continue
            if not ref_id:
                for preferred_kind in ("design_reference", "design_crop"):
                    ref_id = next(
                        (
                            k
                            for k in reversed(list(session.image_store.keys()))
                            if not _is_disallowed_ref(session.image_store[k])
                            and session.image_store[k].get("imageKind") == preferred_kind
                            and session.image_store[k].get("b64")
                        ),
                        None,
                    )
                    if ref_id:
                        break
            if not ref_id:
                ref_id = next(
                    (
                        k
                        for k in reversed(list(session.image_store.keys()))
                        if not _is_disallowed_ref(session.image_store[k]) and session.image_store[k].get("b64")
                    ),
                    None,
                )
            ref_entry = session.image_store.get(ref_id) if ref_id else None
        if not ref_entry or not ref_entry.get("b64"):
            raise AppError("未找到可用的参考基准图 referenceId，请先加载或上传参考图", "INVALID_ARGUMENT")
        zone_id = str(args.get("zoneId") or "__full_page__").strip() or "__full_page__"
        raw_selector = args.get("selector").strip() if isinstance(args.get("selector"), str) and args["selector"].strip() else ""
        raw_target_kind = str(args.get("targetKind") or "").strip()
        if raw_target_kind and raw_target_kind not in ("full_page", "canvas", "region"):
            raise AppError("targetKind 仅支持 full_page / canvas / region", "INVALID_ARGUMENT")
        if raw_target_kind:
            target_kind = raw_target_kind
        elif zone_id != "__full_page__":
            target_kind = "region"
        elif raw_selector:
            target_kind = "canvas"
        else:
            target_kind = "full_page"
        if target_kind == "canvas" and not raw_selector:
            raise AppError("canvas 目标对比必须提供画布容器 selector", "INVALID_ARGUMENT")
        if target_kind == "region" and zone_id == "__full_page__":
            raise AppError("region 局部对比必须提供非 __full_page__ 的 zoneId", "INVALID_ARGUMENT")
        if target_kind == "full_page" and raw_selector:
            raise AppError("full_page 整页对比不得传局部 selector；若对比设计器画布请使用 targetKind='canvas'", "INVALID_ARGUMENT")
        shot_args = {}
        if raw_selector:
            shot_args["selector"] = raw_selector
        elif target_kind == "full_page":
            shot_args["fullPage"] = True
        req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
        if req_tab_id:
            shot_args["tabId"] = req_tab_id
        shot_req = {"runId": run["runId"], "name": "browser_screenshot", "args": shot_args}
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
        cur_b64 = cur_parts[0].get("data") if isinstance(cur_parts, list) and cur_parts and isinstance(cur_parts[0], dict) else None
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
        elif shot_args.get("selector"):
            capture_scope = f"selector:{shot_args['selector']}"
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
        diff = compare_pngs(base64.b64decode(ref_entry["b64"]), base64.b64decode(cur_b64))
        step_id = str(args.get("stepId") or "").strip()
        ev = {
            "status": "compared",
            "compareTraceId": compare_id,
            "targetId": target_rec["id"] if isinstance(target_rec, dict) else f"target:{cur_tab_id or 'default'}:{zone_id}",
            "runId": str(run.get("runId") or ""),
            "profileId": str(vs.get("profileId") or ""),
            "tabId": cur_tab_id,
            "zoneId": zone_id,
            "targetKind": target_kind,
            "captureScope": capture_scope,
            "referenceId": ref_id,
            "referenceVersion": ref_entry["version"],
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
            if diff.get("ratioMismatch") and not shot_args.get("selector")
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
            "referenceId": {"type": "string", "description": "参考基准图 ID；省略时优先使用当前主参考图（active_reference）"},
            "zoneId": {"type": "string", "description": "当前对比的区域 ID；整页/画布对比可省略"},
            "targetId": {"type": "string", "description": "可选：任务级视觉目标 ID，绑定后锁定 selector 与 referenceId 范围"},
            "parentTargetId": {"type": "string", "description": "可选：局部区域目标关联的父级画布/整页视觉目标 ID"},
            "targetKind": {"type": "string", "enum": ["full_page", "canvas", "region"], "description": "可选：视觉对比目标类型（full_page 整页 / canvas 指定画布容器 / region 局部区域）"},
            "stepId": {"type": "string", "description": "可选：关联的结构化 Todo 步骤 ID"},
            "selector": {"type": "string", "description": "可选：目标画布或局部模块的 CSS 选择器（在设计器等带工具栏页面中强烈建议传入画布容器选择器）"},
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
            "references": {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "成功的 browser_read 工具调用 ID"},
            "alternative": {"type": "boolean", "description": "证据来自同站点的其他页面，且已经满足原任务目标"},
        },
        "required": ["summary", "references"],
        "additionalProperties": False,
    }

    def _browser_pre_dispatch(*, run, tool_name, classification, **_kw):
        if run.get("browserBlock") and (
            tool_name in ("browser_eval", "browser_screenshot")
            or (classification == "side_effect" and tool_name != "browser_select")
        ):
            raise AppError("网页控制权归还后须先读取并核实网页任务状态", "BROWSER_RECHECK_REQUIRED")

    registry.register({"type": "function", "function": {"name": "browser_visual_compare", "description": "将当前页面/画布与参考设计稿做等比视觉对比，输出对齐图、差异热力图、网格差异分与 compareTraceId；完成页面或模块搭建后优先用本工具精准定位视觉差异（设计器内建议传画布 selector 排除工具栏）", "parameters": compare_schema}}, compare_visual, pre_dispatch=_browser_pre_dispatch, domain_update=default_browser_domain_update, streak_scoped=True)
    registry.register({"type": "function", "function": {"name": "browser_handoff", "description": "当遇到登录墙、验证码、2FA 或支付等需要人工亲自操作的页面时，切出标签页请用户接管；接管期间用户凭据严格隔离", "parameters": handoff_schema}}, lambda args: handle_browser_handoff(host, session, run, args), pre_dispatch=_browser_pre_dispatch, domain_update=default_browser_domain_update, streak_scoped=True)
    registry.register({"type": "function", "function": {"name": "browser_task_resolve", "description": "核实待完成网页任务。引用归还控制权后成功的 browser_read，并概述已经核实的任务结果。", "parameters": resolve_schema}}, resolve_browser_task, visibility_check=lambda r: bool(r.get("browserBlock")), domain_update=default_browser_domain_update, streak_scoped=True)

    for definition in browser_tools:
        name = definition["function"]["name"]

        async def browser(args, name=name):
            if name in ("readImage", "readimage") and isinstance(args, dict):
                media = getattr(session, "media", None)
                source = args.get("source")
                if isinstance(source, dict) and source.get("type") in ("attachment", "imageRef") and isinstance(source.get("id"), str):
                    if media is not None and hasattr(media, "resolve_image_for_read"):
                        resolved = media.resolve_image_for_read(source["id"])
                        if resolved is not None:
                            return resolved
                    if source.get("type") == "imageRef":
                        avail = media.list_available_image_ids() if media is not None and hasattr(media, "list_available_image_ids") else []
                        raise AppError(
                            f"未找到可引用的图片 ID：{source['id']}",
                            "IMAGE_REF_NOT_FOUND",
                            {"availableImageIds": avail},
                        )
            response = await host("browser.run", {"runId": run["runId"], "name": name, "args": args}, timeout=0)
            run["tabId"] = response["tabId"]
            if session.context and isinstance(response.get("tabContext"), list):
                session.context.tab_context = response["tabContext"]
            result = response["result"]
            if name in ("readImage", "readimage") and isinstance(args, dict) and isinstance(result, dict):
                media = getattr(session, "media", None)
                source = args.get("source")
                if isinstance(source, dict) and source.get("type") == "file" and isinstance(source.get("path"), str):
                    origin_info = media.lookup_path_origin(source["path"]) if media is not None and hasattr(media, "lookup_path_origin") else None
                    if isinstance(origin_info, dict):
                        result = {
                            **result,
                            "purpose": origin_info.get("purpose", "reference"),
                            "imageKind": origin_info.get("imageKind", "design_reference"),
                            "isReference": origin_info.get("purpose") == "reference",
                            **({"origin": origin_info["origin"]} if isinstance(origin_info.get("origin"), dict) else {}),
                        }
            evidence = result.get("researchEvidence") if isinstance(result, dict) else None
            if isinstance(evidence, dict) and isinstance(evidence.get("id"), str) and "researchEvidence" in run:
                records = run["researchEvidence"]
                if len(records) < 12:
                    records[evidence["id"]] = evidence
            return result

        registry.register(
            definition,
            browser,
            pre_dispatch=_browser_pre_dispatch,
            domain_update=default_browser_domain_update,
            streak_scoped=True,
        )
