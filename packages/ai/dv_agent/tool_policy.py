"""Application-owned tool classification. Unrecognized tools fail closed."""
import hashlib
import json

READONLY_BROWSER = {"browser_tabs", "browser_read", "browser_wait", "browser_screenshot", "browser_visual_compare", "readImage", "web_search", "web_fetch"}
NAVIGATION_BROWSER = {"browser_navigate"}
READONLY_INTERNAL = {"skill_read", "skill_image_read", "image_crop", "tool_result_read", "parallel_tasks", "artifact_read", "artifact_list", "doc_read", "tool_search"}
CONTROL_TOOLS = {"task_state_update", "todo_update", "plan_submit", "verification_submit", "ask_user", "browser_handoff", "browser_task_resolve", "uncertain_action_resolve"}
BUILTIN_SIDE_EFFECT = {"artifact_write", "artifact_edit", "doc_write", "workspace_exec", "artifact_submit"}
DEFERRED_BUILTIN_TOOLS = {"doc_write", "browser_drag", "workspace_exec", "browser_tabs", "artifact_list"}
FILESYSTEM_READONLY = {
    "read_file", "read_text_file", "read_media_file", "read_multiple_files",
    "list_directory", "list_directory_with_sizes", "directory_tree", "search_files",
    "get_file_info", "list_allowed_directories",
}
FILESYSTEM_WRITES = {"write_file", "edit_file", "create_directory", "move_file"}


def builtin_classification(name):
    if name in READONLY_BROWSER | READONLY_INTERNAL:
        return "readonly"
    if name in NAVIGATION_BROWSER:
        return "navigation"
    if name in CONTROL_TOOLS:
        return "control"
    if name in BUILTIN_SIDE_EFFECT or name.startswith("browser_"):
        return "side_effect"
    return "unknown"


def is_deferred_tool(name, protocol=None):
    """Return True when a tool's full JSON schema should be lazy-loaded via tool_search."""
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
    if config.get("provider") == "figma" and config.get("id") == "builtin-figma":
        if name in {"figma_list_frames", "figma_outline", "figma_render_preview", "figma_read_frame"}:
            return "readonly"
        if name == "figma_download_image":
            return "side_effect"
    saved = (config.get("toolPolicies") or {}).get(name) or {}
    if saved.get("fingerprint") == fingerprint(tool) and saved.get("classification") in {"readonly", "side_effect"}:
        return saved["classification"]
    return "unknown"
