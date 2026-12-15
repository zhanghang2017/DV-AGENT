"""Per-run browser navigation, block-state, and four-state visual invalidation service."""

from __future__ import annotations

from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .visual_compare import invalidate_visual_state

PAGE_MUTATING_TOOLS = {
    "browser_eval",
    "browser_click",
    "browser_hover",
    "browser_mouse",
    "browser_drag",
    "browser_input",
    "browser_upload_file",
    "browser_select_option",
    "browser_press",
    "browser_select",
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


def wrap_untrusted_content(text: str) -> str:
    nonce = uuid4().hex[:12]
    safe_content = text.replace("</untrusted_page_content>", "&lt;/untrusted_page_content&gt;")
    return f'<untrusted_page_content nonce="{nonce}">\n{safe_content}\n</untrusted_page_content>'


class RunBrowserState:
    """Isolated per-run browser navigation and visual invalidation tracker."""

    def __init__(self, browser_navigation: dict[str, dict[str, str]] | None = None) -> None:
        self.browser_navigation: dict[str, dict[str, str]] = (
            browser_navigation if isinstance(browser_navigation, dict) else {}
        )

    def on_tool_outcome(
        self,
        run: dict,
        trace: dict,
        tool_name: str,
        args: Any,
        result: Any,
        *,
        status: str,
        has_new_images: bool = False,
        media: Any = None,
    ) -> dict[str, Any]:
        """Apply browser navigation and visualState invalidation across succeeded/failed/cancelled/unknown."""
        is_mutating = tool_name in PAGE_MUTATING_TOOLS
        is_navigation = tool_name in ("browser_open", "browser_navigate")
        may_have_side_effect = (
            (status == "succeeded" and not has_new_images)
            or status in ("cancelled", "unknown")
        )
        if (is_mutating or is_navigation) and may_have_side_effect:
            if media is not None:
                media.invalidate_latest_screenshot()
            vs = run.get("visualState")
            if isinstance(vs, dict) and vs.get("active"):
                # Only allow zone-scoped invalidation when the tool succeeded cleanly;
                # cancelled/unknown outcomes conservatively invalidate all zones.
                attr_zone = None
                if status == "succeeded" and is_mutating and isinstance(args, dict):
                    raw_zone = args.get("zoneId")
                    if isinstance(raw_zone, str) and raw_zone.strip():
                        attr_zone = raw_zone.strip()
                invalidate_visual_state(vs, zone_id=attr_zone)

        mutated_page = status == "succeeded" and is_mutating
        reset_streak = False
        last_url: str | None = None

        if status == "succeeded" and isinstance(result, dict):
            read_page_key = result.pop("pageKey", None) if tool_name == "browser_read" else None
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
            elif tool_name == "browser_read" and isinstance(run.get("pendingNavigationTarget"), dict):
                if safe_browser_url(run["pendingNavigationTarget"].get("requestedUrl", "")) == safe_browser_url(result.get("url", "")):
                    run.pop("pendingNavigationTarget", None)
            elif tool_name in ("browser_handoff", "ask_user") and not result.get("cancelled"):
                run.pop("pendingNavigationTarget", None)

            if run.get("browserBlock") and (is_navigation or tool_name == "browser_read"):
                trace["browserTabId"] = run["tabId"]
                if tool_name == "browser_read" and result.get("url") and (
                    str(result.get("text") or "").strip() or result.get("tables") or result.get("links")
                ):
                    trace["browserEvidence"] = {
                        "tabId": run["tabId"],
                        "url": safe_browser_url(result["url"]),
                        "pageKey": read_page_key or browser_url_key(result["url"]),
                    }
            if tool_name == "browser_handoff" and result.get("resumed"):
                reset_streak = True
            if result.get("navigated") is True:
                reset_streak = True

        return {"mutated_page": mutated_page, "reset_streak": reset_streak, "last_url": last_url}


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
