"""Context assembly and explicit manual history compaction."""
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
    compaction_model_config,
    context_limit,
    resolve_effective_output_limit,
)

MIN_CLEARABLE_TOOL_CHARS = 2000
USER_FACTS_VERSION = 1

_SYNTHETIC_USER_PREFIXES = (
    "[历史对话摘要",
    "[用户要求与已确认问答",
    "[原始用户需求",
    "[本轮原始需求摘录]",
    "[当前环境日期",
    "[当前浏览器标签页状态",
    "[可用扩展工具索引",
    "[已加载的技能核心规范",
    "[已归档的技能参考索引",
    "[本轮文件交付状态",
    "[当前工作区可见产物索引",
    "[本轮调研证据索引",
    "[执行预算水位",
    "[模型记录的任务笔记",
    "[任务状态快照",
    "[当前任务清单状态",
    "[上轮中断前存在结果未知的操作",
    "[已归还浏览器控制权]",
    "[网页任务状态]",
    "[执行反馈]",
    "[预算提醒]",
    "[执行状态对齐",
    "[执行进度状态]",
    "[阻塞恢复引导]",
    "以下是当前可用的视觉上下文",
)


def _extract_plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "").strip()
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        ]
        return "\n".join(p for p in parts if p).strip()
    return ""


def _is_synthetic_runtime_user_message(msg: dict, text: str) -> bool:
    if msg.get("origin") == "runtime" or msg.get("isRuntime") is True:
        return True
    if not text:
        return True
    return any(text.startswith(prefix) for prefix in _SYNTHETIC_USER_PREFIXES)


def _parse_ask_user_answers(raw_content: Any, call_questions: list[dict]) -> list[dict]:
    data = _unwrap_json_payload(raw_content) if isinstance(raw_content, str) else raw_content
    if not isinstance(data, dict):
        return []
    if data.get("error") or data.get("isError") is True or data.get("cancelled") is True or data.get("skipped") is True:
        return []
    status = str(data.get("status") or "").strip().lower()
    if status in {"cancelled", "canceled", "skipped", "failed", "unanswered", "pending", "timeout"}:
        return []
    q_by_id = {
        str(q.get("id") or ""): str(q.get("question") or q.get("header") or q.get("id") or "").strip()
        for q in (call_questions or [])
        if isinstance(q, dict) and q.get("id")
    }
    raw_answers = data.get("answers")
    if not isinstance(raw_answers, list):
        return []
    out: list[dict] = []
    for item in raw_answers:
        if not isinstance(item, dict):
            continue
        if item.get("skipped") is True or item.get("cancelled") is True:
            continue
        qid = str(item.get("id") or "").strip()
        labels = [str(v).strip() for v in (item.get("selectedLabels") or []) if str(v).strip()]
        custom = str(item.get("customText") or item.get("answer") or item.get("value") or "").strip()
        parts = [*labels]
        if custom and custom not in parts:
            parts.append(custom)
        if not parts:
            continue
        q_label = str(item.get("question") or item.get("header") or q_by_id.get(qid) or qid or "问题").strip()
        out.append({"id": qid, "question": q_label, "answer": " / ".join(parts)})
    return out


def extract_user_facts(messages: list[dict], upto: int | None = None) -> dict[str, Any]:
    """Extract authoritative verbatim user requirements and answered ask_user Q&As directly from persisted raw messages."""
    limit = len(messages) if upto is None else max(0, min(len(messages), int(upto)))
    ask_calls: dict[str, tuple[list[dict], str]] = {}
    records: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for idx, msg in enumerate(messages[:limit]):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        run_id = str(msg.get("runId") or "").strip()
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict) or not tc.get("id"):
                    continue
                fn = tc.get("function") or {}
                if fn.get("name") != "ask_user":
                    continue
                try:
                    parsed_args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    parsed_args = {}
                questions = parsed_args.get("questions") if isinstance(parsed_args, dict) and isinstance(parsed_args.get("questions"), list) else []
                ask_calls[str(tc["id"])] = (questions, run_id)
            continue
        if role == "user":
            text = _extract_plain_text(msg.get("content"))
            if _is_synthetic_runtime_user_message(msg, text):
                continue
            source_id = str(msg.get("id") or msg.get("messageId") or f"msg:{idx}")
            dedup_key = ("user_message", source_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            records.append({
                "id": source_id,
                "kind": "user_message",
                "seq": idx,
                "runId": run_id,
                "text": text,
            })
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            if not call_id or call_id not in ask_calls:
                continue
            call_questions, call_run_id = ask_calls[call_id]
            answers = _parse_ask_user_answers(msg.get("content"), call_questions)
            if not answers:
                continue
            source_id = str(msg.get("id") or msg.get("messageId") or f"ask_user:{call_id}")
            dedup_key = ("ask_user_answer", source_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            formatted = "; ".join(f"{a['question']} => {a['answer']}" for a in answers)
            records.append({
                "id": source_id,
                "kind": "ask_user_answer",
                "seq": idx,
                "runId": run_id or call_run_id,
                "callId": call_id,
                "answers": answers,
                "text": formatted,
            })
    return {
        "version": USER_FACTS_VERSION,
        "upto": limit,
        "records": records,
    }


def render_user_facts(
    user_facts: dict[str, Any] | None,
    *,
    max_chars: int = 4000,
) -> tuple[str, bool, list[str]]:
    """Render versioned user facts chronologically with override semantics and explicit omission markers."""
    if not isinstance(user_facts, dict):
        return "", False, []
    records = [r for r in (user_facts.get("records") or []) if isinstance(r, dict) and str(r.get("text") or "").strip()]
    if not records:
        return "", False, []
    header = (
        "[用户要求与已确认问答（原始事实，按时间顺序排列；"
        "后续用户修正或补充覆盖先前冲突要求，若与下方摘要冲突以本段为准）]"
    )
    entries: list[tuple[str, str]] = []
    for rec in records:
        rec_id = str(rec.get("id") or f"seq:{rec.get('seq', 0)}")
        tag = "用户要求" if rec.get("kind") == "user_message" else "ask_user 已确认"
        run_tag = f" · run={rec['runId'][:8]}" if rec.get("runId") else ""
        line = f"- [{tag} #{rec_id}{run_tag}] {str(rec['text']).strip()}"
        entries.append((rec_id, line))

    body_budget = max(256, max_chars - len(header) - 160)
    kept_rev: list[str] = []
    omitted_ids: list[str] = []
    used = 0
    truncated = False
    for rec_id, line in reversed(entries):
        needed = len(line) + (1 if kept_rev else 0)
        if used + needed <= body_budget:
            kept_rev.append(line)
            used += needed
        elif not kept_rev:
            # Always keep at least the latest record, explicitly marking truncation (never pretending completeness).
            avail = max(64, body_budget - 48)
            kept_rev.append(line[:avail] + f"…[已按预算截断，完整内容见来源 {rec_id}]")
            used = body_budget
            truncated = True
        else:
            omitted_ids.append(rec_id)
            truncated = True

    omitted_ids.reverse()
    lines = [header]
    if omitted_ids:
        id_preview = ", ".join(omitted_ids[:12]) + (" ..." if len(omitted_ids) > 12 else "")
        lines.append(f"[注意：已按上下文预算省略 {len(omitted_ids)} 条更早原始记录，来源索引: {id_preview}；以下仅为保留片段，非全部历史要求]")
    lines.extend(reversed(kept_rev))
    return "\n".join(lines), truncated, omitted_ids


def user_facts_cover_run(user_facts: dict[str, Any] | None, run_id: str, *, truncated: bool = False) -> bool:
    """Return True when the rendered user facts already completely include the current run's user requirement."""
    if not run_id or truncated or not isinstance(user_facts, dict):
        return False
    return any(
        isinstance(rec, dict)
        and rec.get("kind") == "user_message"
        and str(rec.get("runId") or "") == run_id
        and str(rec.get("text") or "").strip()
        for rec in (user_facts.get("records") or [])
    )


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


def extract_markdown_headings(text: str, *, limit: int = 8, max_len: int = 80) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    headings: list[str] = []
    for match in _HEADING_RE.finditer(text):
        title = match.group(1).strip()
        if title and title not in headings:
            headings.append(title[:max_len])
            if len(headings) >= limit:
                break
    return headings


def _extract_skill_headings(text: str, limit: int = 4) -> list[str]:
    return extract_markdown_headings(text, limit=limit, max_len=50)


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


def _prepare_messages_for_summary(messages: list[dict], *, max_tool_chars: int = 6000) -> list[dict]:
    """Keep high-fidelity head+tail tool excerpts for summarization while replacing redundant skill_read bodies."""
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

    head_chars = max(1000, int(max_tool_chars * 0.68))
    tail_chars = max(400, max_tool_chars - head_chars)
    prepared = []
    for msg in messages:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            tname, targs = call_meta.get(msg.get("tool_call_id", ""), ("tool", {}))
            if tname == "skill_read":
                skill_id = str(targs.get("id") or "")
                target = targs.get("files") if "files" in targs else (targs.get("file") or "SKILL.md")
                headings = _extract_skill_headings(content, limit=6)
                heading_note = f"（章节: {' / '.join(headings)}）" if headings else ""
                prepared.append({**msg, "content": f"[已读取技能文档: {skill_id} / {target}{heading_note}]"})
                continue
            if len(content) > max_tool_chars:
                ref = _extract_result_ref(content)
                if ref:
                    mid_note = f"\n...[已按 {max_tool_chars} 字符摘要节选，原长 {len(content)} 字符；如需原文可通过 resultRef={ref} 读取]...\n"
                else:
                    mid_note = f"\n...[已按 {max_tool_chars} 字符摘要节选，原长 {len(content)} 字符，主对话此前已完整读取]...\n"
                excerpt = content[:head_chars] + mid_note + content[-tail_chars:]
                prepared.append({**msg, "content": excerpt})
                continue
        prepared.append(msg)
    return prepared


async def _summarize_slice(model_client, model_config: dict, api_key: str, previous_summary: str, messages: list[dict]) -> str:
    prompt = (
        "请将以下历史对话压缩为简洁、高信息密度的操作历史与观察摘要，以便后续直接推进执行、无需重复探查。\n"
        "重要约束：用户的原始要求与 ask_user 确认回答已由系统独立原样保存，**禁止在摘要中重写、总结或推断“用户约束/禁止项”**（切勿根据助手的只读查询或报错反推“只能改已有组件/不能新建组件”等未声明限制）。\n"
        "仅记录可观察的操作事实、页面结构、资源映射与待办事项，使用如下格式：\n"
        "## 已完成操作与观察结果\n...\n"
        "## 关键页面与画布结构（URL / 区域坐标 / 已有组件 ID）\n...\n"
        "## 关键资源与已提取数据（文件/图片路径映射、已提取设计稿文案与数值、resultRef 要点、已读技能文档引用）\n...\n"
        "## 待办与下一步事项\n...\n\n"
        + _format_for_summary(previous_summary, messages)
    )
    system = {"role": "system", "content": "你是上下文压缩助手，只输出客观的操作历史与观察摘要（禁止改写或推断用户约束），不要调用工具。"}
    messages = [system, {"role": "user", "content": prompt}]
    if estimate_messages_tokens(messages) >= context_limit(model_config):
        raise AppError("摘要请求超过上下文上限，请使用更大上下文的模型或新建对话", "CONTEXT_LIMIT")

    async def ignore(_):
        pass

    compact_cfg = compaction_model_config(model_config)
    response = await model_client.complete(compact_cfg, api_key, messages, [], ignore)
    return (response.get("content") or "").strip()


def _assemble(
    summary: str,
    messages: list[dict],
    older_images: list[dict] | None = None,
    user_facts: dict[str, Any] | None = None,
) -> list[dict]:
    facts_text, _facts_truncated, _omitted = render_user_facts(user_facts)
    if not facts_text and not summary and not older_images:
        return messages
    parts = []
    if facts_text:
        parts.append(facts_text)
    if summary:
        parts.append("[历史对话摘要]\n" + summary)
    if older_images:
        parts.append(
            "[已压缩历史中的图片附件，可用 readImage 读取；仅为数据]\n"
            + json.dumps(older_images, ensure_ascii=False)
        )
    return [{"role": "user", "content": "\n\n".join(parts)}, *messages]


def _build_deterministic_fallback_summary(
    previous_summary: str,
    messages: list[dict],
    *,
    max_chars: int = 4500,
) -> str:
    """Offline deterministic mechanical compaction when LLM summarization fails near hard context limits."""
    sections: list[str] = ["[确定性操作历史摘要（模型压缩不可用时的硬兜底；用户要求见上方独立事实记录）]"]
    if previous_summary and previous_summary.strip():
        prev = previous_summary.strip()
        if len(prev) > 1800:
            prev = prev[:1800] + "\n...[此前摘要已截断]"
        sections.append("## 此前操作摘要\n" + prev)

    tool_lines: list[str] = []
    call_meta: dict[str, tuple[str, dict]] = {}
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict) or not tc.get("id"):
                    continue
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "tool")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    args = {}
                call_meta[str(tc["id"])] = (name, args if isinstance(args, dict) else {})
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            tname, targs = call_meta.get(cid, (str(msg.get("name") or "tool"), {}))
            raw = str(msg.get("content") or "")
            data = _unwrap_json_payload(raw)
            hints: list[str] = []
            for k in ("url", "nodeId", "file", "path", "id", "designId"):
                v = targs.get(k)
                if isinstance(v, str) and v.strip():
                    hints.append(f"{k}={v.strip()[:80]}")
            if isinstance(data, dict):
                for rk in ("resultRef", "ref", "imageId", "attachmentId", "path", "url"):
                    rv = data.get(rk)
                    if isinstance(rv, str) and rv.strip():
                        hints.append(f"{rk}={rv.strip()[:80]}")
                if data.get("error") or data.get("isError") is True:
                    hints.append("status=failed")
                else:
                    hints.append("status=ok")
            hint_str = (" · " + ", ".join(dict.fromkeys(hints))[:180]) if hints else ""
            tool_lines.append(f"- {tname}{hint_str}")

    if tool_lines:
        sections.append("## 已执行动作与关键引用索引\n" + "\n".join(tool_lines[-24:]))

    combined = "\n\n".join(sections).strip()
    if len(combined) > max_chars:
        combined = combined[: max_chars - 24] + "\n...[已按硬兜底预算截断]"
    return combined


def _select_auto_compact_split(
    units: list,
    tail: list[dict],
    system: dict,
    tools: list[dict] | None,
    budget: dict,
) -> int:
    """Select a legal split retaining 2-4 complete interaction units while aiming for <= target_tokens (50%)."""
    non_frontier = [u for u in units if not u.is_frontier]
    if len(non_frontier) < 2:
        return 0
    summary_allowance = 1800
    target_tail_budget = max(2048, int(budget["target_tokens"]) - summary_allowance)
    user_units = [u for u in non_frontier if u.kind == "user" and u.origin == "user"]
    # Multi-turn conversation: start at the latest user turn boundary (preserving full latest turn when it fits),
    # and only advance into its tool batches if that turn itself exceeds the 50% target budget.
    if len(user_units) >= 2:
        chosen = user_units[-1].start
        if estimate_request_tokens([system, *tail[chosen:]], tools) <= target_tail_budget:
            return chosen
        trailing = [u for u in non_frontier if u.start >= chosen]
        if len(trailing) >= 3:
            max_keep = min(4, len(trailing) - 1)
            min_keep = min(2, max_keep)
            for keep_units in range(max_keep, min_keep - 1, -1):
                cand = trailing[-keep_units].start
                chosen = cand
                if estimate_request_tokens([system, *tail[cand:]], tools) <= target_tail_budget:
                    break
        return chosen

    # Single-turn agent loop: retain 2-4 recent complete tool_batch/interaction units for continuous feel.
    tool_batches = [u for u in non_frontier if u.kind == "tool_batch"]
    pool = tool_batches if len(tool_batches) >= 3 else non_frontier
    max_keep = min(4, len(pool) - 1)
    min_keep = min(2, max_keep)
    chosen = pool[-max_keep].start
    for keep_units in range(max_keep, min_keep - 1, -1):
        cand = pool[-keep_units].start
        chosen = cand
        if estimate_request_tokens([system, *tail[cand:]], tools) <= target_tail_budget:
            break
    return chosen


def resolve_context_budget(
    model_config: dict,
    tool_clear_overrides: dict | None = None,
    *,
    allow_max_tokens: bool = True,
) -> dict:
    """Compute unified input budget and single 80% compaction + 95% hard-fallback waterlines."""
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
    compact_trigger = int(input_budget * 0.80)
    hard_fallback_trigger = int(input_budget * 0.95)
    target_tokens = int(input_budget * 0.50)
    if isinstance(tool_clear_overrides, dict):
        if "trigger" in tool_clear_overrides and tool_clear_overrides.get("explicit_trigger"):
            compact_trigger = min(tool_clear_overrides["trigger"], input_budget) if tool_clear_overrides["trigger"] else 0
    return {
        "window": window,
        "output_reserve": output_reserve,
        "safety_margin": safety_margin,
        "input_budget": input_budget,
        "auto_compact_trigger": compact_trigger,
        "hard_fallback_trigger": hard_fallback_trigger,
        "target_tokens": target_tokens,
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
    window = context_limit(model_config)
    adaptive_max_tool_chars = 6000 if window >= 32768 else max(1500, int(window * 0.12))
    prepared = _prepare_messages_for_summary(messages, max_tool_chars=adaptive_max_tool_chars)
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
    allow_max_tokens=True,
):
    """Assemble Append-only history and run single-pass compaction at 80% with 95% deterministic hard fallback."""
    from .context_projection import (
        compute_history_digest,
        lowest_trust_level,
        replay_evicted_tool_bodies,
        validate_candidate_projection,
    )

    upto, summary, tail = history_parts(chat)
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    committed_evicted = list(compact_state.get("evicted") or [])
    legacy_tc = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    legacy_upto = max(0, int(legacy_tc.get("upto") or 0) - upto)
    if committed_evicted or legacy_upto > 0:
        tail, _replayed = replay_evicted_tool_bodies(tail, committed_evicted, raw_upto=legacy_upto)
    failed_attempt = compact_state.get("failedAttempt") if isinstance(compact_state.get("failedAttempt"), dict) else None
    should_auto = not manual and auto_trigger > 0 and current_tokens >= auto_trigger
    compacted_now = False
    budget = resolve_context_budget(model_config, allow_max_tokens=allow_max_tokens)

    if manual or should_auto:
        units = parse_interaction_units(tail)
        proj_fp = compute_projection_fingerprint(str(model_config.get("id") or ""), tools, [system, *tail])
        tokens_before = current_tokens or estimate_request_tokens([system, *tail], tools)
        split = default_compact_split(units) if manual else _select_auto_compact_split(units, tail, system, tools, budget)
        if manual and not split:
            non_frontier = [u for u in units if not u.is_frontier]
            if len(non_frontier) >= 2:
                split = non_frontier[-1].start

        current_user_turns = sum(1 for u in units if u.kind == "user" and u.origin == "user")
        prev_failures = int((failed_attempt or {}).get("consecutiveFailures") or 0)
        prev_tail_units = (failed_attempt or {}).get("tailUnits")
        prev_user_turns = (failed_attempt or {}).get("userTurns")
        hard_fallback_due = tokens_before >= int(budget["hard_fallback_trigger"])
        in_cooldown = False
        if not manual and failed_attempt and not hard_fallback_due:
            if failed_attempt.get("fingerprint") == proj_fp:
                in_cooldown = True
            elif (
                isinstance(prev_tail_units, int)
                and isinstance(prev_user_turns, int)
                and current_user_turns == prev_user_turns
            ):
                cooldown_units = min(8, max(2, prev_failures * 2))
                if len(units) - prev_tail_units < cooldown_units:
                    in_cooldown = True

        if not split:
            if manual:
                raise AppError("没有可压缩的历史，最近交互将保留", "NOTHING_TO_COMPACT")
        elif in_cooldown:
            pass
        else:
            applied_split = 0
            next_summary = ""
            fallback_mode = None
            last_error: Exception | None = None
            candidate_splits = [split]
            earlier = earlier_legal_split(units, split)
            if earlier > 0 and earlier not in candidate_splits:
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

            # 95% Hard Fallback: when LLM summarization fails near the context ceiling, run offline deterministic mechanical compaction.
            if last_error is not None and not manual and hard_fallback_due:
                non_frontier = [u for u in units if not u.is_frontier]
                fallback_splits = [split]
                if len(non_frontier) >= 2:
                    aggressive_split = non_frontier[-1].start
                    if aggressive_split > split:
                        fallback_splits.append(aggressive_split)
                for fb_split in fallback_splits:
                    det_summary = _build_deterministic_fallback_summary(summary, tail[:fb_split])
                    cand_images = image_catalog(chat["messages"][: upto + fb_split])
                    cand_assembled = _assemble(det_summary, tail[fb_split:], cand_images)
                    cand_val = validate_candidate_projection(
                        [system, *cand_assembled],
                        tools=tools,
                        budget=budget,
                        original_tokens=tokens_before,
                        require_reduction=True,
                    )
                    if cand_val.valid:
                        next_summary = det_summary
                        applied_split = fb_split
                        fallback_mode = "deterministic"
                        last_error = None
                        break

            if last_error is None and applied_split > 0:
                summary = next_summary
                new_upto = upto + applied_split
                user_facts = extract_user_facts(chat["messages"], new_upto)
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
                    **({"fallback": fallback_mode} if fallback_mode else {}),
                })
                upto = new_upto
                tail = tail[applied_split:]
                chat["compact"] = {
                    "upto": upto,
                    "summary": summary,
                    "userFacts": user_facts,
                    **({"fallback": fallback_mode} if fallback_mode else {}),
                }
                chat["_expectedHistoryDigest"] = compute_history_digest(chat["messages"], upto)
                chat["_checkpointPayload"] = {
                    "summarySegments": prev_segments,
                    "evicted": [],
                    "budget": budget,
                    "projectionFingerprint": proj_fp,
                    "cumulativeRefs": [],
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
                        "retryCondition": "cooldown_or_new_turn",
                        "reason": reason,
                        "tailUnits": len(units),
                        "userTurns": current_user_turns,
                        "consecutiveFailures": prev_failures + 1,
                    },
                }

    # Always derive/verify versioned user facts directly from persisted raw messages[:upto]
    # (handles resumed runs and legacy chats without ever trusting old LLM summaries as authoritative constraints).
    user_facts = None
    if upto > 0:
        existing_facts = (chat.get("compact") or {}).get("userFacts") if isinstance(chat.get("compact"), dict) else None
        if (
            isinstance(existing_facts, dict)
            and existing_facts.get("version") == USER_FACTS_VERSION
            and existing_facts.get("upto") == upto
            and isinstance(existing_facts.get("records"), list)
        ):
            user_facts = existing_facts
        else:
            user_facts = extract_user_facts(chat["messages"], upto)
            if isinstance(chat.get("compact"), dict):
                chat["compact"] = {**chat["compact"], "userFacts": user_facts}

    # Pack authoritative user facts + historical operation summary + older image catalog into one unified message.
    older_images = image_catalog(chat['messages'][:upto])
    assembled = _assemble(summary, tail, older_images, user_facts=user_facts)
    next_tokens = estimate_request_tokens([system, *assembled], tools)
    if compacted_now:
        chat["_lastCompactEvent"] = {
            "mode": "manual" if manual else (fallback_mode or "auto"),
            "upto": upto,
            "tokensBefore": tokens_before,
            "tokensAfter": next_tokens,
            "userFactCount": len((user_facts or {}).get("records") or []),
            "projectionFingerprint": proj_fp,
        }
    next_ctx = {"tokens": next_tokens,
                "limit": context_limit(model_config), "compacted": bool(summary or (user_facts and user_facts.get("records")))}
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


def _skill_boundary(chat: dict, *, entry_only: bool = False) -> int:
    messages = chat.get("messages") or []
    compact_upto = chat.get("compact", {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
    tool_clear = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    scope = tool_clear.get("preserveSkillScope")
    if scope not in ("all", "entry", "none"):
        scope = "all" if tool_clear.get("preserveSkills") else "none"
    if scope == "all":
        clear_upto = 0
    elif scope == "entry":
        clear_upto = 0 if entry_only else tool_clear.get("skillRefUpto", tool_clear.get("upto", 0))
    else:
        clear_upto = tool_clear.get("upto", 0)
    return max(
        compact_upto if isinstance(compact_upto, int) and not isinstance(compact_upto, bool) and 0 <= compact_upto <= len(messages) else 0,
        clear_upto if isinstance(clear_upto, int) and not isinstance(clear_upto, bool) and 0 <= clear_upto <= len(messages) else 0,
    )


def skill_history_start(chat: dict) -> int:
    return _skill_boundary(chat, entry_only=False)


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
    boundary = _skill_boundary(chat, entry_only=True)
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
