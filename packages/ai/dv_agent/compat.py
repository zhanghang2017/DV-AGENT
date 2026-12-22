"""Backward-compatibility translation layer for legacy tool arguments."""

from __future__ import annotations

_LEGACY_COORDINATE_SPACE_MAP = {
    "figma": "source",
}

LEGACY_BROWSER_TOOL_MAP = {
    "browser_eval": "browser_evaluate",
    "browser_read": "browser_snapshot",
    "browser_screenshot": "browser_take_screenshot",
    "browser_open": "browser_navigate",
    "browser_select": "browser_tabs",
    "browser_upload_file": "browser_file_upload",
    "browser_prepare_image": "browser_file_upload",
}


def normalize_legacy_browser_tool_name(name: str) -> str:
    """Translate historical browser tool names to canonical official Playwright MCP names on read."""
    return LEGACY_BROWSER_TOOL_MAP.get(name, name)


def normalize_crop_coordinate_space(raw_space: str) -> str:
    """Translate legacy coordinateSpace aliases into canonical kernel coordinate spaces."""
    key = str(raw_space or "").strip().lower()
    return _LEGACY_COORDINATE_SPACE_MAP.get(key, key)
