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


def _strip_untrusted_fence(raw: str) -> str:
    """Strip one or more outer <untrusted_page_content ...>...</untrusted_page_content> fences."""
    text = raw if isinstance(raw, str) else ""
    while True:
        stripped = text.strip()
        if not stripped.startswith("<untrusted_page_content"):
            break
        start_end = stripped.find(">")
        if start_end < 0:
            break
        end_idx = stripped.rfind("</untrusted_page_content>")
        if end_idx > start_end:
            text = stripped[start_end + 1 : end_idx].strip()
        else:
            text = stripped[start_end + 1 :].strip()
            break
    return text


def _is_entry_skill_read(tool_name: str, tool_args: dict[str, Any] | None) -> bool:
    """Return True when a skill_read call loads the entry SKILL.md handbook."""
    if tool_name != "skill_read":
        return False
    args = tool_args if isinstance(tool_args, dict) else {}
    if isinstance(args.get("files"), list):
        files = [str(f or "").strip() for f in args["files"] if str(f or "").strip()]
        return bool(files) and all(f == "SKILL.md" for f in files)
    target = str(args.get("file") or "SKILL.md").strip() or "SKILL.md"
    return target == "SKILL.md"


def _evicted_call_ids(chat: dict) -> set[str]:
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    evicted = compact_state.get("evicted")
    if not isinstance(evicted, list):
        return set()
    return {
        str(item.get("callId") or "").strip()
        for item in evicted
        if isinstance(item, dict) and str(item.get("callId") or "").strip()
    }


def _unwrap_json_payload(raw: str):
    text = _strip_untrusted_fence(raw).strip()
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


_MD_SIGNATURE_RE = re.compile(
    r"(?:^|\n)\s*(?:async\s+)?(?:def|function|class)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
    r"|(?:[A-Za-z_][A-Za-z0-9_]*\.)+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
)


def _extract_text_structure_hints(text: str, *, limit: int = 6) -> str:
    """Deterministically extract compact structural keys/signatures from JSON or Markdown text."""
    if not isinstance(text, str) or not text.strip():
        return ""
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        parsed = _unwrap_json_payload(stripped)
        if isinstance(parsed, dict):
            parts: list[str] = []
            req = parsed.get("required")
            if isinstance(req, list) and req:
                parts.append("req=" + ",".join(str(x) for x in req[:6]))
            props = parsed.get("properties")
            if isinstance(props, dict) and props:
                parts.append("props=" + ",".join(str(k) for k in list(props.keys())[:limit]))
            elif not parts:
                parts.append("keys=" + ",".join(str(k) for k in list(parsed.keys())[:limit]))
            return "; ".join(parts)[:160]
    headings = _extract_skill_headings(text, limit=4)
    sigs: list[str] = []
    for m in _MD_SIGNATURE_RE.finditer(text[:8000]):
        sym = m.group(1) or m.group(2)
        if sym and sym not in sigs and sym not in headings:
            sigs.append(sym)
            if len(sigs) >= 4:
                break
    out_parts: list[str] = []
    if headings:
        out_parts.append("/".join(headings))
    if sigs:
        out_parts.append("syms:" + ",".join(sigs))
    return " | ".join(out_parts)[:160]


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
                sub_val = v.get("path") or v.get("id") or v.get("url") or v.get("file")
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
                hint = _extract_text_structure_hints(v) if isinstance(v, str) else ""
                if hint:
                    file_summaries.append(f"{k}({hint})")
                else:
                    file_summaries.append(str(k))
            if file_summaries:
                extra += f" · files={', '.join(file_summaries)[:360]}"
        elif tool_name == "skill_read" and isinstance(data.get("fileIndex"), list):
            file_summaries = []
            for item in data["fileIndex"][:8]:
                if isinstance(item, dict) and isinstance(item.get("file"), str):
                    hs = item.get("headings") if isinstance(item.get("headings"), list) else []
                    file_summaries.append(f"{item['file']}({'/'.join(str(h) for h in hs[:3])})" if hs else item["file"])
            if file_summaries:
                extra += f" · files={', '.join(file_summaries)[:360]}"
        elif tool_name == "skill_read" and isinstance(data.get("text"), str):
            hint = _extract_text_structure_hints(data["text"])
            if hint:
                extra += f" · sections={hint}"
        elif tool_name != "skill_read" and not result_ref:
            extra += _summarize_cleared_payload(data)
    elif tool_name == "skill_read":
        hint = _extract_text_structure_hints(raw)
        if hint:
            extra += f" · sections={hint}"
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
                is_entry_only = (
                    (isinstance(target, str) and target == "SKILL.md")
                    or (isinstance(target, list) and target == ["SKILL.md"])
                )
                if is_entry_only or len(content) <= 400:
                    prepared.append({**msg, "content": f"[已读取技能文档: {skill_id} / {target}{heading_note}]"})
                else:
                    excerpt_limit = min(1400, max(600, int(max_tool_chars * 0.25)))
                    excerpt = content[:excerpt_limit] + (
                        f"\n...[文档节选 {excerpt_limit}/{len(content)} 字符]..." if len(content) > excerpt_limit else ""
                    )
                    prepared.append({
                        **msg,
                        "content": f"[已读取技能文档: {skill_id} / {target}{heading_note}]\n{excerpt}",
                    })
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
        "请将以下历史对话压缩为极简、高密度的 4 槽位结构化摘要（禁止长篇复述历史过程）。\n"
        "重要约束：用户原始要求与 ask_user 回答已独立保存，**禁止在摘要中重写、总结或推断“用户约束/禁止项”**。\n"
        "严格按如下固定 4 个章节输出（总长度控制在紧凑预算内）：\n"
        "## goal_and_progress\n当前总目标与已完成阶段（3–5 行以内）。\n"
        "## confirmed_facts\n已确认的精确标识符、路径、数值、参数约束与接口要点（原值保留，禁止模糊概括，防止压缩后重复读取）。\n"
        "## active_refs\n已读资源/文档/外存 ref 与简要用途清单（注明核心约束已提取，非必要勿重读全量）。\n"
        "## next_action\n压缩前紧接着要执行的下一步具体动作。\n\n"
        + _format_for_summary(previous_summary, messages)
    )
    system = {"role": "system", "content": "你是上下文压缩助手，只输出客观结构化事实与技术约束摘要（禁止改写或推断用户约束），不要调用工具。"}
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
    locator_summaries: dict[str, dict[str, Any]] | None = None,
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
            saved_locator = (locator_summaries or {}).get(cid)
            if isinstance(saved_locator, dict) and saved_locator:
                from .uncertain_actions import format_locator_summary

                formatted_loc = format_locator_summary(saved_locator, max_parts=4)
                if formatted_loc:
                    hints.append(formatted_loc[:120])
            else:
                from .uncertain_actions import build_locator_summary, format_locator_summary

                fallback_loc = build_locator_summary(targs)
                formatted_loc = format_locator_summary(fallback_loc, max_parts=4)
                if formatted_loc:
                    hints.append(formatted_loc[:120])
            if isinstance(data, dict):
                for rk in ("resultRef", "ref", "imageId", "attachmentId", "path", "url"):
                    rv = data.get(rk)
                    if isinstance(rv, str) and rv.strip():
                        hints.append(f"{rk}={rv.strip()[:80]}")
                if data.get("error") or data.get("isError") is True:
                    hints.append("status=failed")
                elif tname == "tool_result_read" and data.get("hasMore") is False:
                    hints.append("status=已读全量")
                elif tname == "tool_result_read" and isinstance(data.get("expr"), str):
                    hints.append("status=已精准筛选")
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


def _slim_oversized_tail_for_projection(
    tail_slice: list[dict],
    target_tail_budget: int,
    system: dict,
    tools: list[dict] | None,
) -> list[dict]:
    """In-place project-only slimming for oversized tool results when even 1 retained tail batch exceeds budget."""
    if not tail_slice or estimate_request_tokens([system, *tail_slice], tools) <= target_tail_budget:
        return tail_slice
    call_meta: dict[str, tuple[str, dict]] = {}
    for msg in tail_slice:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
            except (ValueError, TypeError):
                args = {}
            if tc.get("id"):
                call_meta[tc["id"]] = (name, args if isinstance(args, dict) else {})
    result = list(tail_slice)
    for idx, msg in enumerate(result):
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        content = msg["content"]
        if len(content) <= 4000:
            continue
        tname, targs = call_meta.get(msg.get("tool_call_id", ""), ("tool", {}))
        masked = _mask_tool_observation(content, tname, targs)
        if masked and len(masked) < len(content):
            result[idx] = {**msg, "content": masked}
            if estimate_request_tokens([system, *result], tools) <= target_tail_budget:
                break
    return result


def _select_auto_compact_split(
    units: list,
    tail: list[dict],
    system: dict,
    tools: list[dict] | None,
    budget: dict,
) -> int:
    """Select a legal split retaining 1-4 complete interaction units while prioritizing target_tokens (50%)."""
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
        if len(trailing) >= 2:
            max_keep = min(4, len(trailing) - 1)
            min_keep = 1
            for keep_units in range(max_keep, min_keep - 1, -1):
                cand = trailing[-keep_units].start
                chosen = cand
                if estimate_request_tokens([system, *tail[cand:]], tools) <= target_tail_budget:
                    break
        return chosen

    # Single-turn agent loop: retain 1-4 recent complete tool_batch/interaction units, shrinking to 1 if needed for budget.
    tool_batches = [u for u in non_frontier if u.kind == "tool_batch"]
    pool = tool_batches if len(tool_batches) >= 2 else non_frontier
    if len(pool) < 2:
        return 0
    max_keep = min(4, len(pool) - 1)
    min_keep = 1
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


_MICRO_COMPACT_FOLD_THRESHOLD = 1800
_MICRO_COMPACT_PROTECTED_TOOLS = frozenset({"tool_search"})
_DEFAULT_REFERENCE_TOOLS = frozenset({"skill_read", "doc_read", "artifact_read", "resource_read"})

_COMPACT_TARGET_ARG_KEYS = (
    "file",
    "path",
    "id",
    "url",
)


def _format_compact_call_target(
    tname: str,
    targs: dict[str, Any],
    *,
    locator_summary: dict[str, Any] | None = None,
) -> str:
    """Format a concise toolName(k=v, ...) identifier for Micro-Compact placeholders."""
    from .uncertain_actions import build_locator_summary, format_locator_summary, is_valid_locator_summary

    display_name = tname or "tool"
    effective_args = targs if isinstance(targs, dict) else {}
    if display_name == "tool_invoke" and isinstance(effective_args.get("name"), str) and effective_args["name"].strip():
        display_name = effective_args["name"].strip()
        inner_args = effective_args.get("arguments")
        if isinstance(inner_args, dict):
            effective_args = inner_args
    if is_valid_locator_summary(locator_summary):
        formatted = format_locator_summary(locator_summary, max_parts=3)
        return f"{display_name}({formatted})" if formatted else display_name
    fallback = build_locator_summary(effective_args, _COMPACT_TARGET_ARG_KEYS, max_fields=2)
    formatted = format_locator_summary(fallback, max_parts=2)
    return f"{display_name}({formatted})" if formatted else display_name


async def _micro_compact_slice(
    messages: list[dict],
    *,
    host: Any = None,
    run_id: str = "",
    fold_threshold: int = _MICRO_COMPACT_FOLD_THRESHOLD,
    target_tokens_to_save: int | None = None,
    reference_target_tokens_to_save: int | None = None,
    reference_tools: set[str] | frozenset[str] | None = None,
    locator_summaries: dict[str, dict[str, Any]] | None = None,
    recent_protect_rounds: int = 0,
    recent_protect_token_cap: int | None = None,
    active_resource_token_cap: int | None = None,
    context_resources: list[dict[str, Any]] | None = None,
    last_accessed_rounds: dict[str, int] | None = None,
    protected_call_ids: set[str] | frozenset[str] | None = None,
    current_round: int = 0,
) -> tuple[list[dict], list[dict[str, Any]]]:
    """Zero-LLM programmatic pre-compaction ordered by ContextResource value, recency protection, and LRU/savable tokens."""
    from .context_resources import compute_resource_fold_tier

    res_by_ref: dict[str, dict[str, Any]] = {}
    res_by_call_id: dict[str, dict[str, Any]] = {}
    for res in context_resources or ():
        if not isinstance(res, dict):
            continue
        if isinstance(res.get("ref"), str) and res["ref"].strip():
            res_by_ref[res["ref"].strip()] = res
        if isinstance(res.get("sourceCallId"), str) and res["sourceCallId"].strip():
            res_by_call_id[res["sourceCallId"].strip()] = res
    call_meta: dict[str, tuple[str, dict[str, Any]]] = {}
    call_order: dict[tuple[str, str], str] = {}
    call_round_idx: dict[str, int] = {}
    round_seq = 0
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        tcs = msg.get("tool_calls") or []
        if tcs:
            round_seq += 1
        for tc in tcs:
            if not isinstance(tc, dict) or not tc.get("id"):
                continue
            cid = str(tc["id"])
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "tool")
            raw_args = str(fn.get("arguments") or "{}")
            try:
                parsed_args = json.loads(raw_args)
            except (ValueError, TypeError):
                parsed_args = {}
            call_meta[cid] = (name, parsed_args if isinstance(parsed_args, dict) else {})
            call_order[(name, raw_args)] = cid
            call_round_idx[cid] = round_seq

    ref_tools = reference_tools if reference_tools is not None else _DEFAULT_REFERENCE_TOOLS
    accessed_map = last_accessed_rounds if isinstance(last_accessed_rounds, dict) else {}
    hard_protected = set(protected_call_ids or ())
    effective_current_round = max(current_round, round_seq)
    compacted = copy.deepcopy(messages)
    evicted: list[dict[str, Any]] = []
    saved_tokens = 0

    # First pass: collect candidate tool messages with ContextResource value tier, last access round, and estimated tokens.
    candidates: list[dict[str, Any]] = []
    recent_protected_tokens = 0
    active_protected_tokens = 0
    for idx, msg in enumerate(compacted):
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        content = msg["content"]
        if content.startswith("[工具结果已清除]") or content.startswith("[已折叠工具结果"):
            continue
        cid = str(msg.get("tool_call_id") or "")
        tname, targs = call_meta.get(cid, (str(msg.get("name") or "tool"), {}))
        if tname in _MICRO_COMPACT_PROTECTED_TOOLS:
            continue
        if _is_entry_skill_read(tname, targs):
            continue
        if cid and cid in hard_protected:
            continue

        # Strip stale inline image attachment payloads in older tool messages (keep metadata/imageId).
        if isinstance(msg.get("attachments"), list) and msg["attachments"]:
            msg["attachments"] = [
                {k: v for k, v in att.items() if k in ("id", "imageId", "name", "mimeType", "width", "height")}
                for att in msg["attachments"]
                if isinstance(att, dict)
            ]

        parsed = _unwrap_json_payload(content)
        raw_args_key = json.dumps(targs, sort_keys=True, ensure_ascii=False)
        is_superseded_dup = bool(cid and any(
            k[0] == tname and v != cid and k[1] == raw_args_key
            for k, v in call_order.items()
        ))
        is_ack_receipt = (
            isinstance(parsed, dict)
            and len(content) <= 600
            and (
                parsed.get("cached") is True
                or (set(parsed.keys()) <= {"ok", "status", "success", "message", "notice"} and parsed.get("ok") is not False)
            )
        )
        is_ref = tname in ref_tools
        ref_id = _extract_result_ref(content)
        if not ref_id and tname == "tool_result_read":
            orig_ref = (
                targs.get("ref")
                or targs.get("resultRef")
                or (parsed.get("ref") if isinstance(parsed, dict) else None)
            )
            if isinstance(orig_ref, str) and orig_ref.strip():
                ref_id = orig_ref.strip()

        matched_resource = res_by_ref.get(ref_id) if ref_id else None
        if matched_resource is None and cid:
            matched_resource = res_by_call_id.get(cid)
        if matched_resource is None and tname == "skill_read" and isinstance(targs.get("id"), str):
            skill_ref_key = f"skill:{targs['id']}:{targs.get('file') or 'SKILL.md'}"
            matched_resource = res_by_ref.get(skill_ref_key)

        created_r = call_round_idx.get(cid, 0)
        res_last_r = int(matched_resource.get("lastAccessedRound") or 0) if isinstance(matched_resource, dict) else 0
        reaccess_r = max(
            int(accessed_map.get(cid) or 0) if cid else 0,
            int(accessed_map.get(ref_id) or 0) if ref_id else 0,
            res_last_r,
        )
        last_access_r = max(created_r, reaccess_r)
        is_recent = (
            recent_protect_rounds > 0
            and effective_current_round > 0
            and last_access_r > 0
            and (effective_current_round - last_access_r) < recent_protect_rounds
        )
        est_tokens = estimate_text_tokens(content)

        if (is_superseded_dup or is_ack_receipt) and len(content) > 120:
            tier = 1 if is_superseded_dup else 2
        elif len(content) <= fold_threshold:
            continue
        elif tname in {"browser_snapshot", "browser_take_screenshot"} and not is_recent:
            tier = 2
        else:
            tier = compute_resource_fold_tier(
                matched_resource,
                is_dup=is_superseded_dup,
                is_ack=is_ack_receipt,
                is_recent=is_recent,
                is_ref=is_ref,
            )
            if tier == 6:
                active_protected_tokens += est_tokens
                if is_recent:
                    recent_protected_tokens += est_tokens
            elif tier == 7:
                # Overlapping budgets count each resource once (Section 3.3).
                active_protected_tokens += est_tokens

        reread_weight = int(matched_resource.get("rereadWeight") or 0) if isinstance(matched_resource, dict) else 0
        candidates.append({
            "idx": idx,
            "msg": msg,
            "cid": cid,
            "tname": tname,
            "targs": targs,
            "content": content,
            "parsed": parsed,
            "ref": ref_id,
            "is_ref": is_ref,
            "is_recent": is_recent,
            "is_superseded_dup": is_superseded_dup,
            "is_ack_receipt": is_ack_receipt,
            "tier": tier,
            "reread_weight": reread_weight,
            "last_access_r": last_access_r,
            "est_tokens": est_tokens,
        })

    # Sort by tier ascending (lowest value first), reread weight ascending, LRU oldest first, then largest savable tokens.
    candidates.sort(key=lambda c: (c["tier"], c["reread_weight"], c["last_access_r"], c["idx"], -c["est_tokens"]))

    protected_recent_kept = recent_protected_tokens
    protected_active_kept = active_protected_tokens
    for cand in candidates:
        is_ref = cand["is_ref"]
        pass_target = (
            reference_target_tokens_to_save
            if (is_ref and reference_target_tokens_to_save is not None)
            else target_tokens_to_save
        )
        if pass_target is not None and saved_tokens >= pass_target:
            if cand["tier"] >= 4:
                continue
        # Tier 7 (critical core inputs / constraints) is protected unless active resource budget is exceeded.
        if cand["tier"] == 7:
            if active_resource_token_cap is None or protected_active_kept <= active_resource_token_cap:
                continue
            protected_active_kept = max(0, protected_active_kept - cand["est_tokens"])
        # Tier 6 (active working set / recent) respects 15% recent cap and 20% active resource cap (counted once).
        elif cand["tier"] == 6:
            within_recent = cand["is_recent"] and (
                recent_protect_token_cap is None or protected_recent_kept <= recent_protect_token_cap
            )
            within_active = (
                active_resource_token_cap is None or protected_active_kept <= active_resource_token_cap
            )
            if within_recent or (not cand["is_recent"] and within_active):
                continue
            if cand["is_recent"]:
                protected_recent_kept = max(0, protected_recent_kept - cand["est_tokens"])
            protected_active_kept = max(0, protected_active_kept - cand["est_tokens"])

        msg = cand["msg"]
        content = cand["content"]
        cid = cand["cid"]
        tname = cand["tname"]
        targs = cand["targs"]
        parsed = cand["parsed"]
        ref = cand["ref"]

        if (cand["is_superseded_dup"] or cand["is_ack_receipt"]) and len(content) > 120:
            placeholder = f"[已折叠工具结果: {tname} · 原长 {len(content)} 字符（已覆盖/确认回执）]"
            saved_tokens += max(0, estimate_text_tokens(content) - estimate_text_tokens(placeholder))
            msg["content"] = placeholder
            if cid:
                evicted.append({"callId": cid, "tool": tname, "tier": cand["tier"], "placeholder": placeholder})
            continue

        if not ref and tname != "tool_result_read" and callable(host) and run_id:
            try:
                raw_to_save = _strip_untrusted_fence(content)
                saved = await host(
                    "toolResult.save",
                    {
                        "runId": run_id,
                        "tool": tname,
                        "content": raw_to_save,
                        "callId": cid,
                        "outputIndex": 0,
                        "holderKind": "message",
                        "holderId": cid,
                    },
                )
                if isinstance(saved, dict) and isinstance(saved.get("ref"), str) and saved["ref"].strip():
                    ref = saved["ref"].strip()
            except Exception:
                ref = ""

        shape_hint = ""
        if isinstance(parsed, dict):
            top_type = str(parsed.get("topLevelType") or "object")
            keys_preview = ", ".join(str(k) for k in list(parsed.keys())[:6])
            shape_hint = f" · {top_type}({keys_preview})"
        elif isinstance(parsed, list):
            shape_hint = f" · array[{len(parsed)}]"
        trust_tag = " · untrusted" if "<untrusted_page_content" in content else ""

        if ref:
            target_label = _format_compact_call_target(
                tname,
                targs,
                locator_summary=(locator_summaries or {}).get(cid),
            )
            # Preserve a concise heading/lead preview when no structured shape_hint is available.
            preview_part = ""
            if not shape_hint:
                first_line = next((ln.strip() for ln in _strip_untrusted_fence(content).splitlines() if ln.strip()), "")
                if first_line:
                    preview_part = f" · {first_line[:48]}{'…' if len(first_line) > 48 else ''}"
            placeholder = (
                f"[已折叠工具结果: {target_label} · 原长 {len(content)} 字符{shape_hint}{trust_tag}{preview_part} · "
                f"如需原文请用 tool_result_read(ref={ref!r}) 读取]"
            )
        else:
            placeholder = _mask_tool_observation(content, tname, targs)
        # Enforce 512-token cap on single structured summary placeholder.
        if estimate_text_tokens(placeholder) > 512:
            placeholder = placeholder[:1500] + "...]"
        saved_tokens += max(0, estimate_text_tokens(content) - estimate_text_tokens(placeholder))
        msg["content"] = placeholder
        if cid:
            evicted.append({
                "callId": cid,
                "tool": tname,
                "tier": cand["tier"],
                **({"resultRef": ref} if ref else {}),
                "placeholder": placeholder,
            })

    return compacted, evicted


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
    host=None,
    run_id="",
    reference_tools: set[str] | frozenset[str] | None = None,
    force_mechanical: bool = False,
    last_accessed_rounds: dict[str, int] | None = None,
    protected_call_ids: set[str] | frozenset[str] | None = None,
    context_resources: list[dict[str, Any]] | None = None,
    current_round: int = 0,
):
    """Assemble Append-only history and run single-pass compaction at 80% with 95% deterministic hard fallback."""
    from .context_projection import (
        compute_history_digest,
        lowest_trust_level,
        replay_evicted_tool_bodies,
        validate_candidate_projection,
    )

    from .uncertain_actions import is_valid_locator_summary

    locator_summaries: dict[str, dict[str, Any]] = {}
    for tr in chat.get("traces") or []:
        if isinstance(tr, dict) and tr.get("id") and is_valid_locator_summary(tr.get("locatorSummary")):
            locator_summaries[str(tr["id"])] = tr["locatorSummary"]

    upto, summary, tail = history_parts(chat)
    compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    committed_evicted = list(compact_state.get("evicted") or [])
    legacy_tc = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
    legacy_upto = max(0, int(legacy_tc.get("upto") or 0) - upto)
    if committed_evicted or legacy_upto > 0:
        tail, _replayed = replay_evicted_tool_bodies(tail, committed_evicted, raw_upto=legacy_upto)
    failed_attempt = compact_state.get("failedAttempt") if isinstance(compact_state.get("failedAttempt"), dict) else None
    should_auto = (not manual and auto_trigger > 0 and current_tokens >= auto_trigger) or (not manual and force_mechanical)
    compacted_now = False
    budget = resolve_context_budget(model_config, allow_max_tokens=allow_max_tokens)

    if (manual or should_auto) and model_config.get("_exploreTrace") is not None:
        raise AppError("Exploration context limit", "EXPLORE_CONTEXT")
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
        hard_fallback_due = force_mechanical or tokens_before >= int(budget["hard_fallback_trigger"])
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
            # Stage 1 (Zero-LLM Micro-Compact): programmatically fold oversized historical tool bodies before LLM summarization.
            # Cap at 1 consecutive micro-compact between Stage-2 summaries to prevent repeated KV-cache invalidation + re-read thrashing.
            micro_tail = tail
            micro_evicted: list[dict[str, Any]] = []
            consecutive_micro = int(compact_state.get("consecutiveMicroCount") or 0)
            if not manual and not hard_fallback_due and split > 0 and consecutive_micro < 1:
                # Adaptive Micro-Compact target: 75% normal, 65% under high growth (recent 3-round avg > 5% input_budget).
                recent_batches = [u for u in units if u.kind == "tool_batch"][-3:]
                recent_avg_tokens = (
                    sum(estimate_messages_tokens(tail[u.start : u.end]) for u in recent_batches) / len(recent_batches)
                    if recent_batches
                    else 0.0
                )
                high_growth = recent_avg_tokens > (budget["input_budget"] * 0.05)
                target_ratio = 0.65 if high_growth else 0.75
                desired_waterline = int(auto_trigger * target_ratio) if auto_trigger > 0 else int(budget["target_tokens"] * 0.75)
                target_to_save = max(0, tokens_before - desired_waterline)
                ref_comfort_waterline = int(auto_trigger * min(0.82, target_ratio + 0.07)) if auto_trigger > 0 else int(budget["target_tokens"] * 0.85)
                ref_target_to_save = max(0, tokens_before - ref_comfort_waterline)
                recent_cap = int(budget["input_budget"] * 0.15)
                active_cap = int(budget["input_budget"] * 0.20)
                micro_prefix, micro_evicted = await _micro_compact_slice(
                    tail[:split],
                    host=host,
                    run_id=run_id,
                    target_tokens_to_save=target_to_save if target_to_save > 0 else None,
                    reference_target_tokens_to_save=ref_target_to_save,
                    reference_tools=reference_tools,
                    locator_summaries=locator_summaries,
                    recent_protect_rounds=4,
                    recent_protect_token_cap=recent_cap,
                    active_resource_token_cap=active_cap,
                    context_resources=context_resources,
                    last_accessed_rounds=last_accessed_rounds,
                    protected_call_ids=protected_call_ids,
                    current_round=current_round,
                )
                if micro_evicted:
                    micro_tail = [*micro_prefix, *tail[split:]]
                    micro_assembled = _assemble(
                        summary,
                        micro_tail,
                        image_catalog(chat["messages"][:upto]) if upto else None,
                        compact_state.get("userFacts") if isinstance(compact_state.get("userFacts"), dict) else None,
                    )
                    micro_tokens = estimate_request_tokens([system, *micro_assembled], tools)
                    safe_waterline = int(auto_trigger * 0.85) if auto_trigger > 0 else int(budget["target_tokens"])
                    if micro_tokens < safe_waterline and micro_tokens < tokens_before:
                        merged_evicted = [*committed_evicted, *micro_evicted]
                        next_compact = dict(compact_state)
                        next_compact["upto"] = upto
                        next_compact["summary"] = summary
                        next_compact["evicted"] = merged_evicted
                        next_compact["consecutiveMicroCount"] = consecutive_micro + 1
                        chat["compact"] = next_compact
                        folded_refs = [str(e["resultRef"]) for e in micro_evicted if isinstance(e, dict) and e.get("resultRef")]
                        folded_cids = [str(e["callId"]) for e in micro_evicted if isinstance(e, dict) and e.get("callId")]
                        chat["_lastCompactEvent"] = {
                            "mode": "micro",
                            "microStrategy": "high_growth" if high_growth else "normal",
                            "upto": upto,
                            "tokensBefore": tokens_before,
                            "tokensAfter": micro_tokens,
                            "netSavedTokens": max(0, tokens_before - micro_tokens),
                            "foldedCount": len(micro_evicted),
                            "foldedRefs": folded_refs,
                            "foldedCallIds": folded_cids,
                            "projectionFingerprint": proj_fp,
                        }
                        return micro_assembled, True

            applied_split = 0
            next_summary = ""
            fallback_mode = None
            last_error: Exception | None = AppError("forced mechanical shrink", "COMPACT_FAILED") if force_mechanical else None
            candidate_splits = [] if force_mechanical else [split]
            if not force_mechanical:
                earlier = earlier_legal_split(units, split)
                if earlier > 0 and earlier not in candidate_splits:
                    candidate_splits.append(earlier)
            for cand_split in candidate_splits:
                try:
                    slice_for_summary = micro_tail[:cand_split] if cand_split <= len(micro_tail) else tail[:cand_split]
                    next_summary = await _summarize_slice_once(
                        model_client, model_config, api_key, summary, slice_for_summary
                    )
                    target_tail_budget = max(2048, int(budget["target_tokens"]) - 1800)
                    slimmed_tail = _slim_oversized_tail_for_projection(tail[cand_split:], target_tail_budget, system, tools)
                    cand_assembled = _assemble(next_summary, slimmed_tail)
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
                    det_summary = _build_deterministic_fallback_summary(
                        summary,
                        tail[:fb_split],
                        locator_summaries=locator_summaries,
                    )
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
                target_tail_budget = max(2048, int(budget["target_tokens"]) - 1800)
                tail = _slim_oversized_tail_for_projection(tail[applied_split:], target_tail_budget, system, tools)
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


def _iter_skill_read_records(messages, *, exclude_call_ids: set[str] | None = None, only_call_ids: set[str] | None = None):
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
            tool_call_id = str(msg.get("tool_call_id") or "")
            call = calls.pop(tool_call_id)
            if exclude_call_ids and tool_call_id in exclude_call_ids:
                continue
            if only_call_ids is not None and tool_call_id not in only_call_ids:
                continue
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


def skill_read_entries(messages, *, exclude_call_ids: set[str] | None = None):
    for call_id, name, _text, resolved_id in _iter_skill_read_records(messages, exclude_call_ids=exclude_call_ids):
        yield call_id, name
        if resolved_id != call_id:
            yield resolved_id, name


def has_active_skill_read(chat: dict, skill_id: str, skill_file: str) -> bool:
    if not skill_id:
        return False
    evicted_ids = _evicted_call_ids(chat)
    return (skill_id, skill_file) in skill_read_entries(
        (chat.get("messages") or [])[skill_history_start(chat):],
        exclude_call_ids=evicted_ids or None,
    )


def pinned_skill_contents(chat: dict, *, max_total_chars: int = 16000) -> list[dict]:
    """Preserve loaded entry SKILL.md texts across compaction/clearing within a bounded MRU budget."""
    messages = chat.get("messages") or []
    boundary = _skill_boundary(chat, entry_only=True)
    evicted_ids = _evicted_call_ids(chat)
    if boundary <= 0 and not evicted_ids:
        return []
    pinned_by_id: dict[str, dict] = {}
    if boundary > 0:
        for _call_id, name, text, resolved_id in _iter_skill_read_records(messages[:boundary]):
            if name == "SKILL.md" and isinstance(text, str) and text.strip():
                pinned_by_id.pop(resolved_id, None)
                pinned_by_id[resolved_id] = {"id": resolved_id, "file": "SKILL.md", "text": text}
    if evicted_ids:
        for _call_id, name, text, resolved_id in _iter_skill_read_records(messages[boundary:], only_call_ids=evicted_ids):
            if name == "SKILL.md" and isinstance(text, str) and text.strip():
                pinned_by_id.pop(resolved_id, None)
                pinned_by_id[resolved_id] = {"id": resolved_id, "file": "SKILL.md", "text": text}

    result: list[dict] = []
    remaining = max_total_chars
    # Most-recently-used skill gets priority within the bounded re-injection budget (aligned with Claude Code).
    for item in reversed(list(pinned_by_id.values())):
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
    evicted_ids = _evicted_call_ids(chat)
    archived_ids = {msg.get("tool_call_id") for msg in messages[:boundary] if msg.get("role") == "tool"} | evicted_ids
    pinned_ids = {item["id"] for item in pinned_skill_contents(chat)}
    titles: dict[tuple[str, str], str] = {}
    entries: dict[tuple[str, str], None] = {}
    archived_records = list(_iter_skill_read_records(messages[:boundary]))
    if evicted_ids:
        archived_records.extend(_iter_skill_read_records(messages[boundary:], only_call_ids=evicted_ids))
    for call_id, name, text, resolved_id in archived_records:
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
