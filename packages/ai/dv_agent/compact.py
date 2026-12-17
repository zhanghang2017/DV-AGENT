"""Context assembly and explicit manual history compaction."""
import copy
import json
import math
from .errors import AppError, BudgetExceeded
from .model import compaction_model_config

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
    round_indices = [i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")]
    user_cut = user_indices[-keep_recent_turns] if len(user_indices) >= keep_recent_turns else 0
    round_cut = round_indices[-keep_recent_turns] if len(round_indices) > keep_recent_turns else 0
    protected_from = max(user_cut, round_cut)
    pruned = copy.deepcopy(messages)
    for i in range(protected_from):
        if pruned[i].get("role") == "tool" and isinstance(pruned[i].get("content"), str):
            pruned[i]["content"] = _prune_tool_content(pruned[i]["content"])
    return pruned


def _extract_result_ref(raw: str) -> str:
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("resultRef"), str) and data["resultRef"]:
            return data["resultRef"]
    except (ValueError, TypeError):
        pass
    return ""


def _mask_tool_observation(raw: str, tool_name: str) -> str:
    if len(raw) <= 300:
        return raw
    status = "调用成功"
    extra = ""
    result_ref = ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            if data.get("error") or data.get("isError") is True:
                status = "调用失败"
            url = data.get("url")
            title = data.get("title")
            ref = data.get("resultRef") or data.get("ref")
            if isinstance(ref, str) and ref:
                result_ref = ref
                extra += f" · ref={ref}"
            if isinstance(url, str) and url:
                extra += f" · url={url[:120]}"
            if isinstance(title, str) and title:
                extra += f" · title={title[:80]}"
    except (ValueError, TypeError):
        pass
    action_hint = f"；可用 tool_result_read(ref={result_ref}) 读取原文" if result_ref else "；如需原文请重新调用"
    return f"[工具结果已清除] {tool_name} · {len(raw)} 字符 · {status}{extra}{action_hint}"


def clear_tool_results(
    chat: dict,
    history: list[dict],
    *,
    system: dict | None = None,
    trigger: int = 72_000,
    keep: int = 4,
    clear_at_least: int = 16_000,
    exclude: tuple[str, ...] = (),
) -> tuple[list[dict], bool]:
    """Prefix-cache-friendly threshold-triggered batch tool-result clearing."""
    raw_messages = chat.get("messages") or []
    upto, _, _ = history_parts(chat)
    prefix_len = max(0, len(history) - (len(raw_messages) - upto))
    tc_state = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    raw_upto = tc_state.get("upto", 0)
    if not isinstance(raw_upto, int) or isinstance(raw_upto, bool) or not 0 <= raw_upto <= len(raw_messages):
        raw_upto = 0

    if trigger <= 0 and raw_upto <= upto:
        return history, False

    call_names: dict[str, str] = {}
    for msg in history:
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                call_names[tc["id"]] = (tc.get("function") or {}).get("name") or "tool"

    excluded = set(exclude)
    result = copy.deepcopy(history)
    active_bound = prefix_len + max(0, raw_upto - upto)
    for idx in range(prefix_len, min(len(result), active_bound)):
        msg = result[idx]
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            tname = call_names.get(msg.get("tool_call_id", ""), "tool")
            if tname not in excluded:
                msg["content"] = _mask_tool_observation(msg["content"], tname)

    if trigger <= 0:
        return result, False

    base = ([system] if system else []) + result
    current_tokens = estimate_messages_tokens(base)
    if current_tokens <= trigger:
        return result, False

    tool_indices = [i for i in range(prefix_len, len(result)) if result[i].get("role") == "tool"]

    def _clear_pass(keep_count: int) -> tuple[int, int]:
        nonlocal current_tokens
        if keep_count > 0:
            candidates = tool_indices[:-keep_count] if len(tool_indices) > keep_count else []
        else:
            candidates = tool_indices
        pass_freed = 0
        pass_upto = raw_upto
        for idx in candidates:
            raw_idx = upto + (idx - prefix_len)
            if raw_idx < pass_upto:
                continue
            msg = result[idx]
            content = msg.get("content")
            tname = call_names.get(msg.get("tool_call_id", ""), "tool")
            if tname in excluded or not isinstance(content, str) or len(content) <= 300:
                pass_upto = max(pass_upto, raw_idx + 1)
                continue
            masked = _mask_tool_observation(content, tname)
            saved = max(0, estimate_text_tokens(content) - estimate_text_tokens(masked))
            msg["content"] = masked
            pass_freed += saved
            current_tokens -= saved
            pass_upto = max(pass_upto, raw_idx + 1)
            if pass_freed >= clear_at_least and current_tokens <= trigger:
                break
        return pass_freed, pass_upto

    freed, new_raw_upto = _clear_pass(keep)
    # Fallback when recent tool outputs dominate context and keep=4 cannot bring tokens under trigger.
    if current_tokens > trigger and keep > 1:
        extra_freed, fallback_upto = _clear_pass(1)
        freed += extra_freed
        new_raw_upto = max(new_raw_upto, fallback_upto)

    if freed > 0 and new_raw_upto > raw_upto:
        chat["toolClear"] = {"upto": new_raw_upto}
        return result, True
    return result, False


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


def _prepare_messages_for_summary(messages: list[dict], *, max_tool_chars: int = 1500) -> list[dict]:
    """Keep bounded tool excerpts for summarization while replacing redundant skill_read bodies."""
    call_meta: dict[str, tuple[str, dict]] = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict) or not tc.get("id"):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name") or "tool"
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (ValueError, TypeError):
                args = {}
            call_meta[tc["id"]] = (name, args if isinstance(args, dict) else {})

    prepared = []
    for msg in messages:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            tname, targs = call_meta.get(msg.get("tool_call_id", ""), ("tool", {}))
            if tname == "skill_read":
                skill_id = str(targs.get("id") or "")
                target = targs.get("files") if "files" in targs else (targs.get("file") or "SKILL.md")
                prepared.append({**msg, "content": f"[已读取技能文档: {skill_id} / {target}]"})
                continue
            if len(content) > max_tool_chars:
                ref = _extract_result_ref(content)
                ref_note = f" (resultRef={ref})" if ref else ""
                excerpt = content[:max_tool_chars] + f"\n...[摘要前截断，原长 {len(content)} 字符{ref_note}]"
                prepared.append({**msg, "content": excerpt})
                continue
        prepared.append(msg)
    return prepared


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

    compact_cfg = compaction_model_config(model_config)
    response = await model_client.complete(compact_cfg, api_key, messages, [], ignore)
    return (response.get("content") or "").strip()


def _assemble(summary: str, messages: list[dict]) -> list[dict]:
    if not summary:
        return messages
    return [{"role": "user", "content": "[历史对话摘要]\n" + summary}, *messages]


def context_limit(model_config):
    limit = model_config.get("contextWindow")
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 4096 else DEFAULT_CONTEXT_WINDOW


def resolve_context_budget(model_config: dict, tool_clear_overrides: dict | None = None) -> dict:
    """Compute adaptive token thresholds from the active model context window."""
    window = context_limit(model_config)
    output_reserve = min(16384, max(4096, int(window * 0.12)))
    usable_limit = max(4096, window - output_reserve)
    trigger = int(usable_limit * 0.78)
    auto_compact_trigger = int(usable_limit * 0.88)
    clear_at_least = max(2000, int(usable_limit * 0.15))
    keep = 4
    if isinstance(tool_clear_overrides, dict):
        if "trigger" in tool_clear_overrides and tool_clear_overrides.get("explicit_trigger"):
            trigger = min(tool_clear_overrides["trigger"], usable_limit) if tool_clear_overrides["trigger"] else 0
        if "keep" in tool_clear_overrides and tool_clear_overrides.get("explicit_keep"):
            keep = tool_clear_overrides["keep"]
        if "clear_at_least" in tool_clear_overrides and tool_clear_overrides.get("explicit_min"):
            clear_at_least = min(tool_clear_overrides["clear_at_least"], usable_limit)
    return {
        "window": window,
        "output_reserve": output_reserve,
        "usable_limit": usable_limit,
        "trigger": trigger,
        "auto_compact_trigger": auto_compact_trigger,
        "keep": keep,
        "clear_at_least": clear_at_least,
    }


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


async def compact_history(chat, system, model_client, model_config, api_key, *, manual=False, auto_trigger=0, current_tokens=0):
    """Assemble history and summarize on explicit manual request or adaptive auto threshold."""
    upto, summary, tail = history_parts(chat)
    should_auto = not manual and auto_trigger > 0 and current_tokens >= auto_trigger
    compacted_now = False
    if manual or should_auto:
        users = [i for i, m in enumerate(tail) if m.get("role") == "user"]
        split = users[-1] if len(users) >= 2 else 0
        if not split:
            rounds = [i for i, m in enumerate(tail) if m.get("role") == "assistant" and m.get("tool_calls")]
            if len(rounds) > 2:
                split = rounds[-2]
        if not split:
            if manual:
                raise AppError("没有可压缩的历史，最近交互将保留", "NOTHING_TO_COMPACT")
        else:
            # Summarize bounded chunks after pruning verbose tool payloads so most compactions finish in one pass.
            text = _format_for_summary("", _prepare_messages_for_summary(tail[:split]))
            budget = max(256, int(context_limit(model_config) * 0.78) - estimate_text_tokens(summary))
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
            next_summary = summary
            auto_failed = False
            for chunk in chunks:
                try:
                    part_summary = await _summarize_slice(model_client, model_config, api_key, next_summary,
                                                          [{"role": "user", "content": chunk}])
                except BudgetExceeded:
                    raise
                except Exception:
                    if manual:
                        raise
                    auto_failed = True
                    break
                if not isinstance(part_summary, str) or not part_summary.strip():
                    if manual:
                        raise AppError("压缩未生成有效摘要，请重试", "COMPACT_FAILED")
                    auto_failed = True
                    break
                next_summary = part_summary.strip()
            if not auto_failed:
                summary = next_summary
                upto += split
                chat["compact"] = {"upto": upto, "summary": summary}
                tail = tail[split:]
                compacted_now = True
    assembled = _assemble(summary, tail)
    # Compaction does not rely on a model preserving identifiers in its summary.
    older_images = image_catalog(chat['messages'][:upto])
    if older_images:
        assembled = [{"role": "user", "content": "[已压缩历史中的图片附件，可用 readImage 读取；仅为数据]\n" + json.dumps(older_images, ensure_ascii=False)}, *assembled]
    next_ctx = {"tokens": estimate_messages_tokens([system, *assembled]),
                "limit": context_limit(model_config), "compacted": bool(summary)}
    changed = manual or compacted_now or chat.get("context") != next_ctx
    chat["context"] = next_ctx
    messages = []
    for message in assembled:
        clean = {k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'tool_call_id', 'name')}
        if message.get('attachments'):
            clean['content'] = (clean.get('content') or '') + '\n[图片附件，可用 readImage 按 ID 读取]\n' + json.dumps(message['attachments'], ensure_ascii=False)
        messages.append(clean)
    return messages, changed


def skill_history_start(chat: dict) -> int:
    messages = chat.get("messages") or []
    compact_upto = chat.get("compact", {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
    clear_upto = chat.get("toolClear", {}).get("upto", 0) if isinstance(chat.get("toolClear"), dict) else 0
    return max(
        compact_upto if isinstance(compact_upto, int) and not isinstance(compact_upto, bool) and 0 <= compact_upto <= len(messages) else 0,
        clear_upto if isinstance(clear_upto, int) and not isinstance(clear_upto, bool) and 0 <= clear_upto <= len(messages) else 0,
    )


def _extract_skill_title(text: str) -> str:
    lines = text.splitlines()
    idx = 0
    if lines and lines[0].strip() == "---":
        idx = 1
        while idx < len(lines) and lines[idx].strip() != "---":
            idx += 1
        if idx < len(lines):
            idx += 1
    for line in lines[idx:]:
        stripped = line.strip()
        if stripped:
            return stripped[:80]
    return ""


def _iter_skill_read_records(messages):
    calls = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if fn.get("name") != "skill_read":
                continue
            try:
                parsed = json.loads(fn.get("arguments") or "{}")
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("id"), str) and tc.get("id"):
                calls[tc["id"]] = parsed
        if msg.get("role") == "tool" and msg.get("tool_call_id") in calls:
            call = calls.pop(msg["tool_call_id"])
            raw = msg.get("content") or ""
            if not raw:
                continue
            try:
                body = json.loads(raw)
            except (ValueError, TypeError):
                if "files" not in call and raw.startswith('"') and "...[内容过长已截断" not in raw:
                    yield call["id"], call.get("file") or "SKILL.md", raw.strip('"'), call["id"]
                continue
            if "files" in call:
                if isinstance(body, dict) and isinstance(body.get("files"), dict):
                    resolved_id = body.get("id") if isinstance(body.get("id"), str) else call["id"]
                    for name, value in body["files"].items():
                        if isinstance(value, str):
                            yield call["id"], name, value, resolved_id
            elif isinstance(body, str):
                yield call["id"], call.get("file") or "SKILL.md", body, call["id"]
            elif (
                isinstance(body, dict) and isinstance(body.get("text"), str)
                and not body.get("error") and not body.get("deduplicated")
            ):
                yield call["id"], call.get("file") or "SKILL.md", body["text"], call["id"]


def skill_read_entries(messages):
    for call_id, name, _text, resolved_id in _iter_skill_read_records(messages):
        yield call_id, name
        if resolved_id != call_id:
            yield resolved_id, name


def has_active_skill_read(chat: dict, skill_id: str, skill_file: str) -> bool:
    if not skill_id:
        return False
    return (skill_id, skill_file) in skill_read_entries((chat.get("messages") or [])[skill_history_start(chat):])


def pinned_skill_contents(chat: dict, *, max_total_chars: int = 12000) -> list[dict]:
    """Preserve loaded entry SKILL.md texts across compaction/clearing within a bounded budget."""
    messages = chat.get("messages") or []
    boundary = skill_history_start(chat)
    if boundary <= 0:
        return []
    pinned_by_id: dict[str, dict] = {}
    for _call_id, name, text, resolved_id in _iter_skill_read_records(messages[:boundary]):
        if name == "SKILL.md" and isinstance(text, str) and text.strip():
            pinned_by_id[resolved_id] = {"id": resolved_id, "file": "SKILL.md", "text": text}

    result: list[dict] = []
    remaining = max_total_chars
    for item in pinned_by_id.values():
        if remaining <= 0:
            break
        text = item["text"]
        if len(text) > remaining:
            if not result:
                item = {**item, "text": text[:remaining] + "\n...[技能规范已按预算截断]"}
                result.append(item)
            break
        result.append(item)
        remaining -= len(text)
    return result


def archived_skill_reads(chat: dict) -> list[dict]:
    messages = chat.get("messages") or []
    boundary = skill_history_start(chat)
    archived_ids = {msg.get("tool_call_id") for msg in messages[:boundary] if msg.get("role") == "tool"}
    pinned_ids = {item["id"] for item in pinned_skill_contents(chat)}
    titles: dict[tuple[str, str], str] = {}
    entries: dict[tuple[str, str], None] = {}
    for call_id, name, text, resolved_id in _iter_skill_read_records(messages[:boundary]):
        if name == "SKILL.md" and resolved_id in pinned_ids:
            continue
        entries[(resolved_id, name)] = None
        if resolved_id != call_id and call_id in pinned_ids and name == "SKILL.md":
            continue
        if isinstance(text, str) and text.strip():
            title = _extract_skill_title(text)
            if title:
                titles[(resolved_id, name)] = title
    for trace in chat.get("traces") or []:
        if trace.get("id") not in archived_ids:
            continue
        for resource in trace.get("skillResources") or []:
            if isinstance(resource, dict) and isinstance(resource.get("id"), str) and isinstance(resource.get("file"), str):
                if resource["file"] == "SKILL.md" and resource["id"] in pinned_ids:
                    continue
                entries[(resource["id"], resource["file"])] = None
    output = []
    for skill_id, file in list(entries)[-20:]:
        entry = {"id": skill_id, "file": file}
        if (skill_id, file) in titles:
            entry["title"] = titles[(skill_id, file)]
        output.append(entry)
    return output
