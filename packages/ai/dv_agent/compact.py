"""Zero-dependency two-phase context compaction for long-running agent tasks."""
import asyncio
import copy
import json
import math

DEFAULT_CONTEXT_WINDOW = 131072
COMPACT_TRIGGER_RATIO = 0.80


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return math.ceil(non_ascii * 1.5 + ascii_chars / 3.5)


def estimate_message_tokens(message: dict) -> int:
    total = 8
    content = message.get("content")
    if isinstance(content, str):
        total += estimate_text_tokens(content)
    tool_calls = message.get("tool_calls")
    if tool_calls:
        total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))
    return total


def estimate_messages_tokens(messages: list[dict]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def _prune_tool_content(raw: str) -> str:
    if len(raw) <= 600:
        return raw
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and ("url" in data or "title" in data or "elements" in data):
            compact = {"url": data.get("url", ""), "title": data.get("title", ""), "compacted": True}
            return json.dumps(compact, ensure_ascii=False)
    except (ValueError, TypeError):
        pass
    return raw[:400] + "\n...[已裁剪旧工具输出]"


def prune_tool_outputs(messages: list[dict], keep_recent_turns: int = 2) -> list[dict]:
    """Prune verbose tool outputs in older turns while keeping recent turns intact."""
    user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    protected_from = user_indices[-keep_recent_turns] if len(user_indices) >= keep_recent_turns else 0
    pruned = copy.deepcopy(messages)
    for i in range(protected_from):
        if pruned[i].get("role") == "tool" and isinstance(pruned[i].get("content"), str):
            pruned[i]["content"] = _prune_tool_content(pruned[i]["content"])
    return pruned


def _format_for_summary(previous_summary: str, messages: list[dict]) -> str:
    parts = []
    if previous_summary:
        parts.append("[此前摘要]\n" + previous_summary)
    for msg in messages:
        role = str(msg.get("role", "")).upper()
        content = msg.get("content") or ""
        if msg.get("tool_calls"):
            names = ", ".join(c.get("function", {}).get("name", "") for c in msg["tool_calls"])
            parts.append(f"{role} [调用工具: {names}]: {content}")
        else:
            parts.append(f"{role}: {str(content)[:2000]}")
    return "\n\n".join(parts)


async def _summarize_slice(model_client, model_config: dict, api_key: str, previous_summary: str, messages: list[dict]) -> str:
    prompt = (
        "请将以下历史对话压缩为简洁、高信息密度的结构化摘要，以便后续继续执行任务。"
        "严格保留关键 URL、页面状态、已完成动作、用户约束与未完成事项，使用如下格式：\n"
        "## 当前目标\n...\n"
        "## 已完成操作与结果\n...\n"
        "## 关键页面信息（URL / 数据）\n...\n"
        "## 待处理事项\n...\n\n"
        + _format_for_summary(previous_summary, messages)
    )
    system = {"role": "system", "content": "你是上下文压缩助手，只输出结构化中文摘要，不要调用工具。"}

    async def ignore(_):
        pass

    response = await model_client.complete(model_config, api_key, [system, {"role": "user", "content": prompt}], [], ignore)
    return (response.get("content") or "").strip()


def _assemble(summary: str, messages: list[dict]) -> list[dict]:
    if not summary:
        return messages
    return [{"role": "user", "content": "[历史对话摘要]\n" + summary}, *messages]


async def compact_history(chat: dict, system: dict, model_client, model_config: dict, api_key: str) -> tuple[list[dict], bool]:
    """Return (messages_for_model, state_changed). Preserves chat['messages'] for UI."""
    limit = model_config.get("contextWindow")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 4096:
        limit = DEFAULT_CONTEXT_WINDOW
    trigger = int(limit * COMPACT_TRIGGER_RATIO)

    raw_messages = chat["messages"]
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    upto = compact_state.get("upto", 0)
    if not isinstance(upto, int) or isinstance(upto, bool) or not 0 <= upto <= len(raw_messages):
        upto = 0
    summary = compact_state.get("summary", "") if upto > 0 and isinstance(compact_state.get("summary"), str) else ""

    tail = prune_tool_outputs(raw_messages[upto:], keep_recent_turns=2)
    assembled = _assemble(summary, tail)
    tokens = estimate_messages_tokens([system, *assembled])
    changed = False

    if tokens > trigger and model_client is not None:
        user_indices = [i for i, m in enumerate(tail) if m.get("role") == "user"]
        split_rel = user_indices[-2] if len(user_indices) >= 3 else (user_indices[-1] if len(user_indices) >= 2 else 0)
        if split_rel > 0:
            try:
                new_summary = await _summarize_slice(model_client, model_config, api_key, summary, tail[:split_rel])
                if new_summary:
                    summary = new_summary
                    upto += split_rel
                    chat["compact"] = {"upto": upto, "summary": summary}
                    tail = tail[split_rel:]
                    assembled = _assemble(summary, tail)
                    tokens = estimate_messages_tokens([system, *assembled])
                    changed = True
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    # Safety fallback: drop oldest user turns only if still above hard limit, never emptying current turn.
    while tokens > limit:
        next_user = next((i for i in range(1, len(tail)) if tail[i].get("role") == "user"), None)
        if next_user is None:
            break
        tail = tail[next_user:]
        assembled = _assemble(summary, tail)
        tokens = estimate_messages_tokens([system, *assembled])

    prev_ctx = chat.get("context")
    next_ctx = {"tokens": tokens, "limit": limit, "compacted": bool(summary)}
    if prev_ctx != next_ctx:
        chat["context"] = next_ctx
        changed = True
    return assembled, changed
