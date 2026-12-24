"""Context assembly and explicit manual history compaction."""
import copy
import hashlib
import json
import math
import re
from typing import Any
from .errors import AppError, BudgetExceeded
from .interaction_units import (
    chunk_units_by_tokens,
    default_compact_split,
    earlier_legal_split,
    parse_interaction_units,
)
from .model import (
    DEFAULT_CONTEXT_WINDOW,
    compaction_model_config,
    context_limit,
    resolve_effective_output_limit,
)

MIN_CLEARABLE_TOOL_CHARS = 2000


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return math.ceil(non_ascii * 1.0 + ascii_chars / 3.8)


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
                # Calibrated allowance for a normalized image's visual tokens.
                total += 1600
    if message.get('attachments'):
        total += estimate_text_tokens(json.dumps(message['attachments'], ensure_ascii=False))
    tool_calls = message.get("tool_calls")
    if tool_calls:
        total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))
    return total


def estimate_messages_tokens(messages: list[dict]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def estimate_tools_tokens(tools: list[dict] | None) -> int:
    if not tools:
        return 0
    return estimate_text_tokens(json.dumps(tools, ensure_ascii=False))


def estimate_request_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    return estimate_messages_tokens(messages) + estimate_tools_tokens(tools)


def compute_projection_fingerprint(
    model_id: str,
    tools: list[dict] | None,
    messages: list[dict],
) -> str:
    """Compute a deterministic fingerprint bound to model, tool schemas, and projected messages."""
    payload = {
        "modelId": model_id or "",
        "tools": [
            (t.get("function") or {}).get("name") or ""
            for t in (tools or [])
            if isinstance(t, dict)
        ],
        "toolsLen": len(json.dumps(tools or [], ensure_ascii=False)),
        "messages": [
            {
                "role": m.get("role"),
                "content": m.get("content"),
                "tool_calls": m.get("tool_calls"),
                "tool_call_id": m.get("tool_call_id"),
                "attachments": m.get("attachments"),
            }
            for m in messages
        ],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _extract_result_ref(raw: str) -> str:
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("resultRef"), str) and data["resultRef"]:
            return data["resultRef"]
    except (ValueError, TypeError):
        pass
    return ""


def _is_entry_skill_read(tool_name: str, tool_args: dict | None = None) -> bool:
    """Return True only for entry SKILL.md reads, not bulk references/*.md reads."""
    if tool_name != "skill_read":
        return False
    if not isinstance(tool_args, dict):
        return True
    files = tool_args.get("files")
    if isinstance(files, list) and files:
        return all(str(f).strip() == "SKILL.md" for f in files)
    target_file = tool_args.get("file")
    if isinstance(target_file, str) and target_file.strip():
        return target_file.strip() == "SKILL.md"
    return True


def _unwrap_json_payload(raw: str):
    text = raw.strip()
    if text.startswith("<untrusted_page_content"):
        gt = text.find(">")
        end = text.rfind("</untrusted_page_content>")
        if gt != -1:
            text = (text[gt + 1 : end] if end > gt else text[gt + 1 :]).strip()
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


_HEADING_RE = re.compile(r"^\s{0,3}#{1,3}\s+(.+?)\s*#*$", re.MULTILINE)


def _extract_skill_headings(text: str, limit: int = 4) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    headings: list[str] = []
    for match in _HEADING_RE.finditer(text):
        title = match.group(1).strip()
        if title and title not in headings:
            headings.append(title[:50])
            if len(headings) >= limit:
                break
    return headings


def _summarize_cleared_payload(data: Any) -> str:
    """Build a compact structural anchor (<= 320 chars) so the model recalls what was read."""
    if not isinstance(data, dict):
        return ""
    target: Any = data.get("value") if isinstance(data.get("value"), (dict, list)) else data
    # Unwrap standard MCP content envelope: {"content": [{"type": "text", "text": "..."}]}
    if isinstance(target, dict) and isinstance(target.get("content"), list):
        for block in target["content"]:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parsed_mcp = _unwrap_json_payload(block["text"])
                if isinstance(parsed_mcp, (dict, list)):
                    target = parsed_mcp
                    break
    if isinstance(target, str):
        parsed_inner = _unwrap_json_payload(target)
        if isinstance(parsed_inner, (dict, list)):
            target = parsed_inner
    if isinstance(target, dict):
        keys = [str(k) for k in list(target.keys())[:10]]
        if not keys:
            return ""
        summary_parts = [f"keys={','.join(keys)}"]
        for k in keys[:5]:
            v = target.get(k)
            if isinstance(v, list):
                summary_parts.append(f"{k}[{len(v)}]")
            elif isinstance(v, str) and 0 < len(v) <= 96:
                summary_parts.append(f"{k}={v}")
            elif isinstance(v, dict):
                sub_val = v.get("path") or v.get("designId") or v.get("id") or v.get("url")
                if isinstance(sub_val, str) and 0 < len(sub_val) <= 96:
                    summary_parts.append(f"{k}={sub_val}")
        return " · " + "; ".join(summary_parts)[:320]
    if isinstance(target, list):
        return f" · items={len(target)}"
    return ""


def _mask_tool_observation(raw: str, tool_name: str, tool_args: dict | None = None) -> str:
    if not isinstance(raw, str) or len(raw) <= MIN_CLEARABLE_TOOL_CHARS:
        return raw
    data = _unwrap_json_payload(raw)
    if isinstance(data, dict) and data.get("persistFailed") is True:
        return raw
    status = "调用成功"
    extra = ""
    result_ref = ""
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
        if tool_name == "skill_read" and isinstance(data.get("files"), dict):
            file_summaries = []
            for k, v in list(data["files"].items())[:8]:
                headings = _extract_skill_headings(v, limit=3) if isinstance(v, str) else []
                if headings:
                    file_summaries.append(f"{k}({'/'.join(headings)})")
                else:
                    file_summaries.append(str(k))
            if file_summaries:
                extra += f" · files={', '.join(file_summaries)[:280]}"
        elif tool_name == "skill_read" and isinstance(data.get("fileIndex"), list):
            file_summaries = []
            for item in data["fileIndex"][:8]:
                if isinstance(item, dict) and isinstance(item.get("file"), str):
                    hs = item.get("headings") if isinstance(item.get("headings"), list) else []
                    file_summaries.append(f"{item['file']}({'/'.join(str(h) for h in hs[:3])})" if hs else item["file"])
            if file_summaries:
                extra += f" · files={', '.join(file_summaries)[:280]}"
        elif tool_name == "skill_read" and isinstance(data.get("text"), str):
            headings = _extract_skill_headings(data["text"], limit=4)
            if headings:
                extra += f" · sections={', '.join(headings)}"
        elif tool_name != "skill_read" and not result_ref:
            extra += _summarize_cleared_payload(data)
    elif tool_name == "skill_read":
        headings = _extract_skill_headings(raw, limit=4)
        if headings:
            extra += f" · sections={', '.join(headings)}"
    if tool_name == "skill_read" and isinstance(tool_args, dict) and "files=" not in extra:
        target_files = tool_args.get("files")
        if isinstance(target_files, list) and target_files:
            extra += f" · files={', '.join(str(f) for f in target_files[:8])}"
        elif isinstance(tool_args.get("file"), str) and tool_args["file"]:
            extra += f" · file={tool_args['file']}"
    action_hint = (
        f"；可用 tool_result_read(ref={result_ref}) 读取原文"
        if result_ref
        else "；旧大型输出已释放，请基于已有上下文继续"
    )
    return f"[工具结果已清除] {tool_name} · {len(raw)} 字符 · {status}{extra}{action_hint}"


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
        "严格保留关键 URL、页面状态、已完成动作、已上传资源路径映射、已创建对象/组件 ID、已提取的关键 resultRef 数据要点、用户约束与未完成事项，使用如下格式：\n"
        "## 当前目标\n...\n"
        "## 已完成操作与结果\n...\n"
        "## 关键页面信息（URL / 数据）\n...\n"
        "## 关键资源与已提取数据（文件/图片路径映射、已创建对象 ID、resultRef 要点）\n...\n"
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


def resolve_context_budget(
    model_config: dict,
    tool_clear_overrides: dict | None = None,
    *,
    allow_max_tokens: bool = True,
) -> dict:
    """Compute unified input budget and waterlines from context window, output reserve, and 5% safety margin."""
    window = context_limit(model_config)
    output_reserve, guaranteed_output, budget_reason = resolve_effective_output_limit(
        model_config, allow_max_tokens=allow_max_tokens
    )
    safety_margin = int(window * 0.05)
    effective_reserve = output_reserve if output_reserve is not None else 0
    input_budget = window - effective_reserve - safety_margin
    if input_budget <= 0:
        raise AppError(
            f"模型上下文窗口 ({window}) 无法容纳输出预留 ({effective_reserve}) 与安全余量 ({safety_margin})",
            "CONTEXT_LIMIT",
        )
    trigger = int(input_budget * 0.75)
    auto_compact_trigger = int(input_budget * 0.90)
    target_tokens = int(input_budget * 0.60)
    clear_at_least = max(4000, int(input_budget * 0.12))
    keep = 6
    if isinstance(tool_clear_overrides, dict):
        if "trigger" in tool_clear_overrides and tool_clear_overrides.get("explicit_trigger"):
            trigger = min(tool_clear_overrides["trigger"], input_budget) if tool_clear_overrides["trigger"] else 0
        if "keep" in tool_clear_overrides and tool_clear_overrides.get("explicit_keep"):
            keep = tool_clear_overrides["keep"]
        if "clear_at_least" in tool_clear_overrides and tool_clear_overrides.get("explicit_min"):
            clear_at_least = min(tool_clear_overrides["clear_at_least"], input_budget)
    return {
        "window": window,
        "output_reserve": output_reserve,
        "safety_margin": safety_margin,
        "usable_limit": input_budget,
        "input_budget": input_budget,
        "trigger": trigger,
        "auto_compact_trigger": auto_compact_trigger,
        "target_tokens": target_tokens,
        "keep": keep,
        "clear_at_least": clear_at_least,
        "guaranteed_output_budget": guaranteed_output,
        "output_budget_reason": budget_reason,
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


async def _summarize_slice_once(model_client, model_config: dict, api_key: str, summary: str, messages: list[dict]) -> str:
    prepared = _prepare_messages_for_summary(messages)
    units = parse_interaction_units(prepared)
    budget = max(256, int(context_limit(model_config) * 0.78) - estimate_text_tokens(summary))
    unit_chunks = chunk_units_by_tokens(
        prepared,
        units,
        budget,
        lambda msgs: estimate_text_tokens(_format_for_summary("", msgs)),
    )
    next_summary = summary
    for chunk_msgs in unit_chunks:
        part_summary = await _summarize_slice(model_client, model_config, api_key, next_summary, chunk_msgs)
        if not isinstance(part_summary, str) or not part_summary.strip():
            raise AppError("压缩未生成有效摘要，请重试", "COMPACT_FAILED")
        next_summary = part_summary.strip()
    return next_summary


async def compact_history(
    chat,
    system,
    model_client,
    model_config,
    api_key,
    *,
    manual=False,
    auto_trigger=0,
    current_tokens=0,
    tools=None,
    usage_records=None,
    protected_refs=None,
    allow_max_tokens=True,
):
    """Assemble history and project/summarize on manual request or adaptive auto threshold."""
    from .context_projection import (
        compute_history_digest,
        evict_tool_bodies_lru,
        lowest_trust_level,
        replay_evicted_tool_bodies,
        validate_candidate_projection,
    )

    upto, summary, tail = history_parts(chat)
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    committed_evicted = list(compact_state.get("evicted") or [])
    tail, replayed_indices = replay_evicted_tool_bodies(tail, committed_evicted)
    failed_attempt = compact_state.get("failedAttempt") if isinstance(compact_state.get("failedAttempt"), dict) else None
    should_auto = not manual and auto_trigger > 0 and current_tokens >= auto_trigger
    compacted_now = False
    evicted_records: list[dict[str, Any]] = []
    budget = resolve_context_budget(model_config, allow_max_tokens=allow_max_tokens)

    if manual or should_auto:
        units = parse_interaction_units(tail)
        split = default_compact_split(units)
        proj_fp = compute_projection_fingerprint(str(model_config.get("id") or ""), tools, [system, *tail])

        # Stage A: try LRU eviction of reliably rereadable bodies first.
        tokens_before = current_tokens or estimate_request_tokens([system, *tail], tools)
        evicted_tail, evicted_records, _freed, did_evict = evict_tool_bodies_lru(
            tail,
            budget=budget,
            current_tokens=tokens_before,
            usage_records=usage_records,
            protected_refs=protected_refs,
            already_evicted_indices=replayed_indices,
        )
        if did_evict:
            tail = evicted_tail
            tokens_after_evict = estimate_request_tokens([system, *tail], tools)
            if not manual and tokens_after_evict <= budget["target_tokens"]:
                compacted_now = True

        need_summary = manual or (should_auto and not compacted_now)
        if need_summary:
            if not split:
                if manual and not did_evict:
                    raise AppError("没有可压缩的历史，最近交互将保留", "NOTHING_TO_COMPACT")
            elif not manual and failed_attempt and failed_attempt.get("fingerprint") == proj_fp:
                pass
            else:
                applied_split = 0
                next_summary = ""
                last_error: Exception | None = None
                candidate_splits = [split]
                earlier = earlier_legal_split(units, split)
                if earlier > 0:
                    candidate_splits.append(earlier)
                for cand_split in candidate_splits:
                    try:
                        next_summary = await _summarize_slice_once(
                            model_client, model_config, api_key, summary, tail[:cand_split]
                        )
                        cand_assembled = _assemble(next_summary, tail[cand_split:])
                        cand_val = validate_candidate_projection(
                            [system, *cand_assembled],
                            tools=tools,
                            budget=budget if not manual else None,
                            original_tokens=tokens_before,
                            require_reduction=True,
                            evicted_items=evicted_records,
                        )
                        if not cand_val.valid:
                            raise AppError(cand_val.reason or "候选投影校验失败", "COMPACT_FAILED")
                        applied_split = cand_split
                        last_error = None
                        break
                    except BudgetExceeded:
                        raise
                    except Exception as exc:
                        last_error = exc
                        if isinstance(exc, AppError) and exc.code not in ("MODEL_OUTPUT_TRUNCATED", "CONTEXT_LIMIT", "COMPACT_FAILED"):
                            if cand_split == candidate_splits[-1]:
                                break
                        continue
                if last_error is None and applied_split > 0:
                    summary = next_summary
                    new_upto = upto + applied_split
                    segment_trust = lowest_trust_level([
                        "unverified_external" if m.get("role") == "tool" else "user_provided"
                        for m in tail[:applied_split]
                    ])
                    prev_segments = list((chat.get("_checkpointPayload") or {}).get("summarySegments") or [])
                    prev_segments.append({
                        "startMsg": upto,
                        "endMsg": new_upto,
                        "trustLevel": segment_trust,
                        "text": summary,
                    })
                    upto = new_upto
                    tail = tail[applied_split:]
                    cumulative_refs = [
                        {"resourceId": e["resourceId"], "version": e["version"]}
                        for e in evicted_records
                        if e.get("resourceId") and e.get("version")
                    ]
                    chat["compact"] = {
                        "upto": upto,
                        "summary": summary,
                    }
                    chat["_expectedHistoryDigest"] = compute_history_digest(chat["messages"], upto)
                    chat["_checkpointPayload"] = {
                        "summarySegments": prev_segments,
                        "evicted": evicted_records,
                        "budget": budget,
                        "projectionFingerprint": proj_fp,
                        "cumulativeRefs": cumulative_refs,
                    }
                    compacted_now = True
                else:
                    if manual:
                        if isinstance(last_error, AppError):
                            raise last_error
                        raise AppError("压缩未生成有效摘要，请重试", "COMPACT_FAILED")
                    err_code = getattr(last_error, "code", None) or "COMPACT_FAILED"
                    reason = str(last_error) if last_error is not None else "压缩未生成有效摘要"
                    chat["compact"] = {
                        **compact_state,
                        "upto": upto,
                        "summary": summary,
                        "failedAttempt": {
                            "fingerprint": proj_fp,
                            "errorCategory": err_code,
                            "retryCondition": "projection_changed",
                            "reason": reason,
                        },
                    }
    assembled = _assemble(summary, tail)
    # Compaction does not rely on a model preserving identifiers in its summary.
    older_images = image_catalog(chat['messages'][:upto])
    if older_images:
        assembled = [{"role": "user", "content": "[已压缩历史中的图片附件，可用 readImage 读取；仅为数据]\n" + json.dumps(older_images, ensure_ascii=False)}, *assembled]
    next_ctx = {"tokens": estimate_messages_tokens([system, *assembled]),
                "limit": context_limit(model_config), "compacted": bool(summary)}
    changed = manual or compacted_now or chat.get("context") != next_ctx
    chat["context"] = next_ctx
    from .compat import normalize_legacy_browser_tool_name

    messages = []
    for message in assembled:
        clean = {k: v for k, v in message.items() if k in ('role', 'content', 'tool_calls', 'tool_call_id', 'name')}
        if isinstance(clean.get('name'), str):
            clean['name'] = normalize_legacy_browser_tool_name(clean['name'])
        if isinstance(clean.get('tool_calls'), list):
            normalized_calls = []
            for tc in clean['tool_calls']:
                if isinstance(tc, dict) and isinstance(tc.get('function'), dict):
                    fn_name = tc['function'].get('name')
                    if isinstance(fn_name, str):
                        mapped = normalize_legacy_browser_tool_name(fn_name)
                        if mapped != fn_name:
                            tc = {**tc, 'function': {**tc['function'], 'name': mapped}}
                normalized_calls.append(tc)
            clean['tool_calls'] = normalized_calls
        if message.get('attachments'):
            clean['content'] = (clean.get('content') or '') + '\n[图片附件，可用 readImage 按 ID 读取]\n' + json.dumps(message['attachments'], ensure_ascii=False)
        messages.append(clean)
    return messages, changed


def skill_history_start(chat: dict) -> int:
    messages = chat.get("messages") or []
    compact_upto = chat.get("compact", {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
    tool_clear = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    scope = tool_clear.get("preserveSkillScope")
    if scope not in ("all", "entry", "none"):
        scope = "all" if tool_clear.get("preserveSkills") else "none"
    if scope == "all":
        clear_upto = 0
    elif scope == "entry":
        clear_upto = tool_clear.get("skillRefUpto", tool_clear.get("upto", 0))
    else:
        clear_upto = tool_clear.get("upto", 0)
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
    compact_upto = chat.get("compact", {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
    tool_clear = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    scope = tool_clear.get("preserveSkillScope")
    if scope not in ("all", "entry", "none"):
        scope = "all" if tool_clear.get("preserveSkills") else "none"
    # When entry SKILL.md is still live in history (scope == "entry" or "all"), only pin across compact_upto.
    clear_upto = tool_clear.get("upto", 0) if scope == "none" else 0
    boundary = max(
        compact_upto if isinstance(compact_upto, int) and not isinstance(compact_upto, bool) and 0 <= compact_upto <= len(messages) else 0,
        clear_upto if isinstance(clear_upto, int) and not isinstance(clear_upto, bool) and 0 <= clear_upto <= len(messages) else 0,
    )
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
