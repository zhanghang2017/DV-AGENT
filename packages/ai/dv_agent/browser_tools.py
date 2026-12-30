"""Browser, visual comparison, and human-handoff capability tools."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .artifact_receipts import restore_image_reference
from .browser_state import browser_url_key, is_browser_block_rechecked, safe_browser_url, set_browser_block
from .errors import AppError
from .state_machine import get_verification_policy
from .tool_registry import ExecutionPolicy, default_browser_domain_update
from .visual_compare import compare_pngs, crop_png, pixel_bounds, frame_key, image_size
from .visual_state import get_visual_state, sync_visual_target
from .visual_verification import record_visual_evidence, register_or_validate_visual_target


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
        target_url = (observed.get("requestedUrl") or current_url) if same_site else current_url
    if not block and not user_initiated:
        set_browser_block(run, traces, tab_id, target_url, current_url, args["reason"])
        block = run["browserBlock"]
    if block:
        block["state"] = "blocked"
        block.pop("recheckedAfterSkip", None)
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
    if res.get("cancelled"):
        if block:
            block["state"] = "skipped"
            block["afterTrace"] = len(traces)
            block.pop("recheckedAfterSkip", None)
        return {"resumed": False, "cancelled": True, "skipped": True}
    latest = await host("browser.handoff_state", {"runId": run["runId"], "tabId": tab_id})
    if not isinstance(latest, dict) or latest.get("tabId") != tab_id:
        raise AppError("原接管标签页已不可用，无法核实网页任务", "HANDOFF_TAB_UNAVAILABLE")
    raw_before = str(tab_info.get("currentUrl") or "")
    raw_after = str(latest.get("currentUrl") or "")
    curr_url = safe_browser_url(raw_after)
    if block:
        block["afterTrace"] = len(traces)
        block["state"] = "rechecking"
        block.pop("recheckedAfterSkip", None)
    return {
        "resumed": True,
        "cancelled": False,
        "tabId": tab_id,
        "previousUrl": current_url,
        "currentUrl": curr_url,
        "currentOrigin": latest.get("currentOrigin", tab_info.get("currentOrigin", "")),
        "title": latest.get("title", ""),
        "urlChanged": bool(raw_before and raw_after and raw_before != raw_after),
        "notice": "接管期间的用户凭据与表单输入已隔离，未进入上下文。请先核对当前页面状态后再继续。",
    }


class _CaptureUnverifiedError(Exception):
    """Internal error for runtime screenshot failures that should return unverified."""


def _decode_image_b64(b64_text: str, param_name: str) -> bytes:
    try:
        return base64.b64decode(b64_text, validate=True)
    except (ValueError, TypeError) as err:
        raise AppError(f"{param_name} 图像 Base64 数据无效：{err}", "INVALID_ARGUMENT") from err


def _compute(reference, pixels, ignored, *, left_param: str = "referenceId", diff_threshold_pct: float = 5.0):
    ref_bytes = _decode_image_b64(reference["b64"], left_param)
    try:
        return compare_pngs(ref_bytes, pixels, ignore_regions=ignored, diff_threshold_pct=diff_threshold_pct)
    except (ValueError, OSError, TypeError) as err:
        raise AppError(str(err), "INVALID_ARGUMENT") from err


def _normalize_region_rect(rect: dict) -> dict[str, int]:
    x, y, right, bottom = pixel_bounds(rect, 2**31, 2**31)
    return {"x": x, "y": y, "width": right - x, "height": bottom - y}


def _parse_diff_threshold_pct(raw_val) -> float:
    if raw_val is None:
        return 5.0
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        raise AppError("diffThresholdPct 必须为 0 到 100 之间的有限数字", "INVALID_ARGUMENT")
    val = float(raw_val)
    if not math.isfinite(val) or not (0.0 <= val <= 100.0):
        raise AppError("diffThresholdPct 必须为 0 到 100 之间的有限数字", "INVALID_ARGUMENT")
    return val


_BATCH_FIX_HINT = (
    "请一次性在一个修改批次中修复上述全部超阈值差异区域，完成后再进行下一轮整体验证，勿逐个单点微调。"
)


def _result(metadata, diff):
    images = [diff.pop(key) for key in ("refAlignedB64", "curAlignedB64", "diffHeatmapB64")]
    extra = {"batchFixHint": _BATCH_FIX_HINT} if int(diff.get("exceedingCellCount") or 0) > 0 else {}
    return {**metadata, **diff, **extra, "content": [
        {"type": "image", "mimeType": "image/png", "data": data} for data in images
    ]}


def register_browser_tools(registry, session, run: dict, host, browser_tools: list[dict]) -> None:
    """Register browser automation, visual comparison, handoff, and resolution tools."""

    async def _resolve_image_arg(image_id: str, param_name: str) -> tuple[str, dict]:
        if not isinstance(image_id, str) or not image_id.strip():
            raise AppError(f"{param_name} 必须为有效的图片 ID", "INVALID_ARGUMENT")
        raw_id = image_id.strip()
        media = getattr(session, "media", None)

        def _try_local(key_id: str):
            ent = session.image_store.get(key_id)
            if isinstance(ent, dict) and ent.get("b64"):
                return key_id, ent
            if media is not None and hasattr(media, "_resolve_source_entry"):
                try:
                    res_id, res_ent = media._resolve_source_entry(key_id)
                    if isinstance(res_ent, dict) and res_ent.get("b64"):
                        return res_id, res_ent
                except AppError as err:
                    if err.code in ("PERMISSION_DENIED", "FORBIDDEN"):
                        raise
            return None, None

        res_id, res_ent = _try_local(raw_id)
        if res_ent:
            return res_id, res_ent
        await restore_image_reference(session, run, host, raw_id)
        media = getattr(session, "media", None)
        res_id, res_ent = _try_local(raw_id)
        if res_ent:
            return res_id, res_ent
        raise AppError(f"未找到可用的图片 {param_name}：{raw_id}", "INVALID_ARGUMENT")

    async def compare_visual(args):
        compare_id = session.active_tool_call_id or ("cmp_" + uuid4().hex[:10])
        step_id = str(args.get("stepId") or "").strip()
        target_id = str(args.get("targetId") or "").strip()
        visual_todos = [
            item for item in (run.get("todos") or [])
            if isinstance(item, dict) and item.get("verification") == "visual"
        ]
        required_targets = get_verification_policy(run)["requiredTargetIds"]
        todo = None
        if step_id:
            todo = next((item for item in visual_todos if item.get("id") == step_id), None)
            if not todo:
                raise AppError("未声明对应的视觉步骤", "INVALID_ARGUMENT")
            expected_tid = str(todo.get("targetId") or f"step:{step_id}").strip()
            if target_id and target_id != expected_tid:
                raise AppError("目标与步骤不一致", "INVALID_ARGUMENT")
            target_id = expected_tid
        elif target_id:
            matching_todos = [
                item for item in visual_todos
                if str(item.get("targetId") or f"step:{item.get('id')}").strip() == target_id
            ]
            if len(matching_todos) > 1:
                raise AppError("多个视觉步骤共享同一目标，请显式指定 stepId", "INVALID_ARGUMENT")
            if len(matching_todos) == 1:
                todo = matching_todos[0]
                step_id = str(todo.get("id") or "").strip()
            elif target_id not in required_targets:
                raise AppError("请先声明视觉验收目标", "INVALID_ARGUMENT")
        verifying = bool(target_id)
        restored_step_rule = ((run.get("visualStepRules") or {}).get(step_id) or {}) if step_id else {}
        restored_target_rule = (run.get("visualRules") or {}).get(target_id) or {}
        if todo:
            rules = {
                **restored_target_rule,
                **restored_step_rule,
                **{k: v for k, v in todo.items() if v is not None},
            }
        else:
            rules = restored_target_rule or (run.get("visualTargets") or {}).get(target_id) or {}

        ignored = args.get("ignoreRegions", rules.get("ignoreRegions") or [])
        if verifying and ignored != (rules.get("ignoreRegions") or []):
            raise AppError("忽略范围与验收声明不一致", "INVALID_ARGUMENT")
        if ignored is not None and ignored != []:
            if not isinstance(ignored, list) or len(ignored) > 256:
                raise AppError("ignoreRegions 必须为最多 256 个矩形的数组", "INVALID_ARGUMENT")
            for rect in ignored:
                try:
                    pixel_bounds(rect, 2**31, 2**31)
                except ValueError as err:
                    raise AppError(str(err), "INVALID_ARGUMENT") from err

        diff_threshold_pct = _parse_diff_threshold_pct(args.get("diffThresholdPct"))
        raw_regions = args.get("regions")
        if raw_regions is not None:
            if step_id or target_id:
                raise AppError("批量多区域对比 regions 仅用于普通诊断，不能与 stepId/targetId 正式单步验收混用", "INVALID_ARGUMENT")
            if args.get("region") is not None or args.get("selector"):
                raise AppError("regions 批量对比不能与单区 region 或 selector 混用", "INVALID_ARGUMENT")
            if not isinstance(raw_regions, list) or not (1 <= len(raw_regions) <= 16):
                raise AppError("regions 必须为包含 1 到 16 个区域的数组", "INVALID_ARGUMENT")
            top_ref_id = args.get("referenceId")
            top_ref_resolved = await _resolve_image_arg(top_ref_id, "referenceId") if top_ref_id else None
            prepared_items = []
            for idx, item in enumerate(raw_regions):
                if not isinstance(item, dict) or not isinstance(item.get("region"), dict):
                    raise AppError(f"regions[{idx}] 必须包含有效的 region 矩形", "INVALID_ARGUMENT")
                try:
                    norm_region = _normalize_region_rect(item["region"])
                except ValueError as err:
                    raise AppError(f"regions[{idx}].region 无效：{err}", "INVALID_ARGUMENT") from err
                item_ref_region = None
                if item.get("refRegion") is not None:
                    try:
                        item_ref_region = _normalize_region_rect(item["refRegion"])
                    except ValueError as err:
                        raise AppError(f"regions[{idx}].refRegion 无效：{err}", "INVALID_ARGUMENT") from err
                item_ignored = item.get("ignoreRegions") or []
                if not isinstance(item_ignored, list) or len(item_ignored) > 256:
                    raise AppError(f"regions[{idx}].ignoreRegions 无效", "INVALID_ARGUMENT")
                for rect in item_ignored:
                    try:
                        pixel_bounds(rect, 2**31, 2**31)
                    except ValueError as err:
                        raise AppError(f"regions[{idx}].ignoreRegions 无效：{err}", "INVALID_ARGUMENT") from err
                item_ref_id = item.get("referenceId")
                if item_ref_id:
                    r_id, r_ent = await _resolve_image_arg(item_ref_id, f"regions[{idx}].referenceId")
                elif top_ref_resolved is not None:
                    r_id, r_ent = top_ref_resolved
                else:
                    raise AppError(f"regions[{idx}] 缺少 referenceId（且未提供顶层 referenceId）", "INVALID_ARGUMENT")
                r_bytes = _decode_image_b64(r_ent["b64"], f"regions[{idx}].referenceId")
                if item_ref_region is not None:
                    try:
                        r_bytes = crop_png(r_bytes, item_ref_region)
                    except (ValueError, OSError, TypeError) as err:
                        raise AppError(f"regions[{idx}].refRegion 裁剪失败：{err}", "INVALID_ARGUMENT") from err
                else:
                    try:
                        image_size(r_bytes)
                    except (ValueError, OSError, TypeError) as err:
                        raise AppError(f"regions[{idx}].referenceId 图像无法解码：{err}", "INVALID_ARGUMENT") from err
                prepared_items.append({
                    "id": str(item.get("id") or f"region_{idx + 1}").strip() or f"region_{idx + 1}",
                    "region": norm_region,
                    "referenceId": r_id,
                    "refBytes": r_bytes,
                    "ignoreRegions": item_ignored,
                })
            req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
            shot_args: dict[str, object] = {"scale": "css", "type": "png", "fullPage": True}
            if req_tab_id:
                shot_args["tabId"] = req_tab_id
            shot_req = {"runId": run["runId"], "name": "browser_take_screenshot", "args": shot_args}
            try:
                shot_resp = await host("browser.run", shot_req)
                shot = shot_resp.get("result") if isinstance(shot_resp, dict) and isinstance(shot_resp.get("result"), dict) else shot_resp
                if not isinstance(shot, dict) or shot.get("isError"):
                    raise _CaptureUnverifiedError("宿主截图失败")
                if isinstance(shot_resp, dict) and shot_resp.get("tabId") and not shot.get("tabId"):
                    shot = {**shot, "tabId": shot_resp["tabId"]}
                if req_tab_id and shot.get("tabId") and req_tab_id != shot["tabId"]:
                    raise _CaptureUnverifiedError("截图标签页与请求不符")
                if shot.get("fullPage") is False or shot.get("captureScope") == "viewport":
                    raise _CaptureUnverifiedError("批量区域裁剪需要整页截图")
                data = next((p["data"] for p in shot.get("content") or []
                             if isinstance(p, dict) and p.get("type") == "image" and p.get("data")), None)
                if not data:
                    raise _CaptureUnverifiedError("截图未返回有效图像")
                full_png = base64.b64decode(data, validate=True)
                image_size(full_png)
            except _CaptureUnverifiedError as err:
                return {"status": "unverified", "reason": str(err), "compareTraceId": compare_id}
            except Exception as err:
                return {"status": "unverified", "reason": f"截图失败：{err}", "compareTraceId": compare_id}

            region_reports = []
            exceeding_regions = []
            worst_heatmap = None
            worst_score = 101.0
            for item in prepared_items:
                try:
                    cur_crop = crop_png(full_png, item["region"])
                    diff = compare_pngs(
                        item["refBytes"],
                        cur_crop,
                        ignore_regions=item["ignoreRegions"],
                        diff_threshold_pct=diff_threshold_pct,
                    )
                except (ValueError, OSError, TypeError) as err:
                    raise AppError(f"区域 {item['id']} 对比失败：{err}", "INVALID_ARGUMENT") from err
                heatmap_b64 = diff.pop("diffHeatmapB64", None)
                diff.pop("refAlignedB64", None)
                diff.pop("curAlignedB64", None)
                score = float(diff.get("similarityScore") or 0.0)
                region_changed = bool(diff.get("visual_changed"))
                entry_report = {
                    "id": item["id"],
                    "referenceId": item["referenceId"],
                    "region": item["region"],
                    "visual_changed": region_changed,
                    "passed": not region_changed,
                    "similarityScore": diff["similarityScore"],
                    "exceedingCellCount": diff["exceedingCellCount"],
                    "exceedingCells": diff["exceedingCells"],
                    "topDiffCells": diff["topDiffCells"],
                    "geometryDiff": diff["geometryDiff"],
                    "colorDiff": diff["colorDiff"],
                }
                region_reports.append(entry_report)
                if region_changed:
                    exceeding_regions.append(entry_report)
                    if heatmap_b64 and score < worst_score:
                        worst_score = score
                        worst_heatmap = heatmap_b64
            shot_tab_id = str((shot.get("tabId") if isinstance(shot, dict) else "") or "").strip()
            cur_tab_id = shot_tab_id or req_tab_id or str(
                (shot_resp.get("tabId") if isinstance(shot_resp, dict) else "") or run.get("tabId") or ""
            ).strip()
            cur_page_key = str(shot.get("pageKey") or browser_url_key(shot.get("url") or ""))
            raw_rev = shot.get("pageRevision") if shot.get("pageRevision") is not None else shot.get("revision")
            cur_page_rev = None if (isinstance(raw_rev, bool) or raw_rev is None) else int(raw_rev)
            resp = {
                "compareTraceId": compare_id,
                "status": "compared",
                "mode": "batch_regions",
                "captureScope": "full_page",
                "tabId": cur_tab_id,
                "pageKey": cur_page_key,
                "pageRevision": cur_page_rev,
                "diffThresholdPct": round(diff_threshold_pct, 2),
                "visual_changed": any(r["visual_changed"] for r in region_reports),
                "regionCount": len(region_reports),
                "exceedingRegionCount": len(exceeding_regions),
                "regions": region_reports,
                "exceedingRegions": exceeding_regions,
            }
            if exceeding_regions:
                resp["batchFixHint"] = _BATCH_FIX_HINT
            if worst_heatmap:
                resp["content"] = [{"type": "image", "mimeType": "image/png", "data": worst_heatmap}]
            return resp

        parsed_region = args.get("region")
        if parsed_region is not None:
            try:
                parsed_region = _normalize_region_rect(parsed_region)
            except ValueError as err:
                raise AppError(str(err), "INVALID_ARGUMENT") from err
            if args.get("selector") or args.get("targetKind") not in (None, "region"):
                raise AppError("region 仅支持页面坐标，不能与元素或视口混用", "INVALID_ARGUMENT")
        if verifying and rules.get("region") is not None:
            if parsed_region is not None and parsed_region != rules["region"]:
                raise AppError("region 与验收声明不一致", "INVALID_ARGUMENT")
            if parsed_region is None:
                if args.get("selector") or args.get("targetKind") not in (None, "region"):
                    raise AppError("验收声明已绑定 region，不能与元素或视口混用", "INVALID_ARGUMENT")
                parsed_region = {k: int(rules["region"][k]) for k in ("x", "y", "width", "height")}

        default_zone = str(rules.get("zoneId") or "__full_page__").strip() or "__full_page__"
        if parsed_region and default_zone == "__full_page__":
            default_zone = "region:" + ",".join(str(int(parsed_region[k])) for k in ("x", "y", "width", "height"))
        zone_id = str(args.get("zoneId") or default_zone).strip() or default_zone
        if verifying and rules.get("zoneId") and rules["zoneId"] != zone_id:
            raise AppError("步骤区域不匹配", "INVALID_ARGUMENT")

        raw_selector = args.get("selector").strip() if isinstance(args.get("selector"), str) and args["selector"].strip() else ""
        raw_target_kind = str(args.get("targetKind") or "").strip()
        if raw_target_kind and raw_target_kind not in ("full_page", "viewport", "element", "canvas", "region"):
            raise AppError("targetKind 仅支持 full_page / viewport / element / canvas / region", "INVALID_ARGUMENT")
        if raw_target_kind:
            target_kind = raw_target_kind
        elif parsed_region or zone_id != "__full_page__":
            target_kind = "region"
        elif raw_selector:
            target_kind = "element"
        else:
            target_kind = "full_page"
        if raw_selector and target_kind == "viewport":
            raise AppError("viewport 与 selector 冲突", "INVALID_ARGUMENT")
        if target_kind in ("canvas", "element") and not raw_selector:
            raise AppError(f"{target_kind} 目标对比必须提供目标元素/画布容器 selector", "INVALID_ARGUMENT")
        if target_kind == "region" and zone_id == "__full_page__":
            raise AppError("region 局部对比必须提供 region 坐标或非 __full_page__ 的 zoneId", "INVALID_ARGUMENT")
        if target_kind == "full_page" and raw_selector:
            raise AppError("full_page 整页对比不得传局部 selector；若对比指定容器/元素请使用 targetKind='canvas' 或 'element'", "INVALID_ARGUMENT")
        if verifying and target_kind == "region" and not (raw_selector or parsed_region):
            raise AppError("区域验收需要 selector 或 region", "INVALID_ARGUMENT")

        if verifying:
            existing_target = (run.get("visualTargets") or {}).get(target_id) or {}
            if step_id:
                existing_scope = ((existing_target.get("stepScopes") or {}).get(step_id)) or {}
            else:
                existing_scope = existing_target
            if existing_scope:
                if existing_scope.get("zoneId") and existing_scope["zoneId"] != zone_id:
                    raise AppError("验收目标已绑定其他区域", "INVALID_ARGUMENT")
                if "region" in existing_scope and existing_scope["region"] != parsed_region:
                    raise AppError("验收目标已绑定其他坐标区域", "INVALID_ARGUMENT")
            if args.get("runtimeVerified") is False:
                return {"status": "unverified", "reason": "当前页面未确认为运行页", "compareTraceId": compare_id}

        media = getattr(session, "media", None)
        req_target_id_hint = target_id or None

        def _is_direct_attachment_or_derived(entry: dict) -> bool:
            kind = str(entry.get("imageKind") or "")
            tool = str(entry.get("tool") or "")
            raw_purpose = str(entry.get("purpose") or "").strip()
            if kind in ("skill_sample", "browser_screenshot") or tool in ("skill_image_read", "browser_screenshot", "browser_take_screenshot", "browser_visual_compare"):
                return False
            if raw_purpose in ("sample", "observation"):
                return False
            prov = entry.get("provenance")
            if isinstance(prov, dict):
                root_id = str(prov.get("rootSourceId") or prov.get("sourceId") or "").strip()
                root_entry = session.image_store.get(root_id) if root_id else None
                if isinstance(root_entry, dict):
                    r_kind = str(root_entry.get("imageKind") or "")
                    r_tool = str(root_entry.get("tool") or "")
                    r_purpose = str(root_entry.get("purpose") or "").strip()
                    if r_kind in ("skill_sample", "browser_screenshot") or r_tool in ("skill_image_read", "browser_screenshot", "browser_take_screenshot", "browser_visual_compare") or r_purpose in ("sample", "observation"):
                        return False
                    return r_tool == "direct_attachment" or r_kind in ("design_reference", "design_crop") or r_purpose == "reference"
            if tool == "direct_attachment" or kind in ("design_reference", "design_crop") or raw_purpose == "reference":
                return True
            return raw_purpose == ""

        def _has_target_reference_binding(img_id: str | None) -> bool:
            if media is None or not img_id or not req_target_id_hint:
                return False
            resolved_key = media.resolve_alias(img_id) if hasattr(media, "resolve_alias") else img_id
            bindings = getattr(media, "image_bindings", None)
            if not isinstance(bindings, dict):
                return False
            target_map = bindings.get(req_target_id_hint)
            return isinstance(target_map, dict) and target_map.get(resolved_key) == "reference"

        def _is_disallowed_ref(img_id: str | None, entry: dict | None) -> bool:
            if not isinstance(entry, dict):
                return True
            if _has_target_reference_binding(img_id):
                return False
            raw_purpose = str(entry.get("purpose") or "").strip()
            if media is not None and img_id and hasattr(media, "effective_purpose"):
                eff_p = media.effective_purpose(img_id, target_id=req_target_id_hint)
                if eff_p in ("sample", "observation"):
                    return True
                if eff_p == "reference":
                    return not _is_direct_attachment_or_derived(entry)
                return not _is_direct_attachment_or_derived(entry)
            if raw_purpose in ("sample", "observation"):
                return True
            if raw_purpose == "reference":
                return not _is_direct_attachment_or_derived(entry)
            return not _is_direct_attachment_or_derived(entry)

        ref_id = args.get("referenceId")
        if ref_id:
            ref_id, ref_entry = await _resolve_image_arg(ref_id, "referenceId")
            if verifying:
                existing_target = (run.get("visualTargets") or {}).get(target_id) or {}
                bound_ref = existing_target.get("referenceId")
                if bound_ref:
                    resolved_bound = media.resolve_alias(bound_ref) if media is not None and hasattr(media, "resolve_alias") else bound_ref
                    resolved_req = media.resolve_alias(ref_id) if media is not None and hasattr(media, "resolve_alias") else ref_id
                    if resolved_req != resolved_bound and ref_id != bound_ref:
                        raise AppError(f"视觉目标 {target_id} 已绑定参考图 {bound_ref}，禁止临时切换参考图", "INVALID_ARGUMENT")
                elif not (_is_direct_attachment_or_derived(ref_entry) or _has_target_reference_binding(ref_id)):
                    raise AppError("正式验收首次绑定仅允许用户上传图、其裁剪图或已绑定为该目标 reference 的图片", "INVALID_ARGUMENT")
        else:
            if req_target_id_hint and media is not None and isinstance(getattr(media, "image_bindings", None), dict):
                target_map = media.image_bindings.get(req_target_id_hint)
                if isinstance(target_map, dict):
                    bound_for_target = [
                        img_id for img_id, role in target_map.items()
                        if role == "reference"
                    ]
                    if len(bound_for_target) == 1:
                        try:
                            ref_id, ref_entry = await _resolve_image_arg(bound_for_target[0], "referenceId")
                        except AppError:
                            ref_id = None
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
                if len(candidates) == 1:
                    ref_id = candidates[0][0]
                elif len(candidates) > 1:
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
                        for k, ent in candidates[:8]
                    ]
                    raise AppError(
                        "存在多个候选参考图且未明确指定，请从 candidateReferences 中选择并显式传入 referenceId",
                        "AMBIGUOUS_REFERENCE",
                        {"candidateReferences": candidate_info},
                    )
            ref_entry = session.image_store.get(ref_id) if ref_id else None
        if not ref_entry or not ref_entry.get("b64"):
            raise AppError("未找到可用的参考图 referenceId，请先加载或上传图片", "INVALID_ARGUMENT")
        if verifying and not ref_entry.get("version"):
            return {"status": "unverified", "reason": "验收需要有版本记录的图片", "compareTraceId": compare_id}
        ref_bytes = _decode_image_b64(ref_entry["b64"], "referenceId")
        try:
            ref_size = image_size(ref_bytes)
        except (ValueError, OSError, TypeError) as err:
            raise AppError(f"referenceId 图像无法解码：{err}", "INVALID_ARGUMENT") from err

        shot_tool_name = "browser_take_screenshot"
        shot_args: dict[str, object] = {"scale": "css", "type": "png"}
        if target_kind == "full_page" or parsed_region:
            shot_args["fullPage"] = True
        elif target_kind == "viewport":
            shot_args["fullPage"] = False
        if raw_selector:
            shot_args["target"] = raw_selector
        req_tab_id = args.get("tabId").strip() if isinstance(args.get("tabId"), str) and args["tabId"].strip() else ""
        if req_tab_id:
            shot_args["tabId"] = req_tab_id
        shot_req = {"runId": run["runId"], "name": shot_tool_name, "args": shot_args}

        async def capture():
            shot_resp = await host("browser.run", shot_req)
            shot = shot_resp.get("result") if isinstance(shot_resp, dict) and isinstance(shot_resp.get("result"), dict) else shot_resp
            if not isinstance(shot, dict) or shot.get("isError"):
                raise _CaptureUnverifiedError("宿主截图失败")
            if isinstance(shot_resp, dict) and shot_resp.get("tabId") and not shot.get("tabId"):
                shot = {**shot, "tabId": shot_resp["tabId"]}
            if req_tab_id and shot.get("tabId") and req_tab_id != shot["tabId"]:
                raise _CaptureUnverifiedError("截图标签页与请求不符")
            data = next((p["data"] for p in shot.get("content") or []
                         if isinstance(p, dict) and p.get("type") == "image" and p.get("data")), None)
            if not data:
                raise _CaptureUnverifiedError("截图未返回有效图像")
            try:
                png = base64.b64decode(data, validate=True)
                image_size(png)
            except (ValueError, OSError, TypeError) as err:
                raise _CaptureUnverifiedError(f"截图图像损坏：{err}") from err
            if parsed_region:
                if shot.get("fullPage") is False or shot.get("captureScope") == "viewport":
                    raise _CaptureUnverifiedError("区域裁剪需要整页截图")
                png = crop_png(png, parsed_region)
            return shot_resp, shot, png

        if args.get("stabilize", "off") not in ("off", "observe"):
            raise AppError("stabilize 仅支持 off 或 observe", "INVALID_ARGUMENT")
        observe = args.get("stabilize", "observe" if rules.get("requireStable") else "off") == "observe"
        stability = "unstable" if observe else "off"
        try:
            if observe:
                async with asyncio.timeout(3):
                    shot_resp, shot, cur_png = await capture()
                    previous = frame_key(cur_png, ignored, ref_size)
                    consecutive_stable = 0
                    for _ in range(2):
                        await asyncio.sleep(0.2)
                        response, frame, pixels = await capture()
                        if any(frame.get(k) != shot.get(k) for k in ("tabId", "pageKey", "url", "pageRevision", "revision", "captureScope")):
                            raise _CaptureUnverifiedError("采集期间页面或截图范围已变化")
                        shot_resp, shot, cur_png = response, frame, pixels
                        current = frame_key(pixels, ignored, ref_size)
                        if current == previous:
                            consecutive_stable += 1
                            if consecutive_stable >= 1:
                                stability = "stable"
                                break
                        else:
                            consecutive_stable = 0
                        previous = current
            else:
                shot_resp, shot, cur_png = await capture()
        except ValueError as err:
            raise AppError(str(err), "INVALID_ARGUMENT") from err
        except _CaptureUnverifiedError as err:
            return {"status": "unverified", "reason": str(err), "compareTraceId": compare_id,
                    **({"stability": "unstable"} if observe else {})}
        except TimeoutError:
            return {"status": "unverified", "reason": "截图采集超时", "compareTraceId": compare_id,
                    "stability": "unstable" if observe else "off"}
        except Exception as err:
            return {"status": "unverified", "reason": f"截图失败：{err}", "compareTraceId": compare_id}

        shot_tab_id = str((shot.get("tabId") if isinstance(shot, dict) else "") or "").strip()
        cur_tab_id = shot_tab_id or req_tab_id or str(
            (shot_resp.get("tabId") if isinstance(shot_resp, dict) else "") or run.get("tabId") or ""
        ).strip()
        if verifying and rules.get("requirePreview"):
            try:
                live = await host("tab.state", {"runId": run["runId"], "tabId": cur_tab_id})
            except Exception:
                live = None
            if (isinstance(live, dict) and live.get("tabId") == cur_tab_id and live.get("accessible") is True and live.get("exists") is True
                    and shot.get("pageRevision") is not None and live.get("pageRevision") == shot.get("pageRevision") and live.get("url")):
                shot = {**shot, "pageKey": live.get("pageKey") or browser_url_key(live["url"]),
                        "runtimeVerified": bool(rules.get("previewUrl") and live["url"] == rules["previewUrl"])}
            else:
                shot = {**shot, "runtimeVerified": False}
        cur_page_key = str(shot.get("pageKey") or browser_url_key(shot.get("url") or ""))
        raw_rev = shot.get("pageRevision") if shot.get("pageRevision") is not None else shot.get("revision")
        if isinstance(raw_rev, bool) or raw_rev is None:
            cur_page_rev = None
        else:
            try:
                cur_page_rev = int(raw_rev)
            except (TypeError, ValueError):
                cur_page_rev = None
        host_scope = shot.get("captureScope") if isinstance(shot, dict) and isinstance(shot.get("captureScope"), str) and shot["captureScope"].strip() else ""
        if host_scope and not parsed_region:
            capture_scope = host_scope.strip()
        elif parsed_region:
            capture_scope = default_zone
        elif raw_selector:
            capture_scope = f"selector:{raw_selector}"
        elif isinstance(shot, dict) and isinstance(shot.get("fullPage"), bool):
            capture_scope = "full_page" if shot["fullPage"] else "viewport"
        else:
            capture_scope = "full_page" if shot_args.get("fullPage") else "viewport"
        ref_provenance = ref_entry.get("provenance") if isinstance(ref_entry.get("provenance"), dict) else None
        meta = {"compareTraceId": compare_id, "status": "compared", "captureScope": capture_scope,
                "tabId": cur_tab_id, "referenceId": ref_id, "stability": stability,
                "ignoreRegions": ignored, "pageKey": cur_page_key, "pageRevision": cur_page_rev,
                "targetKind": target_kind, "previewVerified": shot.get("runtimeVerified") is True,
                **({"region": parsed_region} if parsed_region is not None else {})}
        if not verifying:
            diff = _compute(ref_entry, cur_png, ignored, diff_threshold_pct=diff_threshold_pct)
            return _result(meta, diff)
        if cur_page_rev is None:
            return {"status": "unverified", "reason": "缺少有效的页面版本号", "compareTraceId": compare_id}
        if rules.get("requireStable") and stability != "stable":
            diff = _compute(ref_entry, cur_png, ignored, diff_threshold_pct=diff_threshold_pct)
            return _result({**meta, "status": "unverified", "reason": "缺少稳定截图"}, diff)
        if rules.get("requirePreview") and shot.get("runtimeVerified") is not True:
            diff = _compute(ref_entry, cur_png, ignored, diff_threshold_pct=diff_threshold_pct)
            return _result({**meta, "status": "unverified", "reason": "缺少可信预览来源"}, diff)
        diff = _compute(ref_entry, cur_png, ignored, diff_threshold_pct=diff_threshold_pct)
        target_ok, target_err, target_rec = register_or_validate_visual_target(
            run,
            target_id=target_id,
            kind=target_kind,
            tab_id=cur_tab_id,
            zone_id=zone_id,
            selector=raw_selector,
            reference_id=ref_id,
            reference_version=ref_entry["version"],
            parent_target_id=args.get("parentTargetId"),
            reference_provenance=ref_provenance,
            step_id=step_id or None,
            region=parsed_region,
            ignore_regions=ignored,
            capture_scope=capture_scope,
            require_stable=bool(rules.get("requireStable")) if "requireStable" in rules else None,
            require_preview=bool(rules.get("requirePreview")) if "requirePreview" in rules else None,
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
        vs = get_visual_state(run, cur_tab_id or None, create=True,
                              set_current=not req_tab_id or cur_tab_id == run.get("tabId"))
        vs["active"] = True
        sync_visual_target(vs, tab_id=cur_tab_id or None, page_key=cur_page_key or None, page_revision=cur_page_rev)
        zone_rev = int((vs.get("zoneRevisions") or {}).get(zone_id, 0))
        obs_id = str((shot.get("attachmentId") if isinstance(shot, dict) else "") or f"obs:{compare_id}").strip()
        obs_ver = f"{obs_id}:p{cur_page_rev}:i{vs.get('implRevision', 0)}"
        ev = {
            **meta,
            "targetId": target_rec["id"],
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
        await session.checkpoint()
        return _result(ev, diff)

    async def compare_images(args):
        left, ref = await _resolve_image_arg(args.get("leftImageId"), "leftImageId")
        right, cur = await _resolve_image_arg(args.get("rightImageId"), "rightImageId")
        ignored = args.get("ignoreRegions", [])
        diff_threshold_pct = _parse_diff_threshold_pct(args.get("diffThresholdPct"))
        right_bytes = _decode_image_b64(cur["b64"], "rightImageId")
        diff = _compute(ref, right_bytes, ignored, left_param="leftImageId", diff_threshold_pct=diff_threshold_pct)
        return _result({"status": "compared", "compareTraceId": session.active_tool_call_id or uuid4().hex,
                        "leftImageId": left, "rightImageId": right, "ignoreRegions": ignored}, diff)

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
            "referenceId": {"type": "string", "description": "参考基准图 ID；省略时优先使用当前参考图"},
            "selector": {"type": "string", "description": "可选：目标元素的 CSS 选择器，与 region 互斥"},
            "region": {
                "type": "object",
                "description": "可选：页面局部像素区域 {x, y, width, height}，裁剪后再与参考图对比",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "width": {"type": "number"},
                    "height": {"type": "number"},
                },
                "required": ["x", "y", "width", "height"],
                "additionalProperties": False,
            },
            "tabId": {"type": "string", "description": "可选：目标运行页标签 ID"},
        },
        "additionalProperties": True,
    }
    mask_schema = {"type": "array", "description": "参考图原始像素坐标，忽略指定矩形区域",
                   "items": {**compare_schema["properties"]["region"], "description": "参考图矩形"}}
    compare_schema["properties"].update({
        **{key: {"type": "string"} for key in ("targetId", "stepId", "zoneId", "parentTargetId")},
        "targetKind": {"type": "string", "enum": ["full_page", "viewport", "element", "canvas", "region"]},
        "ignoreRegions": mask_schema,
        "stabilize": {"type": "string", "enum": ["off", "observe"], "default": "off"},
        "diffThresholdPct": {"type": "number", "description": "可选：超阈值差异分块筛选阈值（百分比，默认 5.0）"},
        "regions": {
            "type": "array",
            "description": "可选：批量多区域诊断（单次整页截图并行对比多个区域，一次返回全部超阈值差异列表，便于一次性批量修复）",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "区域标识"},
                    "region": compare_schema["properties"]["region"],
                    "referenceId": {"type": "string", "description": "可选：该区域对应的参考图 ID（省略时复用顶层 referenceId）"},
                    "refRegion": compare_schema["properties"]["region"],
                    "ignoreRegions": mask_schema,
                },
                "required": ["region"],
            },
        },
    })
    image_schema = {
        "type": "object", "required": ["leftImageId", "rightImageId"], "additionalProperties": False,
        "properties": {
            "leftImageId": {"type": "string"},
            "rightImageId": {"type": "string"},
            "ignoreRegions": mask_schema,
            "diffThresholdPct": {"type": "number", "description": "可选：差异判定阈值百分比（0–100，默认 5）"},
        },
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
        traces = (getattr(getattr(session, "context", None), "chat", None) or {}).get("traces")
        if not is_browser_block_rechecked(run, traces) and (
            tool_name in ("browser_eval", "browser_evaluate", "browser_screenshot", "browser_take_screenshot")
            or (classification == "side_effect" and tool_name != "browser_select")
        ):
            raise AppError("网页控制权归还后须先读取并核实网页任务状态", "BROWSER_RECHECK_REQUIRED")

    registry.register({"type": "function", "function": {
        "name": "image_compare", "description": "比较两张已加载图片（如参考图与局部截图/裁剪图），返回量化像素差异指标和差异热力图，辅助客观定位视觉偏差。",
        "parameters": image_schema}}, compare_images)
    registry.register({"type": "function", "function": {"name": "browser_visual_compare", "description": "当存在参考图且需要核对页面、视口、元素或局部区域还原效果时优先使用：一步完成截图、对齐、并排对比与量化像素差异分析（支持单区 region/element 及多区域 regions 单次截屏批量诊断，自动返回全部超阈值差异列表以支持一次性批量修改），替代反复肉眼截图与裁剪；关联已声明视觉步骤/目标时同时记录验收证据。", "parameters": compare_schema}}, compare_visual, pre_dispatch=_browser_pre_dispatch, domain_update=default_browser_domain_update, streak_scoped=True)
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
