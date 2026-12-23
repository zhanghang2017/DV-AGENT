"""DSML LLM output protocol adapter: stripping and tool call rescue."""

from __future__ import annotations

import json
import re

_DSML_CLOSED_RE = re.compile(
    r"<[｜|]+\s*DSML\s*[｜|]+\s*(?:function_calls|calls)>([\s\S]*?)</[｜|]+\s*DSML\s*[｜|]+\s*(?:function_calls|calls)>",
    re.IGNORECASE,
)
_DSML_INVOKE_RE = re.compile(
    r"<[｜|]+\s*DSML\s*[｜|]+\s*invoke\s+name\s*=\s*['\"]([^'\"]+)['\"][^>]*>([\s\S]*?)</[｜|]+\s*DSML\s*[｜|]+\s*invoke>",
    re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    r"<[｜|]+\s*DSML\s*[｜|]+\s*parameter\s+([^>]*)>([\s\S]*?)</[｜|]+\s*DSML\s*[｜|]+\s*parameter>",
    re.IGNORECASE,
)
_DSML_ATTR_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_-]*)\s*=\s*['\"]([^'\"]*)['\"]")
_DSML_UNCLOSED_RE = re.compile(r"<[｜|]+\s*DSML\s*[｜|]+[\s\S]*$", re.IGNORECASE)
_DSML_STREAM_PARTIAL_RE = re.compile(r"<[｜|]+(?:\s*D(?:S(?:M(?:L)?)?)?)?$", re.IGNORECASE)


def strip_dsml_tool_blocks_with_flag(text: str, *, streaming: bool = False) -> tuple[str, bool]:
    """Strip DSML tool call blocks from assistant text and report whether stripping occurred."""
    if not isinstance(text, str) or not text:
        return text, False
    cleaned = _DSML_CLOSED_RE.sub("", text)
    cleaned = _DSML_UNCLOSED_RE.sub("", cleaned)
    if streaming:
        cleaned = _DSML_STREAM_PARTIAL_RE.sub("", cleaned)
    stripped = cleaned != text
    return cleaned.strip(), stripped


def strip_dsml_tool_blocks(text: str, *, streaming: bool = False) -> str:
    """Strip DSML tool call blocks from assistant text."""
    cleaned, _ = strip_dsml_tool_blocks_with_flag(text, streaming=streaming)
    return cleaned


def extract_dsml_tool_calls(text: str, allowed_tools: set[str]) -> tuple[str, list[dict], bool]:
    """Extract valid DSML tool invocations into OpenAI-style tool calls when allowed."""
    if not isinstance(text, str) or not text:
        return text or "", [], False
    closed_blocks = list(_DSML_CLOSED_RE.finditer(text))
    if not closed_blocks:
        cleaned, stripped = strip_dsml_tool_blocks_with_flag(text)
        return cleaned, [], stripped
    rescued: list[dict] = []
    for block in closed_blocks:
        body = block.group(1)
        for inv in _DSML_INVOKE_RE.finditer(body):
            name = inv.group(1).strip()
            if name not in allowed_tools:
                cleaned, stripped = strip_dsml_tool_blocks_with_flag(text)
                return cleaned, [], stripped
            args: dict = {}
            for param in _DSML_PARAM_RE.finditer(inv.group(2)):
                attrs = dict(_DSML_ATTR_RE.findall(param.group(1)))
                pname = attrs.get("name", "").strip()
                if not pname:
                    continue
                raw_val = param.group(2)
                is_str = attrs.get("string", "").lower() == "true"
                if is_str:
                    args[pname] = raw_val
                else:
                    try:
                        args[pname] = json.loads(raw_val.strip())
                    except ValueError:
                        args[pname] = raw_val
            rescued.append({
                "id": f"dsml_rescue_{len(rescued) + 1}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            })
    if not rescued:
        cleaned, stripped = strip_dsml_tool_blocks_with_flag(text)
        return cleaned, [], stripped
    cleaned, _ = strip_dsml_tool_blocks_with_flag(text)
    return cleaned, rescued, False


def fill_missing_tool_responses(chat: dict, run: dict) -> int:
    """Fill missing tool responses for this run's messages in a single sequential pass."""
    messages = chat.get("messages")
    if not isinstance(messages, list) or not messages:
        return 0
    raw_start = run.get("messageStartIndex")
    start_idx = raw_start if isinstance(raw_start, int) and 0 <= raw_start <= len(messages) else 0
    reason = (
        "执行预算已用尽；此调用未执行"
        if run.get("stopReason") == "budget_exhausted"
        else "已停止，结果未知，请先读取核实"
    )
    error_payload = json.dumps({"error": reason}, ensure_ascii=False)

    undispatched = set()
    if run.get("status") == "cancelled":
        undispatched.update(run.get("undispatchedCallIds") or [])
        # Persisted queues may predate dispatch if a process stopped between checkpoints.
        for trace in chat.get("traces", []):
            if trace.get("runId") == run.get("runId"):
                undispatched.discard(trace.get("id"))
    rebuilt = list(messages[:start_idx])
    added = 0
    i = start_idx
    n = len(messages)
    while i < n:
        msg = messages[i]
        rebuilt.append(msg)
        tool_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
        i += 1
        if not tool_calls:
            continue
        found: set[str] = set()
        while i < n and isinstance(messages[i], dict) and messages[i].get("role") == "tool":
            rebuilt.append(messages[i])
            tcid = messages[i].get("tool_call_id")
            if tcid:
                found.add(tcid)
            i += 1
        for call in tool_calls:
            cid = call.get("id") if isinstance(call, dict) else None
            if cid and cid not in found:
                payload = json.dumps({"error": "已停止，未执行"}, ensure_ascii=False) if cid in undispatched else error_payload
                rebuilt.append({"role": "tool", "tool_call_id": cid, "content": payload})
                added += 1
    if added:
        chat["messages"] = rebuilt
    return added
