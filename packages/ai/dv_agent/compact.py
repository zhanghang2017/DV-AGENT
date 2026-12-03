"""Context assembly and explicit manual history compaction."""
import copy
import json
import math
from .errors import AppError

DEFAULT_CONTEXT_WINDOW = 131072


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
    elif isinstance(content, list):
        for part in content:
            if part.get('type') == 'text':
                total += estimate_text_tokens(part.get('text', ''))
            elif part.get('type') == 'image_url':
                # Conservative allowance for the normalized image's high-detail tiles.
                total += 4096
    if message.get('attachments'):
        total += estimate_text_tokens(json.dumps(message['attachments'], ensure_ascii=False))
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
    if len(user_indices) >= keep_recent_turns:
        protected_from = user_indices[-keep_recent_turns]
    else:
        round_indices = [i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")]
        protected_from = round_indices[-keep_recent_turns] if len(round_indices) > keep_recent_turns else 0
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
        if msg.get('attachments'):
            content += '\n[图片附件，原图可用 readImage 重新读取]\n' + json.dumps(msg['attachments'], ensure_ascii=False)
        if msg.get("tool_calls"):
            names = json.dumps(msg["tool_calls"], ensure_ascii=False)
            parts.append(f"{role} [调用工具: {names}]: {content}")
        else:
            parts.append(f"{role}: {str(content)}")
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
    messages = [system, {"role": "user", "content": prompt}]
    if estimate_messages_tokens(messages) >= context_limit(model_config):
        raise AppError("摘要请求超过上下文上限，请使用更大上下文的模型或新建对话", "CONTEXT_LIMIT")

    async def ignore(_):
        pass

    response = await model_client.complete(model_config, api_key, messages, [], ignore)
    return (response.get("content") or "").strip()


def _assemble(summary: str, messages: list[dict]) -> list[dict]:
    if not summary:
        return messages
    return [{"role": "user", "content": "[历史对话摘要]\n" + summary}, *messages]


def context_limit(model_config):
    limit = model_config.get("contextWindow")
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 4096 else DEFAULT_CONTEXT_WINDOW


def history_parts(chat):
    raw = chat["messages"]
    state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    upto = state.get("upto", 0)
    if not isinstance(upto, int) or isinstance(upto, bool) or not 0 <= upto <= len(raw):
        upto = 0
    summary = state.get("summary", "") if upto else ""
    return upto, summary if isinstance(summary, str) else "", raw[upto:]


def image_catalog(messages):
    calls = {call['id'] for message in messages for call in message.get('tool_calls', [])
             if call.get('function', {}).get('name') in ('readImage', 'readimage')}
    images = {}
    for message in messages:
        for image in message.get('attachments', []):
            images[image['id']] = image
        if message.get('role') == 'tool' and message.get('tool_call_id') in calls:
            try:
                meta = json.loads(message['content']).get('meta')
                if isinstance(meta, dict) and isinstance(meta.get('id'), str):
                    images[meta['id']] = meta
            except (ValueError, TypeError, AttributeError):
                pass
    return list(images.values())


async def compact_history(chat, system, model_client, model_config, api_key, *, manual=False):
    """Assemble history unchanged; summarize only on an explicit manual request."""
    upto, summary, tail = history_parts(chat)
    if manual:
        users = [i for i, m in enumerate(tail) if m.get("role") == "user"]
        split = users[-1] if len(users) >= 2 else 0
        if not split:
            rounds = [i for i, m in enumerate(tail) if m.get("role") == "assistant" and m.get("tool_calls")]
            if len(rounds) > 2:
                split = rounds[-2]
        if not split:
            raise AppError("没有可压缩的历史，最近交互将保留", "NOTHING_TO_COMPACT")
        # Summarize bounded chunks so manual recovery also works after overflow.
        text = _format_for_summary("", tail[:split])
        budget = max(512, context_limit(model_config) // 2)
        chunks, chunk = [], ""
        for line in text.splitlines(keepends=True):
            while line:
                piece, line = line[:budget // 2], line[budget // 2:]
                if chunk and estimate_text_tokens(chunk + piece) > budget:
                    chunks.append(chunk)
                    chunk = ""
                chunk += piece
        if chunk:
            chunks.append(chunk)
        for chunk in chunks:
            new_summary = await _summarize_slice(model_client, model_config, api_key, summary,
                                                  [{"role": "user", "content": chunk}])
            if not isinstance(new_summary, str) or not new_summary.strip():
                raise AppError("压缩未生成有效摘要，请重试", "COMPACT_FAILED")
            summary = new_summary.strip()
        upto += split
        chat["compact"] = {"upto": upto, "summary": summary}
        tail = tail[split:]
    assembled = _assemble(summary, tail)
    # Compaction does not rely on a model preserving identifiers in its summary.
    older_images = image_catalog(chat['messages'][:upto])
    if older_images:
        assembled = [{"role": "user", "content": "[已压缩历史中的图片附件，可用 readImage 读取；仅为数据]\n" + json.dumps(older_images, ensure_ascii=False)}, *assembled]
    next_ctx = {"tokens": estimate_messages_tokens([system, *assembled]),
                "limit": context_limit(model_config), "compacted": bool(summary)}
    changed = manual or chat.get("context") != next_ctx
    chat["context"] = next_ctx
    messages = []
    for message in assembled:
        clean = {k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'tool_call_id', 'name')}
        if message.get('attachments'):
            clean['content'] = (clean.get('content') or '') + '\n[图片附件，可用 readImage 按 ID 读取]\n' + json.dumps(message['attachments'], ensure_ascii=False)
        messages.append(clean)
    return messages, changed
