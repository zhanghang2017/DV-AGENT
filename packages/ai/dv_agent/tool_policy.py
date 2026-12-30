"""Application-owned tool classification. Unrecognized tools fail closed."""
import hashlib
import json

READONLY_BROWSER = {
    "browser_snapshot",
    "browser_find",
    "browser_inspect",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_wait_for",
    "browser_visual_compare",
    "readImage",
    "web_search",
    "web_fetch",
}
NAVIGATION_BROWSER = {"browser_navigate", "browser_navigate_back"}
READONLY_INTERNAL = {
    "skill_read",
    "skill_image_read",
    "image_crop",
    "image_compare",
    "tool_result_read",
    "resource_read",
    "resource_list",
    "parallel_tasks",
    "explore",
    "artifact_read",
    "artifact_list",
    "doc_read",
    "tool_search",
}
CONTROL_TOOLS = {"task_state_update", "todo_update", "plan_submit", "verification_submit", "ask_user", "browser_handoff", "browser_task_resolve", "uncertain_action_resolve"}
BUILTIN_SIDE_EFFECT = {"artifact_write", "artifact_edit", "workspace_exec", "artifact_submit"}
DEFERRED_BUILTIN_TOOLS = {
    "browser_drag",
    "browser_drop",
    "browser_resize",
    "browser_emulate_media",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "workspace_exec",
    "browser_tabs",
}
FILESYSTEM_READONLY = {
    "read_file", "read_text_file", "read_media_file", "read_multiple_files",
    "list_directory", "list_directory_with_sizes", "directory_tree", "search_files",
    "get_file_info", "list_allowed_directories",
}
FILESYSTEM_WRITES = {"write_file", "edit_file", "create_directory", "move_file"}


def classification_from_capabilities(caps):
    """Map Host-provided unified ToolCapabilities to runtime classification (fail-closed)."""
    if not isinstance(caps, dict):
        return None
    access = caps.get("access")
    if access == "read":
        return "readonly"
    if access == "navigation":
        return "navigation"
    if access in ("write", "eval", "tab"):
        return "side_effect"
    if access == "unknown":
        return "unknown"
    return None


def builtin_classification(name):
    if name in READONLY_BROWSER | READONLY_INTERNAL:
        return "readonly"
    if name in NAVIGATION_BROWSER:
        return "navigation"
    if name in CONTROL_TOOLS:
        return "control"
    if name in BUILTIN_SIDE_EFFECT:
        return "side_effect"
    if name.startswith("browser_"):
        return "side_effect"
    return "unknown"


def is_deferred_tool(name, protocol=None, source=None):
    """Return True when a tool's full JSON schema should be lazy-loaded via tool_search."""
    if source == "official_playwright_mcp":
        return name in DEFERRED_BUILTIN_TOOLS
    return protocol == "mcp" or name in DEFERRED_BUILTIN_TOOLS


def fingerprint(tool):
    return hashlib.sha256(json.dumps(tool, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def mcp_classification(config, tool):
    name = tool["name"]
    if config.get("provider") == "filesystem" and config.get("id") == "builtin-filesystem":
        if name in FILESYSTEM_READONLY:
            return "readonly"
        if name in FILESYSTEM_WRITES:
            return "side_effect"
    if config.get("builtinTrusted") is True:
        builtin_policies = config.get("builtinToolClassifications")
        if isinstance(builtin_policies, dict):
            declared = builtin_policies.get(name)
            if declared in {"readonly", "side_effect"}:
                return declared
    saved = (config.get("toolPolicies") or {}).get(name) or {}
    if saved.get("fingerprint") == fingerprint(tool) and saved.get("classification") in {"readonly", "side_effect"}:
        return saved["classification"]
    return "unknown"
