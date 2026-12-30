"""Per-run browser navigation, block-state, and four-state visual invalidation service."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .visual_state import get_visual_state, invalidate_visual_state, iter_visual_states, sync_visual_target
from .visual_verification import mark_visual_evidence_stale, reopen_stale_visual_todos
from .errors import AppError


class StateIntegrityError(AppError):
    def __init__(self):
        super().__init__("关键浏览器状态更新失败，旧视觉验收已作废，请重新验收", "STATE_INTEGRITY_ERROR")


PAGE_MUTATING_TOOLS = {
    # Official @playwright/mcp mutating tools
    "browser_evaluate",
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_select_option",
    "browser_hover",
    "browser_drag",
    "browser_drop",
    "browser_press_key",
    "browser_file_upload",
    "browser_handle_dialog",
    "browser_resize",
    "browser_emulate_media",
    "browser_close",
}


def safe_browser_url(raw: str) -> str:
    try:
        parsed = urlsplit(raw)
        if parsed.scheme in ("https", "http") and parsed.hostname:
            return parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
    except (ValueError, TypeError):
        pass
    return ""


def browser_url_key(url: str) -> str:
    if not safe_browser_url(url):
        return ""
    try:
        normalized = urlsplit(url)._replace(fragment="").geturl()
    except (ValueError, TypeError):
        normalized = url
    return sha256(normalized.encode()).hexdigest()


def browser_block_reason(run: dict) -> str:
    block = run.get("browserBlock")
    if not block:
        return ""
    if block["state"] == "skipped":
        return "网页接管已跳过，所需的浏览器步骤未完成。"
    return f"网页任务尚未核实完成。目标：{block['targetUrl'] or '接管页签'}。"


def set_browser_block(run: dict, traces: list[dict], tab_id: str, target_url: str, landed_url: str, reason: str) -> None:
    run["browserBlock"] = {
        "tabId": tab_id,
        "stepId": next((t["id"] for t in run.get("todos", []) if t.get("status") == "in_progress"), None),
        "targetUrl": safe_browser_url(target_url),
        "targetKey": browser_url_key(target_url),
        "challengeKey": browser_url_key(landed_url) if target_url != landed_url else "",
        "afterTrace": len(traces),
        "reason": reason,
        "state": "blocked",
    }


_BROWSER_RUNTIME_META_KEYS = frozenset({
    "runId",
    "tabId",
    "profileId",
    "pageRevision",
    "revision",
    "timing",
    "durationMs",
    "wallMs",
    "authorizationMs",
    "readOnlyProbeMs",
    "readOnlyProbeReason",
    "trustedReadOnly",
    "executionContext",
    "tabContext",
    "contentHash",
    "callId",
    "outputDir",
    "playwrightOutputs",
    "resources",
    "attachmentId",
    "imageId",
    "imageVersion",
    "imageContentHash",
    "screenshotHash",
    "actualImageHash",
    "previousImageId",
    "executionState",
    "source",
    "tool",
    "visualContextLoaded",
    "compareTraceId",
})


def extract_denoised_browser_text(raw_text: str) -> str:
    """Strip untrusted wrappers and Playwright code/event scaffolding from browser text output."""
    text = str(raw_text or "").strip()
    if not text:
        return ""
    text = re.sub(r'^<untrusted_page_content\s+nonce="[^"]*">\s*', "", text)
    text = re.sub(r"\s*</untrusted_page_content>\s*$", "", text)
    if "### Result" in text:
        after_result = text.split("### Result", 1)[1]
        for marker in ("\n### Ran Playwright code", "\n### Page", "\n### Events", "\n### Console", "\n### New console messages"):
            if marker in after_result:
                after_result = after_result.split(marker, 1)[0]
        text = after_result.strip()
    text = re.sub(r"- \[Screenshot[^\]]*\]\([^\)]+\)", "[Screenshot]", text)
    return text.strip()


def project_browser_result_for_loop(
    tool_name: str,
    args: Any,
    result: Any,
    *,
    explicit_tab_id: str | None = None,
) -> Any:
    """Project a browser tool result into a stable business payload for loop detection.

    - Ordinary screenshots project stable capture scope + status only (pixels/animations/temp IDs stay in observation).
    - Explicit visual compare returns its structured report minus volatile image bytes & trace IDs.
    - Other Playwright MCP outputs extract denoised text/business payload without runtime metadata.
    """
    if tool_name in ("browser_take_screenshot", "browser_screenshot"):
        arg_dict = args if isinstance(args, dict) else {}
        if arg_dict.get("ref") or arg_dict.get("element") or arg_dict.get("selector"):
            scope = "element"
        elif arg_dict.get("fullPage") is True:
            scope = "full_page"
        else:
            scope = "viewport"
        tab_id = str(
            (result.get("tabId") if isinstance(result, dict) else "")
            or explicit_tab_id
            or ""
        )
        return {
            "captureScope": scope,
            "tabId": tab_id,
            "status": "error" if (isinstance(result, dict) and (result.get("error") or result.get("isError"))) else "ok",
        }
    if tool_name in ("browser_visual_compare", "image_compare") and isinstance(result, dict):
        return {
            k: v
            for k, v in result.items()
            if k not in ("content", "compareTraceId", "observationId", "observationVersion", "pageRevision", "implRevision", "zoneRevision")
        }
    if isinstance(result, dict):
        if result.get("source") == "official_playwright_mcp" or (
            isinstance(result.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") == "text" for p in result["content"])
        ):
            parts = []
            for p in result.get("content") or []:
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
                    extracted = extract_denoised_browser_text(p["text"])
                    if extracted:
                        parts.append(extracted)
            if parts:
                return "\n".join(parts)
        return {k: v for k, v in result.items() if k not in _BROWSER_RUNTIME_META_KEYS}
    if isinstance(result, str):
        return extract_denoised_browser_text(result)
    return result


def wrap_untrusted_content(text: str) -> str:
    nonce = uuid4().hex[:12]
    safe_content = text.replace("</untrusted_page_content>", "&lt;/untrusted_page_content&gt;")
    return f'<untrusted_page_content nonce="{nonce}">\n{safe_content}\n</untrusted_page_content>'


class RunBrowserState:
    """Isolated per-run browser navigation, screenshot dedup, and visual invalidation tracker."""

    def __init__(self, browser_navigation: dict[str, dict[str, str]] | None = None) -> None:
        self.browser_navigation: dict[str, dict[str, str]] = (
            browser_navigation if isinstance(browser_navigation, dict) else {}
        )
        self._tab_mutation_seq: dict[str, int] = {}
        self._screenshot_baselines: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def mutation_seq(self, tab_id: str | None) -> int:
        return int(self._tab_mutation_seq.get(str(tab_id or ""), 0))

    def bump_mutation_seq(self, tab_id: str | None) -> int:
        key = str(tab_id or "")
        next_val = int(self._tab_mutation_seq.get(key, 0)) + 1
        self._tab_mutation_seq[key] = next_val
        return next_val

    def clear_tab_screenshots(self, tab_id: str | None) -> None:
        key = str(tab_id or "")
        for k in [k for k in list(self._screenshot_baselines.keys()) if k[1] == key]:
            self._screenshot_baselines.pop(k, None)
        self._tab_mutation_seq.pop(key, None)

    def clear_run_screenshots(self, run_id: str | None = None) -> None:
        if run_id is None:
            self._screenshot_baselines.clear()
            self._tab_mutation_seq.clear()
            return
        rid = str(run_id or "")
        for k in [k for k in list(self._screenshot_baselines.keys()) if k[0] == rid]:
            self._screenshot_baselines.pop(k, None)

    @staticmethod
    def _screenshot_scope_key(run: dict, args: Any, result: dict, *, explicit_tab_id: str | None = None) -> tuple[str, str, str, str]:
        run_id = str(run.get("runId") or "")
        tab_id = str(result.get("tabId") or explicit_tab_id or run.get("tabId") or "")
        arg_dict = args if isinstance(args, dict) else {}
        if arg_dict.get("ref") or arg_dict.get("element") or arg_dict.get("selector"):
            scope = "element"
        elif arg_dict.get("fullPage") is True:
            scope = "full_page"
        else:
            scope = "viewport"
        norm_params = "|".join([
            f"fp={bool(arg_dict.get('fullPage'))}",
            f"ref={str(arg_dict.get('ref') or arg_dict.get('selector') or '')}",
            f"type={str(arg_dict.get('type') or 'png').lower()}",
            f"scale={str(arg_dict.get('scale') or 'device').lower()}",
        ])
        return (run_id, tab_id, scope, norm_params)

    @staticmethod
    def _image_is_readable(media: Any, image_id: str) -> bool:
        if not image_id or media is None:
            return False
        store = getattr(media, "image_store", None)
        if isinstance(store, dict) and image_id in store:
            ent = store.get(image_id)
            if isinstance(ent, dict) and ent.get("b64"):
                return True
        transient = getattr(media, "transient_images", None)
        if isinstance(transient, dict) and image_id in transient:
            return True
        if hasattr(media, "has_image"):
            try:
                return bool(media.has_image(image_id))
            except Exception:
                return False
        return False

    def record_ordinary_screenshot(
        self,
        run: dict,
        args: Any,
        result: Any,
        *,
        media: Any = None,
        explicit_tab_id: str | None = None,
    ) -> bool:
        """Deduplicate ordinary browser_take_screenshot calls per (runId, tabId, captureScope, normalizedParams).

        Explicit visual comparison screenshots never call this method and never overwrite the ordinary baseline.
        Returns True when the screenshot was unchanged since the previous baseline.
        """
        if not isinstance(result, dict):
            return False
        img_hash = str(
            result.get("imageContentHash")
            or result.get("contentHash")
            or result.get("screenshotHash")
            or result.get("actualImageHash")
            or ""
        ).strip()
        if not img_hash:
            return False
        key = self._screenshot_scope_key(run, args, result, explicit_tab_id=explicit_tab_id)
        cur_tab = key[1]
        cur_rev = result.get("pageRevision")
        cur_mut_seq = self.mutation_seq(cur_tab)
        cur_img_id = str(result.get("attachmentId") or result.get("imageId") or "").strip()
        prev = self._screenshot_baselines.get(key)
        if (
            isinstance(prev, dict)
            and prev.get("imageHash") == img_hash
            and prev.get("pageRevision") == cur_rev
            and prev.get("mutationSeq") == cur_mut_seq
        ):
            result["unchangedSinceLastScreenshot"] = True
            prev_id = str(prev.get("imageId") or "").strip()
            if prev_id and self._image_is_readable(media, prev_id):
                result["previousImageId"] = prev_id
            result["notice"] = (
                "当前画面像素与上次截图完全一致，期间未发生可见变更，无需重复截图或重复裁剪。"
            )
            return True
        self._screenshot_baselines[key] = {
            "imageHash": img_hash,
            "pageRevision": cur_rev,
            "mutationSeq": cur_mut_seq,
            "imageId": cur_img_id,
        }
        return False

    def on_tool_outcome(self, run, trace, tool_name, args, result, **kwargs):
        try:
            return self._apply_tool_outcome(run, trace, tool_name, args, result, **kwargs)
        except Exception as error:
            # Independent fallback: do not invoke the failed invalidation hook again.
            for vs in iter_visual_states(run):
                vs["verifiedZones"] = {}
                vs["fullPageVerifiedRevision"] = None
                revision = vs.get("implRevision", 0)
                vs["implRevision"] = (revision if isinstance(revision, int) else 0) + 1
            media = kwargs.get("media")
            if media is not None:
                if hasattr(media, "clear_all_screenshots"):
                    media.clear_all_screenshots()
                else:
                    transient = getattr(media, "transient_images", None)
                    if isinstance(transient, dict):
                        for k in [k for k in list(transient.keys()) if isinstance(k, str) and k.startswith("browser_screenshot:")]:
                            transient.pop(k, None)
                    store = getattr(media, "image_store", None)
                    if isinstance(store, dict):
                        for k in [k for k in list(store.keys()) if isinstance(k, str) and k.startswith("browser_screenshot:")]:
                            store.pop(k, None)
            run.update(executionOutcome="incomplete", stopReason="state_integrity_error",
                       outcomeReason="关键浏览器状态更新失败，需重新验收", stateIntegrityError=str(error))
            raise StateIntegrityError() from error

    def _apply_tool_outcome(
        self,
        run: dict,
        trace: dict,
        tool_name: str,
        args: Any,
        result: Any,
        *,
        status: str,
        media: Any = None,
        round_idx: int | None = None,
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply domain outcomes; failed means the trusted caller confirmed no effect.

        Errors after dispatch use unknown. Tool-supplied text or effectState is
        never sufficient to establish that a browser operation had no effect.
        """
        caps = capabilities if isinstance(capabilities, dict) else {}
        is_navigation = (
            caps.get("access") == "navigation"
            if "access" in caps
            else tool_name in ("browser_navigate", "browser_navigate_back")
        )
        is_mutating = (
            bool(caps["mutatesPage"]) and not is_navigation
            if "mutatesPage" in caps
            else tool_name in PAGE_MUTATING_TOOLS
        )
        if is_mutating and tool_name == "browser_evaluate" and status == "succeeded":
            from .tool_executor import is_readonly_eval_call
            if is_readonly_eval_call(result):
                is_mutating = False
        is_tab_select = (
            tool_name == "browser_tabs"
            and isinstance(args, dict)
            and args.get("action") in ("select", "new")
        )
        may_have_side_effect = (
            status == "succeeded"
            or status in ("cancelled", "unknown")
        )
        target_tab_id = None
        if isinstance(result, dict) and isinstance(result.get("tabId"), str) and result["tabId"].strip():
            target_tab_id = result["tabId"].strip()
        elif isinstance(args, dict) and isinstance(args.get("tabId"), str) and args["tabId"].strip():
            target_tab_id = args["tabId"].strip()
        elif isinstance(run.get("tabId"), str) and run["tabId"].strip():
            target_tab_id = run["tabId"].strip()

        if is_tab_select and status == "succeeded":
            # Switch active visualState view to the selected tab without clearing
            # other tabs' verified visualStates or multi-tab screenshot caches.
            selected_vs = get_visual_state(run, target_tab_id, create=True, set_current=True)
            if isinstance(selected_vs, dict) and isinstance(result, dict):
                sel_page_key = str(result.get("pageKey") or browser_url_key(result.get("url") or ""))
                sel_rev = int(result["revision"]) if isinstance(result.get("revision"), int) else None
                sync_visual_target(selected_vs, tab_id=target_tab_id, page_key=sel_page_key or None, page_revision=sel_rev)

        if (is_mutating or is_navigation) and may_have_side_effect:
            self.bump_mutation_seq(target_tab_id)
            if tool_name == "browser_close" or (
                tool_name == "browser_tabs" and isinstance(args, dict) and args.get("action") == "close"
            ):
                self.clear_tab_screenshots(target_tab_id)
            if media is not None:
                is_page_boundary = is_navigation or tool_name == "browser_close" or status in ("cancelled", "unknown")
                try:
                    if is_page_boundary:
                        media.invalidate_latest_screenshot(
                            round_idx=round_idx,
                            tab_id=target_tab_id,
                            clear_history=True,
                            keep_store=True,
                        )
                    else:
                        media.invalidate_latest_screenshot(
                            round_idx=round_idx,
                            tab_id=target_tab_id,
                            demote_to_history=True,
                            reason=f"执行 {tool_name} 后页面可能已变更",
                        )
                except TypeError:
                    try:
                        media.invalidate_latest_screenshot(round_idx=round_idx, tab_id=target_tab_id)
                    except TypeError:
                        media.invalidate_latest_screenshot(round_idx=round_idx)
            vs = get_visual_state(run, target_tab_id, create=False, set_current=is_navigation)
            if isinstance(vs, dict) and vs.get("active"):
                # Only allow zone-scoped invalidation when the tool succeeded cleanly;
                # cancelled/unknown outcomes conservatively invalidate all zones.
                attr_zone = None
                if status == "succeeded" and is_mutating and isinstance(args, dict):
                    raw_zone = args.get("zoneId")
                    if isinstance(raw_zone, str) and raw_zone.strip():
                        attr_zone = raw_zone.strip()
                nav_page_key = None
                nav_page_rev = None
                if is_navigation and status == "succeeded" and isinstance(result, dict):
                    nav_page_key = str(result.get("pageKey") or browser_url_key(result.get("url") or "")) or None
                    if isinstance(result.get("revision"), int):
                        nav_page_rev = int(result["revision"])
                invalidate_visual_state(
                    vs,
                    zone_id=attr_zone,
                    tab_id=target_tab_id,
                    page_key=nav_page_key,
                    page_revision=nav_page_rev,
                )
                mark_visual_evidence_stale(run, tab_id=target_tab_id, zone_id=attr_zone)
                reopen_stale_visual_todos(run, tab_id=target_tab_id, zone_id=attr_zone)

        mutated_page = status == "succeeded" and is_mutating
        reset_streak = False
        last_url: str | None = None

        if status == "succeeded" and isinstance(result, dict):
            is_page_read = tool_name in ("browser_read", "browser_snapshot", "browser_find")
            read_page_key = result.pop("pageKey", None) if is_page_read else None
            if is_page_read:
                read_vs = get_visual_state(run, target_tab_id, create=False)
                if isinstance(read_vs, dict) and read_vs.get("active"):
                    r_key = str(read_page_key or browser_url_key(result.get("url") or ""))
                    r_rev = int(result["pageRevision"]) if isinstance(result.get("pageRevision"), int) else (
                        int(result["revision"]) if isinstance(result.get("revision"), int) else None
                    )
                    if sync_visual_target(read_vs, tab_id=target_tab_id, page_key=r_key or None, page_revision=r_rev):
                        mark_visual_evidence_stale(run, tab_id=target_tab_id)
                        reopen_stale_visual_todos(run, tab_id=target_tab_id)
            if isinstance(result.get("url"), str) and result["url"]:
                last_url = result["url"]
            if is_navigation and result.get("requestedUrl"):
                self.browser_navigation[run["tabId"]] = {
                    "requestedUrl": result["requestedUrl"],
                    "landingUrl": safe_browser_url(result.get("url", "")),
                }
            if is_navigation:
                req_url = str(result.get("requestedUrl") or "")
                landed_url = str(result.get("url") or "")
                if result.get("redirected") is True and req_url and landed_url and safe_browser_url(req_url) != safe_browser_url(landed_url):
                    run["pendingNavigationTarget"] = {"requestedUrl": req_url, "landedUrl": landed_url}
                elif result.get("redirected") is False:
                    run.pop("pendingNavigationTarget", None)
            elif is_page_read and isinstance(run.get("pendingNavigationTarget"), dict):
                if safe_browser_url(run["pendingNavigationTarget"].get("requestedUrl", "")) == safe_browser_url(result.get("url", "")):
                    run.pop("pendingNavigationTarget", None)
            elif tool_name in ("browser_handoff", "ask_user") and not result.get("cancelled"):
                run.pop("pendingNavigationTarget", None)

            if run.get("browserBlock") and (is_navigation or is_page_read):
                trace["browserTabId"] = target_tab_id or run["tabId"]
                has_read_body = bool(
                    str(result.get("text") or "").strip()
                    or result.get("tables")
                    or result.get("links")
                    or (isinstance(result.get("content"), list) and any(
                        isinstance(p, dict) and p.get("type") == "text" and str(p.get("text") or "").strip()
                        for p in result["content"]
                    ))
                )
                if is_page_read and result.get("url") and has_read_body:
                    ev_tab = target_tab_id or run["tabId"]
                    trace["browserEvidence"] = {
                        "tabId": ev_tab,
                        "url": safe_browser_url(result["url"]),
                        "pageKey": read_page_key or browser_url_key(result["url"]),
                        "source": "page_read",
                        "toolName": tool_name,
                    }
                    block = run.get("browserBlock")
                    if isinstance(block, dict) and block.get("state") == "skipped" and ev_tab == block.get("tabId"):
                        block["recheckedAfterSkip"] = True
            if tool_name == "browser_handoff" and result.get("resumed"):
                reset_streak = True
            if result.get("navigated") is True:
                reset_streak = True

        return {"mutated_page": mutated_page, "reset_streak": reset_streak, "last_url": last_url}


def is_browser_block_rechecked(run: dict, traces: list[dict] | None = None) -> bool:
    """Return True if there is no active browserBlock, or a skipped block has valid post-skip page-read evidence."""
    block = run.get("browserBlock") if isinstance(run, dict) else None
    if not isinstance(block, dict):
        return True
    if block.get("state") != "skipped":
        return False
    if block.get("recheckedAfterSkip") is True:
        return True
    if not isinstance(traces, list):
        return False
    after_idx = int(block.get("afterTrace") or 0)
    run_id = run.get("runId")
    block_tab = block.get("tabId")
    for trace in traces[after_idx:]:
        if not isinstance(trace, dict):
            continue
        if trace.get("runId") != run_id or trace.get("invocationStatus") != "succeeded":
            continue
        if trace.get("browserTabId") != block_tab:
            continue
        ev = trace.get("browserEvidence")
        if not isinstance(ev, dict) or ev.get("tabId") != block_tab or not ev.get("pageKey"):
            continue
        source = ev.get("source")
        if source and source != "page_read":
            continue
        if source == "page_read" or trace.get("toolName") in ("browser_read", "browser_snapshot", "browser_find"):
            return True
    return False


def ensure_browser_state(rt: Any) -> RunBrowserState:
    """Return RunBrowserState attached to rt, or bind one for SimpleNamespace test stubs."""
    state = getattr(rt, "browser_state", None)
    if isinstance(state, RunBrowserState):
        return state
    existing_nav = getattr(rt, "browser_navigation", None)
    state = RunBrowserState(existing_nav if isinstance(existing_nav, dict) else None)
    try:
        rt.browser_state = state
        if not isinstance(existing_nav, dict):
            rt.browser_navigation = state.browser_navigation
    except Exception:
        pass
    return state
