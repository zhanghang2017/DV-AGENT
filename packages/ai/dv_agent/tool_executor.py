"""Tool execution service handling validation, policy checks, invocation, offloading, and trace recording."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from .browser_state import StateIntegrityError, ensure_browser_state, project_browser_result_for_loop, wrap_untrusted_content
from .capability_contracts import (
    check_capability_contract_pre_dispatch,
    enforce_write_scope_pre_dispatch,
    ensure_v3_metrics,
    is_v3_feature_enabled,
)
from .compact import extract_markdown_headings, has_active_skill_read
from .context_resources import record_post_compact_reread, register_context_resource, touch_resource_access
from .errors import AppError
from .info_gain import evaluate_batch_info_gain, extract_execution_progress, normalize_tool_facts
from .reliability import recovery
from .execution import (
    ExecutionLedger,
    build_task_snapshot,
    clear_execution_fact_blockers,
    exception_status,
    record_execution_fact,
)
from .local_compute import invocation
from .tool_policy import FILESYSTEM_WRITES, builtin_classification
from .tool_registry import ExecutionPolicy, default_normalize_outcome
from .uncertain_actions import (
    action_fingerprint,
    build_locator_summary,
    build_uncertain_record,
    record_uncertain_outcome,
)

logger = logging.getLogger(__name__)

LEGACY_TOOL_ALIASES = {
    "task_state_read": "task_state_update",
}

_PRE_EXECUTION_ERROR_CODES = frozenset({
    "DOC_WRITE_NOT_AUTHORIZED",
    "MODAL_IMAGE_PREP_FAILED",
    "INVALID_ARGUMENT",
    "INVALID_TOOL_ARGS",
    "WORKSPACE_CONTRACT_CHANGED",
    "TOOL_BUDGET",
    "TOOL_NOT_ALLOWED",
    "TOOL_DEFERRED_NOT_ACTIVATED",
    "CAPABILITY_CONSTRAINT_UNSATISFIED",
    "FALLBACK_EVIDENCE_REQUIRED",
    "CAPABILITY_UNAVAILABLE",
    "SCOPE_VIOLATION",
    "SCOPE_UNVERIFIABLE",
    "WORKER_PERMISSION",
    "VERSION_CONFLICT",
    "TARGET_SCOPE_MISMATCH",
    "ALREADY_EXISTS",
    "UNCERTAIN_ACTION_BLOCKED",
    "DUPLICATE_APPLIED_ACTION_BLOCKED",
    "PERMISSION_DENIED",
    "BROWSER_TAB_PROTECTED",
    "WEB_SOURCE_OUT_OF_SCOPE",
    "WEB_TARGET_BLOCKED",
    "WEB_TARGET_RATE_LIMITED",
    "WEB_UNSUPPORTED_CONTENT",
    "EVAL_NOT_STARTED",
    "EVAL_INVALID_ARGUMENT",
    "EVAL_SYNTAX",
    "EVAL_STALE_REFERENCE",
    "EVAL_CROSS_FRAME",
    "EVAL_BUSY",
    "CDP_BUSY",
    "EVAL_TAB_FORBIDDEN",
})

_DETERMINISTIC_NO_EFFECT_CODES = _PRE_EXECUTION_ERROR_CODES | frozenset({
    "WORKSPACE_EXPORT_FAILED",
    "MODAL_EXEC_FAILED",
    "SANDBOX_UNAVAILABLE",
})


_READ_CACHE_EXACT_TOOLS = frozenset({
    "readImage",
    "readimage",
    "skill_read",
    "tool_result_read",
    "resource_read",
})

_DYNAMIC_BROWSER_READ_TOOLS = frozenset({
    "browser_snapshot",
    "browser_inspect",
    "browser_take_screenshot",
    "browser_evaluate",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_find",
    "browser_visual_compare",
})


_ENVELOPE_PAYLOAD_KEYS = frozenset({
    "content",
    "text",
    "body",
    "result",
    "data",
    "value",
    "payload",
})

_RESULT_SECTION_RE = re.compile(
    r"(?:^|\n)###\s+Result\s*\n(.*?)(?=\n###\s+|\Z)",
    re.DOTALL,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n([\[{].*?[\]}])\s*\n```", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TRAILING_WS_RE = re.compile(r"[ \t]+$", re.MULTILINE)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _is_controlled_write_tool(desc: Any, tool_cls: str | None) -> bool:
    """Return True when a tool invocation may mutate state and must serialize on the Run write mutex."""
    caps = getattr(desc, "capabilities", None) if desc is not None else None
    caps_dict = caps if isinstance(caps, dict) else {}
    effective_cls = tool_cls or (getattr(desc, "category", None) if desc is not None else None) or "unknown"
    effect_type = getattr(desc, "effect_type", None) if desc is not None else None
    is_non_mutating = (
        effective_cls in ("readonly", "control", "navigation")
        and effect_type not in ("mutation", "artifact")
        and caps_dict.get("mutatesPage") is not True
        and caps_dict.get("access") not in ("write", "eval")
    )
    return not is_non_mutating


def _sync_worker_write_fact_to_parent(
    *,
    worker_run: dict,
    parent_run: dict | None,
    call_id: str,
    tool_name: str,
    result: Any,
    trace: dict,
    tool_effects: list[dict] | None,
    failed: bool,
    effect_unknown: bool,
    error_code: str | None,
    error_message: str | None,
    tool_cls: str,
    tool_source: str,
    scope_key: str | None,
    trusted_output: bool,
) -> None:
    """Synchronize a Worker write outcome (fact, evidence ref, and unresolved uncertain action) to parent_run."""
    if not isinstance(parent_run, dict):
        return
    worker_id = str(worker_run.get("workerId") or "").strip()
    parent_trace = {
        "id": call_id,
        "name": tool_name,
        "workerId": worker_id,
        "status": trace.get("status"),
        "invocationStatus": trace.get("invocationStatus"),
        "effectCertainty": trace.get("effectCertainty"),
        **({"writeScopeCheck": copy.deepcopy(trace["writeScopeCheck"])} if isinstance(trace.get("writeScopeCheck"), dict) else {}),
    }
    record_execution_fact(
        parent_run,
        call_id=f"{worker_id}:{call_id}" if worker_id else call_id,
        tool_name=tool_name,
        result=result,
        trace=parent_trace,
        tool_effects=copy.deepcopy(tool_effects) if tool_effects else None,
        failed=failed,
        effect_unknown=effect_unknown,
        error_code=error_code,
        error_message=error_message,
        tool_cls=tool_cls,
        tool_source=tool_source,
        scope_key=scope_key,
        trusted_output=trusted_output,
        is_internal=False,
    )
    # Propagate unresolved uncertain actions to parent_run so subsequent writes are blocked until verified.
    if effect_unknown:
        unc_rec = trace.get("uncertainRecord")
        if isinstance(unc_rec, dict):
            parent_unresolved = parent_run.setdefault("unresolvedUncertainActions", [])
            if isinstance(parent_unresolved, list):
                rec_copy = copy.deepcopy(unc_rec)
                if worker_id:
                    rec_copy["workerId"] = worker_id
                rec_id = str(rec_copy.get("callId") or call_id)
                if not any(isinstance(x, dict) and str(x.get("callId") or "") == rec_id for x in parent_unresolved):
                    parent_unresolved.append(rec_copy)
    # Extract tool-verified evidence references without assuming domain-specific fields or formats.
    if trusted_output and not failed and not effect_unknown and isinstance(result, dict):
        raw_refs = result.get("sourceRefs")
        if isinstance(raw_refs, list):
            ev_list = worker_run.setdefault("_writeEvidenceRefs", [])
            if isinstance(ev_list, list):
                for raw_ref in raw_refs:
                    if isinstance(raw_ref, str) and raw_ref.strip():
                        clean_ref = raw_ref.strip()
                        if clean_ref not in ev_list:
                            ev_list.append(clean_ref)


def _safe_sync_worker_write_fact_to_parent(**kwargs: Any) -> None:
    """Sync worker write outcome to parent_run; conservatively mark uncertain state if sync fails."""
    try:
        _sync_worker_write_fact_to_parent(**kwargs)
    except Exception as sync_err:
        logger.error("Failed to sync worker write fact to parent_run: %s", sync_err)
        worker_run = kwargs.get("worker_run")
        parent_run = kwargs.get("parent_run")
        call_id = str(kwargs.get("call_id") or "")
        tool_name = str(kwargs.get("tool_name") or "")
        worker_id = str(worker_run.get("workerId") or "").strip() if isinstance(worker_run, dict) else ""
        fallback_rec: dict[str, Any] = {
            "callId": f"{worker_id}:{call_id}" if worker_id and call_id else call_id,
            "tool": tool_name,
            "status": "unknown",
            "effectCertainty": "unknown",
            "detail": f"父任务执行事实同步异常，保守标记结果未知：{sync_err}",
        }
        if worker_id:
            fallback_rec["workerId"] = worker_id
        for target_run in (worker_run, parent_run):
            if isinstance(target_run, dict):
                unresolved = target_run.setdefault("unresolvedUncertainActions", [])
                if isinstance(unresolved, list) and not any(
                    isinstance(x, dict) and str(x.get("callId") or "") == fallback_rec["callId"]
                    for x in unresolved
                ):
                    unresolved.append(dict(fallback_rec))


def _is_lightweight_meta_scalar(val: Any) -> bool:
    if val is None or isinstance(val, (bool, int, float)):
        return True
    if isinstance(val, str):
        return len(val) <= 160 and "\n" not in val
    return False


def _is_lightweight_meta_value(val: Any) -> bool:
    if _is_lightweight_meta_scalar(val):
        return True
    if isinstance(val, dict) and len(val) <= 16:
        if all(_is_lightweight_meta_scalar(v) for v in val.values()):
            try:
                return len(json.dumps(val, ensure_ascii=False)) <= 512
            except (TypeError, ValueError):
                return False
    return False


def _strip_untrusted_page_wrapper(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("<untrusted_page_content"):
        gt = stripped.find(">")
        end = stripped.rfind("</untrusted_page_content>")
        if gt != -1:
            return (stripped[gt + 1 : end] if end > gt else stripped[gt + 1 :]).strip()
    return stripped


def _try_parse_json_container(text: str) -> Any | None:
    stripped = _strip_untrusted_page_wrapper(text)
    if not stripped:
        return None
    if stripped[0] in ("{", "[") and stripped[-1] in ("}", "]"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list)):
                return parsed
        except (ValueError, TypeError):
            pass
    sec_match = _RESULT_SECTION_RE.search(stripped)
    if sec_match:
        candidate = sec_match.group(1).strip()
        if candidate and candidate[0] in ("{", "["):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except (ValueError, TypeError):
                pass
    fence_match = _FENCED_JSON_RE.search(stripped)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1).strip())
            if isinstance(parsed, (dict, list)):
                return parsed
        except (ValueError, TypeError):
            pass
    return None


def unwrap_tool_payload(value: Any, *, max_depth: int = 3) -> tuple[Any, dict[str, Any]]:
    """Recursively unwrap generic envelope wrappers (metadata + single payload slot) up to max_depth."""
    current = value
    meta: dict[str, Any] = {}
    if isinstance(current, str):
        parsed = _try_parse_json_container(current)
        if parsed is not None:
            current = parsed
    for _ in range(max(0, int(max_depth))):
        if isinstance(current, str):
            parsed = _try_parse_json_container(current)
            if parsed is not None:
                current = parsed
                continue
            break
        if isinstance(current, list) and len(current) == 1 and isinstance(current[0], dict):
            item = current[0]
            payload_keys = [k for k in item.keys() if k in _ENVELOPE_PAYLOAD_KEYS]
            other_keys = [k for k in item.keys() if k not in payload_keys]
            if len(payload_keys) == 1 and all(_is_lightweight_meta_value(item[k]) for k in other_keys):
                inner = item[payload_keys[0]]
                if isinstance(inner, (dict, list)) or (isinstance(inner, str) and (_try_parse_json_container(inner) is not None or len(inner) > 200)):
                    for k in other_keys:
                        if k not in meta and len(meta) < 12 and item[k] is not None and _is_lightweight_meta_scalar(item[k]):
                            meta[str(k)] = item[k]
                    current = inner
                    continue
            break
        if isinstance(current, dict) and current:
            heavy_keys: list[str] = []
            meta_keys: list[str] = []
            for k, v in current.items():
                if _is_lightweight_meta_value(v):
                    meta_keys.append(k)
                else:
                    heavy_keys.append(k)
            if len(heavy_keys) == 1 and heavy_keys[0] in _ENVELOPE_PAYLOAD_KEYS:
                inner = current[heavy_keys[0]]
                can_unwrap = isinstance(inner, (dict, list))
                if isinstance(inner, str):
                    can_unwrap = _try_parse_json_container(inner) is not None or (len(meta_keys) >= 1 and len(inner) > 200)
                if can_unwrap:
                    for k in meta_keys:
                        if k not in meta and len(meta) < 12 and current[k] is not None and _is_lightweight_meta_scalar(current[k]):
                            meta[str(k)] = current[k]
                    current = inner
                    continue
            break
        break
    if isinstance(current, str):
        parsed = _try_parse_json_container(current)
        if parsed is not None:
            current = parsed
    return current, meta


def _slim_non_json_text(text: str) -> str:
    """Losslessly compress non-JSON text based on content shape (markup comments/blank lines, trailing spaces)."""
    if len(text) < 128:
        return text
    out = text
    stripped = out.lstrip()
    if stripped.startswith("<") and (
        "<!--" in out
        or re.search(r"</[a-zA-Z]|<!DOCTYPE|<svg|<html|<\?xml", stripped[:512], re.IGNORECASE)
    ):
        out = _HTML_COMMENT_RE.sub("", out)
        out = re.sub(r">[ \t]*\n[ \t]*<", ">\n<", out)
    out = _TRAILING_WS_RE.sub("", out)
    out = _EXCESS_BLANK_LINES_RE.sub("\n\n", out)
    return out if len(out) < len(text) else text


def _slim_json_value(value: Any) -> Any:
    """Recursively strip empty-noise values (None, '', [], {}) and losslessly compress nested payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            slimmed = _slim_json_value(v)
            if slimmed is None or slimmed == "" or slimmed == [] or slimmed == {}:
                continue
            cleaned[k] = slimmed
        return cleaned
    if isinstance(value, list):
        return [_slim_json_value(item) for item in value]
    if isinstance(value, str) and len(value) >= 256:
        stripped = value.strip()
        if stripped and stripped[0] in ("{", "[") and stripped[-1] in ("}", "]"):
            try:
                nested = json.loads(stripped)
            except (ValueError, TypeError):
                return _slim_non_json_text(value)
            if isinstance(nested, (dict, list)):
                nested_slimmed = _slim_json_value(nested)
                nested_minified = json.dumps(nested_slimmed, ensure_ascii=False, separators=(",", ":"))
                if len(nested_minified) < len(value):
                    return nested_minified
                return value
        return _slim_non_json_text(value)
    return value


def _slim_json_payload(text: str) -> tuple[str, Any | None]:
    """Sniff content shape and apply lossless compression (JSON minify/denoise or non-JSON whitespace/comment slimming)."""
    stripped = text.strip()
    if stripped and stripped[0] in ("{", "["):
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            slimmed = _slim_json_value(parsed)
            minified = json.dumps(slimmed, ensure_ascii=False, separators=(",", ":"))
            if len(minified) < len(text):
                return minified, slimmed
            return text, slimmed
    slimmed_text = _slim_non_json_text(text)
    return slimmed_text, None


def _describe_json_value(val: Any) -> str:
    if isinstance(val, list):
        return f"list[{len(val)}]"
    if isinstance(val, dict):
        return f"dict[{len(val)}]"
    if isinstance(val, str):
        return f"str[{len(val)}]"
    if isinstance(val, bool):
        return f"bool({str(val).lower()})"
    if isinstance(val, (int, float)):
        return f"num({val})"
    if val is None:
        return "null"
    return type(val).__name__


def _detect_csv_outline(lines: list[str]) -> dict[str, Any] | None:
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) < 4:
        return None
    header = non_empty[0]
    if header.lstrip().startswith(("#", "{", "[", "<")):
        return None
    for delim in (",", "\t"):
        cols = [c.strip() for c in header.split(delim)]
        if len(cols) < 2 or len(cols) > 60:
            continue
        sample = non_empty[1:5]
        if all(len(row.split(delim)) == len(cols) for row in sample):
            return {
                "topLevelType": "csv",
                "delimiter": "tab" if delim == "\t" else ",",
                "columns": cols[:40],
                "totalRows": len(non_empty) - 1,
                "sampleRows": non_empty[1:4],
            }
    return None


def _build_markdown_sections(lines: list[str], *, limit: int = 30) -> list[dict[str, Any]]:
    raw_headings: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        m = re.match(r"^(#{1,3})\s+(.+)$", line.strip())
        if m:
            raw_headings.append((idx, f"{m.group(1)} {m.group(2).strip()[:80]}"))
            if len(raw_headings) >= limit:
                break
    if not raw_headings:
        return []
    total_lines = len(lines)
    sections: list[dict[str, Any]] = []
    for i, (start_line, title) in enumerate(raw_headings):
        end_line = (raw_headings[i + 1][0] - 1) if i + 1 < len(raw_headings) else total_lines
        sections.append({"heading": title, "lines": f"L{start_line}-L{max(start_line, end_line)}"})
    return sections


def _build_offload_outline(
    text: str,
    parsed: Any | None,
    inline_limit: int,
    *,
    ref: str,
    tool_name: str,
    total_chars: int,
    res_meta: dict | None = None,
) -> dict[str, Any]:
    """Build a high-density content-aware outline instead of blind truncation."""
    total_lines = len(text.splitlines()) if isinstance(text, str) else 0
    is_compact_overflow = total_chars <= 2 * max(1, inline_limit)
    compact_read_hint = (
        f"内容规模较紧凑（共 {total_chars} 字符 / {total_lines} 行），"
        f"建议优先通过 tool_result_read(ref={ref!r}, offset=0, limit=16000) 单次或少量分页读取全量，避免拆分成多次细粒度 expr 往返。"
    )
    outline: dict[str, Any] = {
        "resultRef": ref,
        **({"resource": res_meta} if res_meta else {}),
        "tool": tool_name,
        "totalChars": total_chars,
        "totalLines": total_lines,
    }
    if parsed is None:
        parsed = _try_parse_json_container(text)

    envelope_meta: dict[str, Any] = {}
    effective_target: Any = parsed if parsed is not None else text
    unwrapped, envelope_meta = unwrap_tool_payload(effective_target, max_depth=3)
    if envelope_meta:
        outline["meta"] = envelope_meta

    if isinstance(unwrapped, dict):
        outline["topLevelType"] = "object"
        structure: dict[str, Any] = {}
        first_item_keys: dict[str, list[str]] = {}
        for k, v in list(unwrapped.items())[:40]:
            if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 80):
                structure[str(k)] = v
            else:
                structure[str(k)] = _describe_json_value(v)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                first_item_keys[f"{k}[0]"] = [str(ik) for ik in list(v[0].keys())[:20]]
        outline["structure"] = structure
        index_source = unwrapped.get("value") if (isinstance(unwrapped.get("value"), dict) and len(unwrapped) == 1) else unwrapped
        if isinstance(index_source, dict) and len(index_source) > 1:
            outline["keyIndex"] = [
                {
                    "key": str(k),
                    "chars": len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False)),
                }
                for k, v in list(index_source.items())[:50]
            ]
        if first_item_keys:
            outline["firstItemKeys"] = first_item_keys
        raw_results = unwrapped.get("results")
        if isinstance(raw_results, list) and raw_results and all(isinstance(it, dict) for it in raw_results):
            item_summaries: list[dict[str, Any]] = []
            for it in raw_results[:12]:
                text_body = str(it.get("summary") or it.get("output") or it.get("partialOutput") or "").strip()
                if not text_body and not it.get("error"):
                    continue
                row: dict[str, Any] = {}
                for k in ("id", "workerId", "status", "ok", "partial", "stopReason", "resumable"):
                    if k in it and it[k] is not None:
                        row[k] = it[k]
                if text_body:
                    row["summary"] = text_body[:500] + ("…" if len(text_body) > 500 else "")
                if it.get("error"):
                    row["error"] = str(it["error"])[:240]
                item_summaries.append(row)
            if item_summaries:
                outline["itemSummaries"] = item_summaries
        outline["queryHint"] = (
            compact_read_hint
            if is_compact_overflow
            else (
                f"结果超过 {inline_limit} 字符已外存。请调用 tool_result_read(ref={ref!r}, expr=...) "
                "用安全 Python 表达式做过滤/排序/投影，或用 query=... 精准检索，避免从头盲目按字节翻页。"
            )
        )
        return outline

    if isinstance(unwrapped, list):
        outline["topLevelType"] = f"array[{len(unwrapped)}]"
        if unwrapped and isinstance(unwrapped[0], dict):
            outline["firstItemKeys"] = {"[0]": [str(ik) for ik in list(unwrapped[0].keys())[:20]]}
        outline["queryHint"] = (
            compact_read_hint
            if is_compact_overflow
            else (
                f"结果超过 {inline_limit} 字符已外存。请调用 tool_result_read(ref={ref!r}, expr=...) "
                "用安全 Python 表达式筛选数组元素（如 [x for x in data if ...]），或用 query=... 检索。"
            )
        )
        return outline

    text_body = unwrapped if isinstance(unwrapped, str) else text
    lines = text_body.splitlines()
    outline["totalLines"] = len(lines)
    csv_info = _detect_csv_outline(lines)
    if csv_info:
        outline.update(csv_info)
        outline["queryHint"] = (
            compact_read_hint
            if is_compact_overflow
            else f"表格文本超过 {inline_limit} 字符已外存。请优先调用 tool_result_read(ref={ref!r}, query=...) 按关键词检索行，或用 offset/limit 局部读取。"
        )
        return outline

    sections = _build_markdown_sections(lines, limit=30)
    if sections:
        outline["topLevelType"] = "markdown"
        outline["sections"] = sections
        outline["headings"] = [f"{s['lines'].split('-')[0]}: {s['heading']}" for s in sections]
        outline["headPreview"] = text_body[:300]
        if len(text_body) > 300:
            outline["tailPreview"] = text_body[-300:]
        outline["queryHint"] = (
            compact_read_hint
            if is_compact_overflow
            else f"文档超过 {inline_limit} 字符已外存。请优先调用 tool_result_read(ref={ref!r}, query=...) 检索目标章节，或用 offset/limit 局部读取。"
        )
        return outline

    outline["topLevelType"] = "text"
    outline["headPreview"] = text_body[:300]
    if len(text_body) > 300:
        outline["tailPreview"] = text_body[-300:]
    outline["queryHint"] = (
        compact_read_hint
        if is_compact_overflow
        else f"文本超过 {inline_limit} 字符已外存。请优先调用 tool_result_read(ref={ref!r}, query=...) 按关键词检索命中上下文，仅必要时用 offset/limit 局部读取。"
    )
    return outline


def _read_cache_key(canonical_name: str, args: dict | None) -> str:
    clean_args = {k: v for k, v in (args or {}).items() if k != "force"}
    raw = json.dumps({"tool": canonical_name, "args": clean_args}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _is_read_cache_eligible(canonical_name: str, tool_cls: str | None, tool_source: str | None) -> bool:
    if canonical_name in _READ_CACHE_EXACT_TOOLS:
        return True
    if tool_cls == "readonly" and tool_source == "mcp" and canonical_name not in _DYNAMIC_BROWSER_READ_TOOLS:
        return True
    return False


def _current_page_revision(run: dict, browser_state: Any) -> int:
    if browser_state is not None and isinstance(getattr(browser_state, "page_revision", None), int):
        return int(browser_state.page_revision)
    vs = run.get("visualState")
    if isinstance(vs, dict) and isinstance(vs.get("pageRevision"), int):
        return int(vs["pageRevision"])
    return 0


def _extract_read_image_id(args: dict | None) -> str:
    if not isinstance(args, dict):
        return ""
    src = args.get("source")
    if isinstance(src, dict) and isinstance(src.get("id"), str):
        return src["id"].strip()
    if isinstance(args.get("imageId"), str):
        return args["imageId"].strip()
    return ""


def _read_image_still_active(media: Any, args: dict | None) -> bool:
    if media is None or not isinstance(args, dict):
        return False
    img_id = _extract_read_image_id(args)
    if not img_id:
        return False
    resolved = media.resolve_alias(img_id) if hasattr(media, "resolve_alias") else img_id
    transient = getattr(media, "transient_images", None) or {}
    for entry in transient.values():
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("resource_id") or "").strip()
        if eid and (eid == img_id or eid == resolved):
            return not bool(entry.get("stale_after_capture"))
    return False


def _extract_offload_text(result: Any, serialized: str) -> tuple[str, Any]:
    """Unwrap pure-text MCP envelopes before offloading to avoid nested JSON escaping bloat."""
    if (
        isinstance(result, dict)
        and isinstance(result.get("content"), list)
        and result["content"]
        and set(result.keys()).issubset({"content", "isError"})
        and not result.get("isError")
        and all(
            isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            for part in result["content"]
        )
    ):
        unwrapped = "\n".join(part["text"] for part in result["content"])
        parsed_inner: Any = None
        if unwrapped.startswith("{") and unwrapped.endswith("}"):
            try:
                candidate = json.loads(unwrapped)
                if isinstance(candidate, dict):
                    parsed_inner = candidate
            except (ValueError, TypeError):
                pass
        return unwrapped, parsed_inner
    return serialized, result


def _is_pre_execution_rejection(error: Exception) -> bool:
    """Return True when an exception deterministically prevented side-effect execution."""
    error_data = getattr(error, "data", None)
    if isinstance(error_data, dict) and (
        error_data.get("executionStarted") is False or error_data.get("effectState") == "none"
    ):
        return True
    code = getattr(error, "code", None)
    return isinstance(error, AppError) and isinstance(code, str) and code.upper() in _PRE_EXECUTION_ERROR_CODES


_NON_DELIVERABLE_STATE_TOOLS = frozenset({
    "todo_update",
    "task_state_update",
    "plan_submit",
    "ask_user",
    "uncertain_action_resolve",
    "tool_search",
    "browser_wait",
    "browser_wait_for",
})
_BUILTIN_ARTIFACT_TOOLS = frozenset({"artifact_write", "artifact_edit", "artifact_submit"})


def _extract_result_dict_candidates(result: Any) -> list[dict]:
    if not isinstance(result, dict):
        return []
    candidates = [result]
    if isinstance(result.get("value"), dict):
        candidates.append(result["value"])
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                text = part["text"].strip()
                if text.startswith("{") and text.endswith("}"):
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict):
                            candidates.append(parsed)
                    except Exception:
                        pass
    return candidates


def _result_reported_unchanged(result: Any) -> bool:
    """Check whether a tool result explicitly indicates no state change occurred."""
    return any(
        item.get("unchanged") is True or item.get("changed") is False or item.get("status") == "unchanged"
        for item in _extract_result_dict_candidates(result)
    )


def _result_reported_applied(result: Any) -> bool:
    """Check whether a tool result carries explicit confirmation that a state change was applied."""
    return any(
        item.get("applied") is True or item.get("changed") is True or item.get("status") == "applied"
        for item in _extract_result_dict_candidates(result)
    )


def is_readonly_eval_call(result: Any = None) -> bool:
    """Return True ONLY when the trusted Host explicitly marked the eval result as read-only.

    Untrusted page JS output ({ok: false}, {changed: false}) and static JS regexes are never
    trusted to prove that arbitrary page script execution had no side effect.
    """
    return isinstance(result, dict) and result.get("trustedReadOnly") is True


def derive_tool_effects(
    tool_name: str,
    args: Any,
    tool_cls: str,
    mutated_page: bool,
    *,
    result: Any = None,
    failed: bool = False,
    effect_unknown: bool = False,
    protocol: str | None = None,
    source: str | None = None,
    original_name: str | None = None,
    effect_type: str | None = None,
    call_id: str | None = None,
    tab_id: str | None = None,
) -> list[dict[str, Any]]:
    """Produce one or more normalized ToolEffect records (supporting multi-artifact outputs)."""
    arg_dict = args if isinstance(args, dict) else {}
    ev_ref = call_id if isinstance(call_id, str) and call_id else None

    def _make(eff_type: str, status: str, resource_id: str | None = None) -> dict[str, Any]:
        eff: dict[str, Any] = {"type": eff_type, "status": status}
        if isinstance(resource_id, str) and resource_id.strip():
            eff["resourceId"] = resource_id.strip()
        if status == "applied" and ev_ref:
            eff["evidenceRefs"] = [ev_ref]
        return eff

    if failed:
        fail_type = "navigation" if tool_cls == "navigation" else ("artifact" if tool_name in _BUILTIN_ARTIFACT_TOOLS else "mutation")
        return [_make(fail_type, "unknown" if effect_unknown else "unchanged", tab_id if fail_type in ("mutation", "navigation") else None)]

    if tool_name in _NON_DELIVERABLE_STATE_TOOLS or tool_cls in ("readonly", "control"):
        return [_make("read", "unchanged")]

    if tool_cls == "navigation":
        nav_target = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make("navigation", "applied", nav_target)]

    if tool_name in _BUILTIN_ARTIFACT_TOOLS:
        res_id = str(arg_dict.get("name") or (result.get("name") if isinstance(result, dict) else "") or "").strip() or None
        return [_make("artifact", "applied", res_id)]

    if tool_name == "workspace_exec":
        artifacts = result.get("artifacts") if isinstance(result, dict) else None
        if isinstance(artifacts, list) and artifacts:
            effects: list[dict[str, Any]] = []
            for item in artifacts:
                res_id = str(item.get("name") if isinstance(item, dict) else item).strip() or None
                effects.append(_make("artifact", "applied", res_id))
            return effects
        return [_make("read", "unchanged")]

    if tool_name == "browser_tabs" and str(arg_dict.get("action") or "list").strip().lower() in ("list", "select"):
        return [_make("read", "unchanged")]

    if tool_name == "browser_evaluate":
        eval_tab = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        if isinstance(result, dict) and result.get("trustedReadOnly") is True:
            return [_make("read", "unchanged", eval_tab)]
        # Arbitrary page JS output ({applied:true}, {ok:false}, {changed:false}) is untrusted;
        # keep effect status unknown until corroborated by trusted read-back or visual evidence.
        return [_make("mutation", "unknown", eval_tab)]

    if mutated_page:
        page_tab = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make("mutation", "applied", page_tab)]

    is_mcp = protocol == "mcp" or tool_name.startswith("mcp_")
    if is_mcp:
        if effect_type == "read":
            return [_make("read", "unchanged")]
        if _result_reported_unchanged(result):
            eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
            return [_make(eff_t, "unchanged")]
        if effect_type in ("mutation", "artifact", "navigation"):
            res_id = str(arg_dict.get("path") or arg_dict.get("destination") or arg_dict.get("resourceId") or "").strip() or None
            return [_make(effect_type, "unknown" if effect_unknown else "applied", res_id)]
        if source == "mcp:builtin-filesystem" and (original_name or "") in FILESYSTEM_WRITES:
            res_id = str(arg_dict.get("path") or arg_dict.get("destination") or "").strip() or None
            return [_make("artifact", "unknown" if effect_unknown else "applied", res_id)]
        if tool_cls == "side_effect":
            res_id = str(arg_dict.get("path") or arg_dict.get("resourceId") or arg_dict.get("id") or "").strip() or None
            if not effect_unknown and _result_reported_applied(result):
                return [_make("mutation", "applied", res_id)]
            # External MCP tools returning bare success without declared effect contract require verification.
            return [_make("mutation", "unknown", res_id)]
        return [_make("mutation", "unknown")]

    if tool_cls == "side_effect":
        if effect_type == "read":
            return [_make("read", "unchanged")]
        if _result_reported_unchanged(result):
            eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
            return [_make(eff_t, "unchanged")]
        eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
        res_id = str(arg_dict.get("path") or arg_dict.get("name") or arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make(eff_t, "unknown" if effect_unknown else "applied", res_id)]

    return [_make("read", "unchanged")]


def derive_tool_effect(
    tool_name: str,
    args: Any,
    tool_cls: str,
    mutated_page: bool,
    *,
    result: Any = None,
    failed: bool = False,
    effect_unknown: bool = False,
    protocol: str | None = None,
    source: str | None = None,
    original_name: str | None = None,
    effect_type: str | None = None,
    call_id: str | None = None,
    tab_id: str | None = None,
) -> dict[str, Any]:
    """Produce a single normalized ToolEffect (first effect from derive_tool_effects)."""
    return derive_tool_effects(
        tool_name,
        args,
        tool_cls,
        mutated_page,
        result=result,
        failed=failed,
        effect_unknown=effect_unknown,
        protocol=protocol,
        source=source,
        original_name=original_name,
        effect_type=effect_type,
        call_id=call_id,
        tab_id=tab_id,
    )[0]


@dataclass
class ToolBatchResult:
    """Outcome summary for a batch of tool calls in one ReAct step."""

    mutated_page: bool
    last_failed: bool
    last_error: str
    policy_blocked: bool
    circuit_broken: bool
    stop_tool_hit: bool
    last_known_url: str
    last_action_sig: Any
    same_action_streak: int
    wrote_state: bool = False
    progress_kind: str = "no_progress"
    uncertain_side_effect: bool = False
    loop_signal: str | None = None
    blocked_signature: str | None = None
    batch_tool_identities: tuple[str, ...] = ()
    info_gain_report: dict[str, Any] | None = None
    info_gain_action: str | None = None


def _ledger_browser_scope(ledger: Any, run: dict, tab_id: str | None = None) -> str | None:
    if not hasattr(ledger, "browser_scope"):
        return None
    try:
        return ledger.browser_scope(run, tab_id=tab_id)
    except TypeError:
        return ledger.browser_scope(run)


def _ledger_is_tool_disabled(ledger: Any, identity: str, run: dict, tab_id: str | None = None) -> bool:
    if hasattr(ledger, "is_tool_disabled"):
        try:
            return bool(ledger.is_tool_disabled(identity, run, tab_id=tab_id))
        except TypeError:
            return bool(ledger.is_tool_disabled(identity, run))
    return identity in getattr(ledger, "disabled_tools", ())


class ToolExecutionService:
    """Executes tool_calls sequentially within a step with policy, circuit-breaker, and trace enforcement."""

    def _handle_tool_exception(
        self,
        *,
        error: Exception,
        tool_name: str,
        args: Any,
        dispatched: bool,
        tracks_uncertain: bool,
        desc: Any,
        browser_state: Any,
        run: dict,
        trace: dict,
        media: Any,
        ledger: Any,
        round_idx: int | None = None,
    ) -> tuple[dict[str, Any], bool, bool, bool]:
        """Classify an exception, update trace/ledger/domain state, and return (result, not_started, effect_unknown, policy_blocked)."""
        raw_data = getattr(error, "data", {})
        error_data = raw_data if isinstance(raw_data, dict) else {}
        error_code = str(getattr(error, "code", "") or "").upper()
        not_started = _is_pre_execution_rejection(error)
        stage = trace.get("executionPhase")
        outcome = exception_status(error)
        raw_inv = str(error_data.get("invocationStatus") or "").strip().lower()
        invocation_status = (
            raw_inv
            if raw_inv in ("failed", "unknown")
            else ("unknown" if outcome in ("timeout", "unknown") else "failed")
        )
        explicit_certainty = str(error_data.get("effectCertainty") or "").strip().lower()
        rolled_back = error_data.get("rolledBack") is True
        trusted_readonly = error_data.get("trustedReadOnly") is True
        deterministic_no_effect = (
            not_started
            or error_code in _DETERMINISTIC_NO_EFFECT_CODES
            or not tracks_uncertain
            or stage in {"preparing", "computing"}
            or rolled_back
            or trusted_readonly
        )
        if stage == "committed" or explicit_certainty == "certain":
            effect_certainty = "certain"
        elif explicit_certainty == "not_applied" and not (error_code == "EFFECT_UNCERTAIN"):
            effect_certainty = "not_applied"
        elif explicit_certainty == "unknown" or error_code == "EFFECT_UNCERTAIN":
            effect_certainty = "unknown"
        elif deterministic_no_effect:
            effect_certainty = "not_applied"
        elif dispatched and tracks_uncertain:
            effect_certainty = "unknown"
        else:
            effect_certainty = "not_applied"
        effect_unknown = effect_certainty == "unknown"
        policy_blocked = error_code == "TOOL_NOT_ALLOWED"
        trace["invocationStatus"] = invocation_status
        try:
            if desc and desc.domain_update:
                desc.domain_update(
                    browser_state=browser_state,
                    run=run,
                    trace=trace,
                    tool_name=tool_name,
                    args=args,
                    result=None,
                    status="unknown" if dispatched and not not_started else "failed",
                    media=media,
                    round_idx=round_idx,
                    capabilities=getattr(desc, "capabilities", None),
                )
        finally:
            record_uncertain_outcome(
                run,
                trace,
                status=invocation_status,
                effect_certainty=effect_certainty,
                detail=str(error),
            )
            ledger.finish(trace, outcome, error)
        detail = str(error) if isinstance(error, AppError) else "工具执行失败，请检查参数；结果未知时请读取核实"
        trace.update(status="失败", detail=detail[:2000])
        result: dict[str, Any] = {"error": trace["detail"]}
        if isinstance(error, AppError):
            result["code"] = error.code
            if (
                error_data
                or tool_name == "browser_evaluate"
                or error.code in {"TOOL_NOT_ALLOWED", "TOOL_DEFERRED_NOT_ACTIVATED", "TOOL_TIMEOUT", "TOOL_CANCELLED"}
            ):
                result.update(code=error.code, **error_data)
        return result, not_started, effect_unknown, policy_blocked

    async def _serialize_and_offload_result(
        self,
        *,
        tool_name: str,
        args: Any,
        result: Any,
        failed: bool,
        desc: Any,
        rt: Any,
        run: dict,
        trace: dict,
        ledger: Any,
        model_messages: list[dict],
        budget: dict,
        context: Any = None,
        tool_cls: str | None = None,
    ) -> str:
        """Serialize a tool result, track skill reads, offload oversized payloads, and wrap untrusted output."""
        serialized = json.dumps(result, ensure_ascii=False)
        remaining_tokens = max(2000, budget["input_budget"] - ledger.estimate_with_anchor(model_messages))
        inline_limit = min(12000, max(4000, remaining_tokens * 2))
        is_reference = (
            getattr(desc, "content_kind", "observation") == "reference"
            if desc is not None
            else tool_name in {"skill_read", "doc_read", "artifact_read", "resource_read"}
        )
        reference_safety_cap = min(120000, max(12000, int(remaining_tokens * 2.5)))
        max_chars = reference_safety_cap if is_reference else min(18000, inline_limit + 6000)
        skill_batch = (
            tool_name == "skill_read"
            and isinstance(result, dict)
            and isinstance(result.get("files"), dict)
            and isinstance(result.get("id"), str)
        )
        multi_block_ref = (
            not failed
            and is_reference
            and isinstance(result, dict)
            and isinstance(result.get("files"), dict)
        )
        if skill_batch:
            trace["skillResources"] = [
                {"id": result["id"], "file": name}
                for name, text in result["files"].items()
                if isinstance(text, str)
            ]
        elif tool_name == "skill_read" and not failed and isinstance(result, str):
            trace["skillResources"] = [{"id": args.get("id"), "file": args.get("file") or "SKILL.md"}]

        # Unified content-shape post-processing pipeline (tool-agnostic, extension-agnostic):
        # Step 1: Unwrap pure-text envelope when applicable, then apply lossless compression by content shape.
        pure_text_mcp = False
        unwrapped_text = serialized
        index_candidate: Any = result
        parsed_slimmed: Any | None = None
        if not failed:
            if isinstance(result, str):
                unwrapped_text = result
                pure_text_mcp = True
            elif not multi_block_ref:
                unwrapped_text, index_candidate = _extract_offload_text(result, serialized)
                pure_text_mcp = unwrapped_text is not serialized
        effective_payload = unwrapped_text if pure_text_mcp else serialized
        if not failed and not multi_block_ref:
            effective_payload, parsed_slimmed = _slim_json_payload(effective_payload)
            if pure_text_mcp:
                unwrapped_text = effective_payload

        # Step 2a: Reference resources inline in full by default (Claude Code pattern);
        # Skill files are never truncated or offloaded to tool_result_read (whole-file capacity is enforced in skill_read).
        if multi_block_ref:
            raw_files: dict[str, Any] = result["files"]
            slimmed_files: dict[str, Any] = {}
            for name, value in raw_files.items():
                if isinstance(value, str):
                    slim_text, _ = _slim_json_payload(value)
                    slimmed_files[name] = slim_text
                else:
                    slimmed_files[name] = value
            base_envelope = {k: v for k, v in result.items() if k != "files"}
            full_slim_obj = {**base_envelope, "files": slimmed_files}
            full_slim_text = json.dumps(full_slim_obj, ensure_ascii=False)
            if tool_name == "skill_read" or len(full_slim_text) <= reference_safety_cap:
                message_content = full_slim_text
            else:
                inline_budget = max(4000, reference_safety_cap - 1200)
                inline_files: dict[str, Any] = {}
                overflow_files: dict[str, Any] = {}
                used_chars = len(json.dumps(base_envelope, ensure_ascii=False))
                for name, value in slimmed_files.items():
                    block_cost = len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False))
                    block_cost += len(str(name)) + 16
                    if used_chars + block_cost <= inline_budget:
                        inline_files[name] = value
                        used_chars += block_cost
                    else:
                        overflow_files[name] = value
                overflow_index = [
                    {
                        "file": name,
                        "inlined": name in inline_files,
                        "chars": len(val),
                        "lines": len(val.splitlines()),
                        **({"headings": hs} if (hs := extract_markdown_headings(val)) else {}),
                        **({"preview": val[:400]} if name not in inline_files else {}),
                    }
                    if isinstance(val, str)
                    else {"file": name, "inlined": name in inline_files, "value": val}
                    for name, val in slimmed_files.items()
                ]
                saved_ref = None
                saved_total_chars = None
                res_meta = None
                host_fn = getattr(rt, "host", None)
                if overflow_files and callable(host_fn):
                    try:
                        overflow_text = json.dumps({**base_envelope, "files": overflow_files}, ensure_ascii=False)
                        saved = await host_fn(
                            "toolResult.save",
                            {
                                "runId": run.get("parentRunId") or run["runId"],
                                "tool": tool_name,
                                "content": overflow_text,
                                "callId": str(trace.get("id") or ""),
                                "outputIndex": 0,
                                "holderKind": "message",
                                "holderId": str(trace.get("id") or ""),
                            },
                        )
                        if isinstance(saved, dict) and isinstance(saved.get("ref"), str):
                            from .scoped_worker import record_trusted_result_ref

                            saved_ref = saved["ref"]
                            record_trusted_result_ref(run, saved_ref)
                            saved_total_chars = saved.get("totalChars", len(overflow_text))
                            res_meta = saved.get("resource") if isinstance(saved.get("resource"), dict) else None
                            if res_meta:
                                trace["resourceRef"] = {
                                    "resourceId": res_meta.get("resourceId"),
                                    "version": res_meta.get("version"),
                                }
                    except Exception as save_err:
                        logger.warning("toolResult.save failed for multi-block %s: %s", tool_name, save_err)
                        trace["resultPersistFailed"] = True
                        trace["resultPersistError"] = str(save_err)
                partial_payload: dict[str, Any] = {
                    **base_envelope,
                    **({"files": inline_files} if inline_files else {}),
                    **({"resultRef": saved_ref} if saved_ref else {}),
                    **({"resource": res_meta} if res_meta else {}),
                    "tool": tool_name,
                    "totalChars": saved_total_chars if saved_total_chars is not None else len(full_slim_text),
                    "inlineCount": len(inline_files),
                    "overflowCount": len(overflow_files),
                    "fileIndex": overflow_index,
                    "note": (
                        f"已按窗口安全上限直接内联 {len(inline_files)} 份完整正文（见 files，无需重读）；"
                        f"其余 {len(overflow_files)} 份极端超限内容已外存并列出索引（见 fileIndex），按需单读或通过 tool_result_read(ref=...) 读取。"
                        if inline_files
                        else "批读内容超过窗口安全上限已外存并列出各块索引（见 fileIndex）；如需完整正文，请按需单读或通过 tool_result_read(ref=...) 读取。"
                    ),
                }
                message_content = json.dumps(partial_payload, ensure_ascii=False)
            should_offload = False
        elif is_reference and not failed:
            if tool_name != "skill_read" and len(effective_payload) > reference_safety_cap:
                message_content = (
                    effective_payload[:reference_safety_cap]
                    + f"\n...[参考文档超过单次上下文安全上限({reference_safety_cap} 字符)已截断，共 {len(effective_payload)} 字符]"
                )
            else:
                message_content = effective_payload
            should_offload = False
        else:
            if len(effective_payload) > max_chars:
                message_content = effective_payload[:max_chars] + f"\n...[内容过长已截断，共 {len(effective_payload)} 字符]"
            else:
                message_content = effective_payload

            # Step 2b: Strict 12,000 offload gate exclusively for runtime observation data.
            should_offload = not failed and (
                (desc is None or desc.allow_offload) and len(effective_payload) > inline_limit
            )
        if should_offload:
            host_fn = getattr(rt, "host", None)
            if callable(host_fn):
                try:
                    offload_text = effective_payload
                    saved = await host_fn(
                        "toolResult.save",
                        {
                            "runId": run.get("parentRunId") or run["runId"],
                            "tool": tool_name,
                            "content": offload_text,
                            "callId": str(trace.get("id") or ""),
                            "outputIndex": 0,
                            "holderKind": "message",
                            "holderId": str(trace.get("id") or ""),
                        },
                    )
                    if isinstance(saved, dict) and isinstance(saved.get("ref"), str):
                        from .scoped_worker import record_trusted_result_ref

                        record_trusted_result_ref(run, saved["ref"])
                        res_meta = saved.get("resource") if isinstance(saved.get("resource"), dict) else None
                        if res_meta:
                            trace["resourceRef"] = {
                                "resourceId": res_meta.get("resourceId"),
                                "version": res_meta.get("version"),
                            }
                        register_context_resource(
                            run,
                            ref=saved["ref"],
                            role="reference" if is_reference else "observation",
                            importance="normal",
                            version=str(res_meta.get("version")) if isinstance(res_meta, dict) and res_meta.get("version") is not None else None,
                            last_accessed_round=int((run.get("metrics") or {}).get("toolCalls") or 0),
                            summary=offload_text[:300],
                            source_call_id=str(trace.get("id") or ""),
                        )
                        outline_payload = _build_offload_outline(
                            offload_text,
                            parsed_slimmed,
                            inline_limit,
                            ref=saved["ref"],
                            tool_name=tool_name,
                            total_chars=saved.get("totalChars", len(offload_text)),
                            res_meta=res_meta,
                        )
                        message_content = json.dumps(outline_payload, ensure_ascii=False)
                except Exception as save_err:
                    logger.warning("toolResult.save failed for %s: %s", tool_name, save_err)
                    trace["resultPersistFailed"] = True
                    trace["resultPersistError"] = str(save_err)
                    if len(serialized) > max_chars:
                        message_content = json.dumps({
                            "ok": not failed,
                            "persistFailed": True,
                            "persistError": str(save_err),
                            "totalChars": len(serialized),
                            "preview": serialized[:max_chars],
                            "note": "工具操作已完成，但完整结果外存失败；不可将原操作视为失败，且不得假定完整正文已持久化。",
                        }, ensure_ascii=False)

        if desc and desc.untrusted_output and (not failed or tool_name == "browser_evaluate"):
            message_content = wrap_untrusted_content(message_content)
        return message_content

    async def execute_batch(
        self,
        *,
        context: Any,
        rt: Any,
        run: dict,
        chat: dict,
        ledger: Any,
        media: Any,
        browser_state: Any,
        tool_calls: list[dict],
        tools: list[dict],
        model_messages: list[dict],
        budget: dict,
        tool_counts: dict[str, int],
        total_tool_rounds: int,
        stop_on_tools: Any,
        last_known_url: str,
        last_action_sig: Any,
        same_action_streak: int,
    ) -> ToolBatchResult:
        mutated_page = False
        wrote_state = False
        last_failed = False
        last_error = ""
        policy_blocked = False
        circuit_broken = False
        stop_tool_hit = False
        batch_confirmed_write = False
        batch_user_clarified = False
        batch_uncertain_side_effect = False
        batch_tool_names: list[str] = []
        batch_executed_items: list[dict[str, Any]] = []
        batch_tool_identities: list[str] = []
        batch_facts: list[dict[str, Any]] = []
        batch_progress_signals: list[dict[str, Any]] = []
        batch_page_version: int | str | None = None
        ask_user_barrier_hit = False
        allowed_names = {definition["function"]["name"] for definition in tools}

        replay_blocked = False
        if getattr(ledger, "loop_blocked_signatures", None):
            planned = []
            for requested in tool_calls:
                fn = requested["function"]
                name = fn["name"]
                try:
                    params = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(params, dict):
                    continue
                if name == "tool_invoke":
                    name = str(params.get("name") or "").strip()
                    params = params.get("arguments") or {}
                    if not isinstance(params, dict):
                        continue
                original_name = name
                name = LEGACY_TOOL_ALIASES.get(name, name)
                if name in {"todo_update", "task_state_update", "task_state_read", "plan_submit",
                            "ask_user", "browser_handoff", "browser_wait", "browser_wait_for"}:
                    continue
                stable = str(context.tools.entries.get(original_name, (None, None, original_name))[2] or name)
                fp, _ = ExecutionLedger.compute_call_fingerprint(stable, {k: v for k, v in params.items() if k != "force"})
                planned.append({"toolIdentity": stable, "callFp": fp})
            replay_blocked = ledger.is_blocked_replay(planned)

        run["undispatchedCallIds"] = [item["id"] for item in tool_calls]
        for index, call in enumerate(tool_calls):
            ledger.check()
            trace = {
                "id": call["id"],
                "runId": run["runId"],
                "name": call["function"]["name"],
                "target": run["tabId"],
                "status": "执行中",
                "detail": "",
            }
            chat["traces"].append(trace)
            if getattr(rt, "user_handoff_requested", False):
                msg = "用户已主动接管网页，本批后续未执行操作已取消"
                trace.update(status="已取消", detail=msg)
                trace["invocationStatus"] = "cancelled"
                chat["messages"].append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"error": msg}, ensure_ascii=False),
                })
                await rt.checkpoint()
                continue
            if ask_user_barrier_hit:
                msg = "因前置 ask_user 等待用户回答，本工具已跳过执行"
                trace.update(status="已跳过", detail=msg)
                trace["invocationStatus"] = "skipped"
                chat["messages"].append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"deferred": True, "code": "ASK_USER_BARRIER", "note": msg}, ensure_ascii=False),
                })
                await rt.checkpoint()
                continue

            ledger.begin(trace, "tool")
            tool_name = call["function"]["name"]
            canonical_name = LEGACY_TOOL_ALIASES.get(tool_name, tool_name)
            batch_tool_names.append(canonical_name)
            args: Any = call["function"].get("arguments") or "{}"
            failed = False
            effect_unknown = False
            not_started = False
            dispatched = False
            tracks_uncertain = False
            result: Any = None
            desc = context.tools.descriptor(tool_name if tool_name in context.tools.entries else canonical_name) if hasattr(context.tools, "descriptor") else None
            if tool_name == "task_state_read":
                tool_cls = "readonly"
            elif tool_name in LEGACY_TOOL_ALIASES:
                tool_cls = context.tools.classifications.get(canonical_name) or builtin_classification(canonical_name)
            else:
                tool_cls = context.tools.classifications.get(tool_name)
            tool_protocol = getattr(context.tools, "protocols", {}).get(tool_name if tool_name in context.tools.entries else canonical_name)
            policy = getattr(desc, "execution", ExecutionPolicy())
            trace["classification"] = tool_cls
            trace["tracksUncertainEffects"] = tool_cls in ("side_effect", "unknown") and policy.track_uncertain_effects
            tool_source = tool_protocol or "builtin"
            parent_run = getattr(rt, "parent_run", None)
            write_lock: asyncio.Lock | None = None
            write_lock_acquired = False
            needs_write_lock = False
            try:
                try:
                    await rt.checkpoint()
                    if replay_blocked:
                        raise AppError(
                            f"调用 {tool_name} 与已阻塞的重复序列完全一致，禁止原样重放；请改用其他参数或已授权替代路径。",
                            "LOOP_REPLAY_BLOCKED",
                        )

                    raw_arguments = call["function"].get("arguments") or "{}"
                    try:
                        args = json.loads(raw_arguments)
                    except json.JSONDecodeError as json_err:
                        raise AppError(
                            f"工具 {tool_name} 参数 JSON 解析失败（第 {json_err.pos} 字符：{json_err.msg}），请检查引号与转义后重新调用",
                            "INVALID_TOOL_ARGS",
                        ) from json_err
                    if not isinstance(args, dict):
                        raise AppError("工具参数必须为对象", "INVALID_TOOL_ARGS")
                    via_proxy = False
                    if tool_name == "tool_invoke":
                        target_name = args.get("name")
                        if not isinstance(target_name, str) or not target_name.strip():
                            raise AppError("tool_invoke 必须提供有效的目标工具名称 name", "INVALID_TOOL_ARGS")
                        target_args = args.get("arguments")
                        if target_args is None:
                            target_args = {}
                        if not isinstance(target_args, dict):
                            raise AppError("tool_invoke 的 arguments 必须为对象", "INVALID_TOOL_ARGS")
                        via_proxy = True
                        tool_name = target_name.strip()
                        canonical_name = LEGACY_TOOL_ALIASES.get(tool_name, tool_name)
                        args = target_args
                        if batch_tool_names:
                            batch_tool_names[-1] = canonical_name
                        desc = context.tools.descriptor(tool_name if tool_name in context.tools.entries else canonical_name) if hasattr(context.tools, "descriptor") else None
                        if tool_name in LEGACY_TOOL_ALIASES:
                            tool_cls = context.tools.classifications.get(canonical_name) or builtin_classification(canonical_name)
                        else:
                            tool_cls = context.tools.classifications.get(tool_name)
                        tool_protocol = getattr(context.tools, "protocols", {}).get(tool_name if tool_name in context.tools.entries else canonical_name)
                        policy = getattr(desc, "execution", ExecutionPolicy())
                        tool_source = tool_protocol or "builtin"
                        trace["name"] = tool_name
                        trace["viaProxy"] = "tool_invoke"
                        trace["classification"] = tool_cls
                        trace["tracksUncertainEffects"] = tool_cls in ("side_effect", "unknown") and policy.track_uncertain_effects
                    if canonical_name == "browser_evaluate" and isinstance(args, dict) and "arguments" in args:
                        if set(args.keys()) != {"arguments"}:
                            raise AppError(
                                "browser_evaluate 参数冲突：不得同时传入外层 arguments 与其他顶层字段",
                                "INVALID_TOOL_ARGS",
                            )
                        inner_args = args.get("arguments")
                        if not isinstance(inner_args, dict) or not inner_args or "arguments" in inner_args:
                            raise AppError(
                                "browser_evaluate 的 arguments 必须为包含有效参数的非空对象",
                                "INVALID_TOOL_ARGS",
                            )
                        entry_def = context.tools.entries.get(canonical_name)
                        params_schema = (
                            ((entry_def[0] or {}).get("function") or {}).get("parameters")
                            if entry_def and isinstance(entry_def[0], dict)
                            else None
                        )
                        allowed_props = (
                            set((params_schema.get("properties") or {}).keys())
                            if isinstance(params_schema, dict) and isinstance(params_schema.get("properties"), dict)
                            else {"function", "element", "ref", "tabId"}
                        )
                        if (
                            not set(inner_args.keys()) <= allowed_props
                            or not isinstance(inner_args.get("function"), str)
                            or not inner_args["function"].strip()
                        ):
                            raise AppError(
                                "browser_evaluate 内层参数不符合 Schema（需提供非空 function 且不得包含未声明字段）",
                                "INVALID_TOOL_ARGS",
                            )
                        args = dict(inner_args)
                        trace["argsNormalized"] = True
                    if run.get("exploration"):
                        # Use exact child-local names. A legacy alias must never redirect a read.
                        discovered = getattr(context.tools, "explore_discovered", set())
                        if (canonical_name != tool_name or tool_name not in context.tools.entries
                                or (via_proxy and tool_name not in discovered)
                                or (context.tools.is_deferred(tool_name) and tool_name not in discovered)):
                            raise AppError("Tool unavailable", "EXPLORE_PERMISSION")
                    trace["arguments"] = copy.deepcopy(args)
                    if tool_name.startswith("artifact_") and isinstance(args.get("name"), str):
                        trace["target"] = f"artifact:{args['name']}"
                    elif tool_name == "tool_result_read" and isinstance(args.get("ref"), str):
                        trace["target"] = f"ref:{args['ref']}"
                    elif tool_name == "skill_read" and isinstance(args.get("id"), str):
                        trace["target"] = f"skill:{args['id']}"
                    elif tool_name.startswith(("task_state_", "todo_", "plan_", "verification_", "workspace_")) or tool_name in {"ask_user", "parallel_tasks", "explore", "artifact_list", "doc_read", "doc_write"}:
                        trace["target"] = f"internal:{tool_name}"
                    if desc and desc.pre_dispatch:
                        desc.pre_dispatch(run=run, chat=chat, args=args, tool_name=canonical_name, classification=tool_cls)
                    identity = context.tools.entries.get(canonical_name, (None, None, canonical_name))[2]
                    explicit_tab_id = (
                        args.get("tabId").strip()
                        if isinstance(args, dict) and isinstance(args.get("tabId"), str) and args["tabId"].strip()
                        else None
                    )
                    is_browser_scoped = canonical_name.startswith("browser_") or tool_source == "official_playwright_mcp"
                    browser_scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id) if is_browser_scoped else None
                    was_tool_disabled = _ledger_is_tool_disabled(ledger, identity, run, explicit_tab_id)
                    try:
                        circuit_reason = ledger.check_call_circuit(
                            identity,
                            args,
                            run=run,
                            scope=browser_scope_key,
                            tab_id=explicit_tab_id,
                        )
                    except TypeError:
                        circuit_reason = ledger.check_call_circuit(
                            identity,
                            args,
                            run=run,
                            scope=browser_scope_key,
                        )
                    if not circuit_reason and desc and desc.streak_scoped:
                        action_sig = (last_known_url, canonical_name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                        if action_sig == last_action_sig:
                            same_action_streak += 1
                        else:
                            last_action_sig = action_sig
                            same_action_streak = 1
                        if same_action_streak >= 3:
                            circuit_reason = f"工具 {tool_name} 在同一页面连续 {same_action_streak} 次以相同参数空转，已触发防鬼打墙熔断，请更换操作路径"
                    if circuit_reason:
                        circuit_broken = True
                        last_failed = True
                        last_error = circuit_reason
                        circuit_code = "TOOL_DISABLED" if was_tool_disabled else "TOOL_CIRCUIT_OPEN"
                        trace.update(status="已熔断", detail=circuit_reason, circuitBroken=True, errorCode=circuit_code)
                        ledger.finish(trace, "circuit_broken")
                        record_execution_fact(
                            run,
                            call_id=call["id"],
                            tool_name=canonical_name,
                            result={"error": circuit_reason, "circuitBroken": True, "code": circuit_code},
                            trace=trace,
                            failed=True,
                            effect_unknown=False,
                            error_code=circuit_code,
                            error_message=circuit_reason,
                            tool_cls=tool_cls or "unknown",
                            tool_source=tool_source,
                            scope_key=browser_scope_key or f"tool:{identity}",
                            is_internal=False,
                        )
                        chat["messages"].append({
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": json.dumps({"error": circuit_reason, "circuitBroken": True, "code": circuit_code}, ensure_ascii=False),
                        })
                        await rt.checkpoint()
                        continue

                    if getattr(context, "final_reply_block_tools", False):
                        raise AppError("当前模式或执行阶段不允许调用此工具", "TOOL_NOT_ALLOWED")
                    discovered_tools = set(run.get("discoveredTools") or [])
                    is_discovered_deferred = (
                        canonical_name in getattr(context, "deferred_tool_names", ())
                        and canonical_name in discovered_tools
                    )
                    if is_discovered_deferred:
                        active_filter = getattr(context, "active_tool_filter", None)
                        entry = context.tools.entries.get(canonical_name)
                        orig_name = entry[3] if entry and entry[3] else canonical_name
                        if active_filter is not None and not bool(active_filter(canonical_name, orig_name)):
                            raise AppError("当前模式或执行阶段不允许调用此工具", "TOOL_NOT_ALLOWED")
                    elif tool_name not in allowed_names and canonical_name not in allowed_names:
                        if canonical_name in getattr(context, "deferred_tool_names", ()):
                            raise AppError(
                                f'工具 {canonical_name} 为延迟加载扩展工具，尚未检索；请先调用 tool_search({{"names": ["{canonical_name}"]}}) 获取参数 Schema 后通过 tool_invoke 调用',
                                "TOOL_DEFERRED_NOT_ACTIVATED",
                            )
                        raise AppError("当前模式或执行阶段不允许调用此工具", "TOOL_NOT_ALLOWED")

                    write_lock = getattr(rt, "write_lock", None)
                    needs_write_lock = _is_controlled_write_tool(desc, tool_cls) and isinstance(write_lock, asyncio.Lock)
                    if needs_write_lock and write_lock is not None:
                        await write_lock.acquire()
                        write_lock_acquired = True
                        if run.get("status") == "cancelled" or (
                            isinstance(parent_run, dict) and parent_run.get("status") in ("cancelled", "aborted", "stopped")
                        ):
                            raise asyncio.CancelledError("任务在等待写锁期间已取消")
                    # Unconditional Write-Scope Enforcement (re-verified under Run write_lock
                    # so revocation or scope shrinkage while queued blocks dispatch).
                    scope_check = enforce_write_scope_pre_dispatch(
                        run=run,
                        tool_name=canonical_name,
                        desc=desc,
                        args=args,
                        tool_cls=tool_cls,
                        parent_run=parent_run if isinstance(parent_run, dict) else None,
                    )
                    if scope_check.get("checked"):
                        trace["writeScopeCheck"] = scope_check

                    # Capability Contract Check (after Permission & Write-Scope Check, before execution).
                    contract_check = check_capability_contract_pre_dispatch(
                        run=run,
                        tool_name=canonical_name,
                        desc=desc,
                        args=args,
                        registry=context.tools,
                        disabled_tools=getattr(ledger, "disabled_tools", frozenset()),
                        settings=getattr(getattr(rt, "config", None), "settings", None),
                        elapsed_ms=ledger.active_ms() if hasattr(ledger, "active_ms") else None,
                    )
                    if contract_check.get("checked") or contract_check.get("reason") == "arbitrary_script_boundary":
                        trace["capabilityContractCheck"] = contract_check

                    tracks_uncertain = trace["tracksUncertainEffects"]

                    has_unresolved_uncertain = bool(run.get("unresolvedUncertainActions")) or (
                        isinstance(parent_run, dict) and bool(parent_run.get("unresolvedUncertainActions"))
                    )
                    if has_unresolved_uncertain and (tool_cls in ("side_effect", "unknown") or needs_write_lock):
                        raise AppError(
                            "上轮中断存在结果未知的写操作，请先调用只读工具核查目标状态并通过 uncertain_action_resolve 逐项核实，或交由用户确认后再执行",
                            "UNCERTAIN_ACTION_BLOCKED",
                        )
                    if tracks_uncertain:
                        fp = action_fingerprint(run.get("profileId") or "", canonical_name, args, source=tool_source)
                        if fp in set(run.get("appliedActionFingerprints") or []) and fp not in set(run.get("reauthorizedFingerprints") or []):
                            raise AppError(
                                f"操作 {tool_name} 与此前已确认生效的操作相同，已被防重复提交保护拦截；如确需再次执行，请先通过 uncertain_action_resolve（conclusion='reauthorize'）获取用户授权",
                                "DUPLICATE_APPLIED_ACTION_BLOCKED",
                            )

                    limit = context.tools.limit(rt.config.settings, canonical_name)
                    if tool_counts.get(canonical_name, 0) >= limit:
                        raise AppError(f"工具 {canonical_name} 已达到本轮 {limit} 次调用上限")
                    tool_counts[canonical_name] = tool_counts.get(canonical_name, 0) + 1
                    rt.active_tool_call_id = call["id"]
                    force_read = bool(isinstance(args, dict) and args.get("force") is True)
                    if isinstance(args, dict) and "force" in args:
                        args = {k: v for k, v in args.items() if k != "force"}
                    read_cache_eligible = _is_read_cache_eligible(canonical_name, tool_cls, tool_source)
                    read_cache = run.setdefault("_readCache", {})
                    cache_key = _read_cache_key(canonical_name, args) if read_cache_eligible else ""
                    compact_count = len(run.get("compactEvents") or [])
                    page_rev = _current_page_revision(run, browser_state)
                    cached_entry = read_cache.get(cache_key) if (read_cache_eligible and not force_read) else None
                    cache_hit = False
                    if isinstance(cached_entry, dict) and cached_entry.get("compactCount") == compact_count:
                        if canonical_name in ("readImage", "readimage", "tool_result_read", "skill_read"):
                            cache_hit = True
                        else:
                            cache_hit = cached_entry.get("pageRevision") == page_rev

                    if cache_hit:
                        if canonical_name in ("readImage", "readimage"):
                            img_id = _extract_read_image_id(args)
                            result = {
                                "cached": True,
                                **({"imageId": img_id} if img_id else {}),
                                "notice": "当前周期已查看过该图片；若需重新查看像素细节请传 force=true。",
                            }
                        else:
                            result = {
                                "cached": True,
                                "notice": "当前会话已读取过完全相同的内容/资源，请直接复用已有上下文信息；如需强制重读请传 force=true。",
                            }
                    elif tool_name == "skill_read" and not force_read and "files" not in args and has_active_skill_read(chat, str(args.get("id") or ""), str(args.get("file") or "SKILL.md")):
                        result = {
                            "cached": True,
                            "notice": "当前会话已读取过完全相同的内容/资源，请直接复用已有上下文信息；如需强制重读请传 force=true。",
                        }
                    else:
                        cached_batch_files: list[str] = []
                        call_args = args
                        if tool_name == "skill_read" and not force_read and isinstance(args.get("files"), list) and args["files"]:
                            skill_id = str(args.get("id") or "")
                            uncached_files: list[Any] = []
                            for item in args["files"]:
                                fname = str(item or "").strip()
                                if fname and (
                                    has_active_skill_read(chat, skill_id, fname)
                                    or (
                                        isinstance(read_cache.get(_read_cache_key("skill_read", {"id": skill_id, "file": fname})), dict)
                                        and read_cache[_read_cache_key("skill_read", {"id": skill_id, "file": fname})].get("compactCount") == compact_count
                                    )
                                ):
                                    cached_batch_files.append(fname)
                                else:
                                    uncached_files.append(item)
                            if cached_batch_files and not uncached_files:
                                result = {
                                    "cached": True,
                                    "id": skill_id,
                                    "files": cached_batch_files,
                                    "notice": "当前会话已读取过全部请求文件，请直接复用已有上下文信息；如需强制重读请传 force=true。",
                                }
                                call_args = None
                            elif cached_batch_files:
                                call_args = {**args, "files": uncached_files}

                        if call_args is not None:
                            tool_desc = context.tools.descriptor(canonical_name)
                            locator_fields = getattr(tool_desc, "locator_fields", ()) if tool_desc else ()
                            locator_summary = build_locator_summary(call_args, locator_fields)
                            if locator_summary:
                                trace["locatorSummary"] = locator_summary
                            if tracks_uncertain:
                                trace["uncertainRecord"] = build_uncertain_record(
                                    call["id"],
                                    run,
                                    canonical_name,
                                    call_args,
                                    source=tool_source,
                                    classification=tool_cls,
                                    last_known_url=last_known_url,
                                    locator_fields=locator_fields,
                                    locator_summary=locator_summary,
                                )
                                trace["effectCertainty"] = "unknown"
                            run["undispatchedCallIds"] = [item["id"] for item in tool_calls[index + 1:]]
                            dispatched = True
                            if tool_name == "task_state_read" and tool_name not in context.tools.entries:
                                result = {
                                    "current": copy.deepcopy(run.get("taskState") or {}),
                                    "previous": copy.deepcopy(run.get("previousTaskState")),
                                    "snapshot": build_task_snapshot(run),
                                }
                            else:
                                trace["executionLocation"] = policy.location
                                trace["executionPhase"] = "preparing" if policy.location == "isolated" else "dispatched"
                                with invocation(trace, ledger):
                                    result = await context.tools.call(tool_name if tool_name in context.tools.entries else canonical_name, call_args)
                            if cached_batch_files and isinstance(result, dict) and isinstance(result.get("files"), dict):
                                for fname in cached_batch_files:
                                    result["files"].setdefault(
                                        fname,
                                        {"cached": True, "notice": "当前会话已读取完整正文，请直接复用；如需强制重读请传 force=true。"},
                                    )
                            if read_cache_eligible and not (isinstance(result, dict) and (result.get("error") or result.get("isError") is True)):
                                read_cache[cache_key] = {
                                    "compactCount": compact_count,
                                    "pageRevision": page_rev,
                                }

                    if not run.get("parentRunId"):
                        profile_id = str(run.get("profileId") or "")
                        ref_tracker = run.get("_refReadTracker")
                        if not isinstance(ref_tracker, dict) or ref_tracker.get("profileId") != profile_id:
                            ref_tracker = {
                                "profileId": profile_id,
                                "compactCount": compact_count,
                                "totalChars": 0,
                                "cycleChars": 0,
                                "filesRead": {},
                                "duplicateReads": 0,
                                "routedToExploreCount": 0,
                                "hinted": False,
                                "exploreUsed": False,
                            }
                            run["_refReadTracker"] = ref_tracker
                        elif ref_tracker.get("compactCount") != compact_count:
                            # Preserve task-level cumulative totals across Micro/Stage-2 compactions; only reset cycle counters.
                            ref_tracker["compactCount"] = compact_count
                            ref_tracker["cycleChars"] = 0
                            ref_tracker["hinted"] = False

                        if canonical_name == "tool_result_read" and isinstance(args, dict):
                            read_ref = str(args.get("ref") or args.get("resultRef") or "").strip()
                            if read_ref:
                                accessed_map = run.setdefault("_resultLastAccessedRound", {})
                                accessed_map[read_ref] = total_tool_rounds
                                offset_val = int(args.get("offset") or 0) if isinstance(args.get("offset"), int) else 0
                                limit_val = int(args.get("limit") or 0) if isinstance(args.get("limit"), int) else 0
                                range_pair = (offset_val, offset_val + limit_val) if limit_val > 0 else None
                                query_val = str(args.get("query") or args.get("expr") or "").strip() or None
                                res_total = result.get("totalChars") if isinstance(result, dict) and isinstance(result.get("totalChars"), int) else None
                                touch_resource_access(
                                    run,
                                    ref=read_ref,
                                    range_pair=range_pair,
                                    query=query_val,
                                    round_idx=total_tool_rounds,
                                    total_chars=res_total,
                                )
                                record_post_compact_reread(run, ref_or_call_id=read_ref, round_idx=total_tool_rounds)
                        elif canonical_name == "resource_read" and isinstance(args, dict):
                            rid = str(args.get("resourceId") or "").strip()
                            if rid:
                                ver = str(args.get("version") or (result.get("version") if isinstance(result, dict) else "") or "")
                                offset_val = int(args.get("offset") or 0) if isinstance(args.get("offset"), int) else 0
                                limit_val = int(args.get("limit") or 0) if isinstance(args.get("limit"), int) else 0
                                range_pair = (offset_val, offset_val + limit_val) if limit_val > 0 else None
                                query_val = str(args.get("query") or "").strip() or None
                                touch_resource_access(
                                    run,
                                    ref=rid,
                                    version=ver,
                                    range_pair=range_pair,
                                    query=query_val,
                                    round_idx=total_tool_rounds,
                                )
                                record_post_compact_reread(run, ref_or_call_id=rid, round_idx=total_tool_rounds)
                        if canonical_name == "explore":
                            ref_tracker["exploreUsed"] = True
                            ref_tracker["routedToExploreCount"] = int(ref_tracker.get("routedToExploreCount") or 0) + 1
                        elif desc is not None and getattr(desc, "content_kind", "observation") == "reference":
                            v3_metrics = ensure_v3_metrics(run)
                            if cache_hit or (isinstance(result, dict) and result.get("deduplicated") is True):
                                ref_tracker["duplicateReads"] = int(ref_tracker.get("duplicateReads") or 0) + 1
                                dup_len = len(json.dumps(result, ensure_ascii=False, default=str))
                                v3_metrics["duplicateReadChars"] = int(v3_metrics.get("duplicateReadChars") or 0) + dup_len
                            elif not (isinstance(result, dict) and (result.get("error") or result.get("isError") is True)):
                                files_map = ref_tracker.setdefault("filesRead", {})
                                sid = str(args.get("id") or "") if isinstance(args, dict) else ""
                                if isinstance(result, dict) and isinstance(result.get("files"), dict):
                                    # Batch read: accurately account per returned file, never mislabeling as SKILL.md.
                                    batch_added = 0
                                    for fname, fval in result["files"].items():
                                        if isinstance(fval, str):
                                            fchars = len(fval)
                                            batch_added += fchars
                                            fkey = f"{sid}:{fname}" if sid else str(fname)
                                            prev_f = files_map.get(fkey) if isinstance(files_map.get(fkey), dict) else {"chars": 0, "reads": 0}
                                            files_map[fkey] = {
                                                "chars": max(int(prev_f.get("chars") or 0), fchars),
                                                "reads": int(prev_f.get("reads") or 0) + 1,
                                                "lastRound": total_tool_rounds,
                                            }
                                            touch_resource_access(run, ref=f"skill:{fkey}" if sid else fkey, range_pair=(0, fchars), round_idx=total_tool_rounds, total_chars=fchars)
                                    added_chars = batch_added
                                else:
                                    if isinstance(result, str):
                                        added_chars = len(result)
                                    elif isinstance(result, dict) and isinstance(result.get("text"), str):
                                        added_chars = len(result["text"])
                                    elif isinstance(result, dict) and isinstance(result.get("excerpt"), str):
                                        added_chars = len(result["excerpt"])
                                    else:
                                        added_chars = len(json.dumps(result, ensure_ascii=False, default=str))
                                    fsingle = str(args.get("file") or "") if isinstance(args, dict) else ""
                                    if sid or fsingle:
                                        fkey = f"{sid}:{fsingle or 'SKILL.md'}"
                                        prev_f = files_map.get(fkey) if isinstance(files_map.get(fkey), dict) else {"chars": 0, "reads": 0}
                                        files_map[fkey] = {
                                            "chars": max(int(prev_f.get("chars") or 0), added_chars),
                                            "reads": int(prev_f.get("reads") or 0) + 1,
                                            "lastRound": total_tool_rounds,
                                        }
                                        touch_resource_access(run, ref=f"skill:{fkey}" if sid else fkey, range_pair=(0, added_chars) if added_chars > 0 else None, round_idx=total_tool_rounds, total_chars=added_chars)
                                        record_post_compact_reread(run, ref_or_call_id=f"skill:{fkey}" if sid else fkey, round_idx=total_tool_rounds)
                                if not (isinstance(result, dict) and result.get("budgetLimited") is True):
                                    # skill_read already settles normal inline chars predictively in reference_router.py;
                                    # only accumulate here for other reference tools to prevent double-counting.
                                    if canonical_name != "skill_read":
                                        ref_tracker["totalChars"] = int(ref_tracker.get("totalChars") or 0) + added_chars
                                    ref_tracker["cycleChars"] = int(ref_tracker.get("cycleChars") or 0) + added_chars
                                    v3_metrics["referenceInlineChars"] = int(ref_tracker.get("totalChars") or 0)
                                if (
                                    "explore" in context.tools.entries
                                    and ref_tracker["totalChars"] >= 32000
                                    and not ref_tracker.get("hinted")
                                    and not ref_tracker.get("exploreUsed")
                                    and not (isinstance(result, dict) and result.get("budgetLimited") is True)
                                ):
                                    ref_tracker["hinted"] = True
                                    from .explore import build_explore_suggestion

                                    ref_ids = [f"skill:{args['id']}"] if isinstance(args, dict) and isinstance(args.get("id"), str) and args["id"].strip() else []
                                    suggestion = build_explore_suggestion(
                                        "research-references",
                                        "在隔离上下文中对比并汇总剩余候选参考文档或外存结果的关键约束",
                                        refs=ref_ids,
                                    )
                                    hint_msg = (
                                        f"当前任务主上下文已累计内联约 {ref_tracker['totalChars']} 字符参考文档；"
                                        "已进入优先隔离探索策略：后续跨多篇文档、Schema 或外存结果（resultRef）的调研/选型，请优先调用 explore（见 exploreSuggestion）汇总，避免挤占主上下文。"
                                    )
                                    if isinstance(result, dict):
                                        result.setdefault("exploreSuggestion", suggestion)
                                        result.setdefault("exploreHint", hint_msg)
                                    elif isinstance(result, str):
                                        result = {"text": result, "exploreSuggestion": suggestion, "exploreHint": hint_msg}
                        run["exploreMetrics"] = {
                            "totalInlineChars": int(ref_tracker.get("totalChars") or 0),
                            "cycleInlineChars": int(ref_tracker.get("cycleChars") or 0),
                            "duplicateReads": int(ref_tracker.get("duplicateReads") or 0),
                            "routedToExploreCount": int(ref_tracker.get("routedToExploreCount") or 0),
                        }

                    outcome_obj = (
                        desc.normalize_result(tool_name, result)
                        if desc and desc.normalize_result
                        else default_normalize_outcome(
                            tool_name,
                            result,
                            protocol=tool_protocol,
                            tracks_uncertain=tracks_uncertain,
                        )
                    )
                    result = outcome_obj.result
                    reported_error = outcome_obj.reported_error
                    trace["reportedError"] = reported_error
                    trace["invocationStatus"] = outcome_obj.diagnostic_status or outcome_obj.status
                    failed = reported_error
                    effect_unknown = outcome_obj.effect_certainty == "unknown" and tracks_uncertain
                    if outcome_obj.diagnostic_status == "timeout":
                        trace["resultState"] = "none" if outcome_obj.effect_certainty == "not_applied" else "unknown"
                    if outcome_obj.error_message:
                        last_error = outcome_obj.error_message

                    structured_web_read = canonical_name in ("web_fetch", "web_search", "browser_navigate")
                    value_status = None
                    evidence_available = canonical_name != "web_search"
                    if structured_web_read and isinstance(result, dict):
                        value_status = result.get("contentStatus")
                        if value_status:
                            trace["contentStatus"] = value_status
                            evidence_available = value_status == "usable"
                        if result.get("requestStatus"):
                            trace["requestStatus"] = result["requestStatus"]
                        if isinstance(result.get("executed"), bool):
                            trace["executed"] = result["executed"]
                        if result.get("failureReason"):
                            trace["failureReason"] = result["failureReason"]
                        if isinstance(result.get("recovery"), dict):
                            trace["webRecovery"] = result["recovery"]
                        if isinstance(result.get("items"), list) and canonical_name == "web_fetch":
                            evidence_available = any(
                                (item.get("result") or {}).get("contentStatus") == "usable" for item in result["items"]
                            )
                        if result.get("userTab") is True and isinstance(result.get("tabId"), str):
                            trace["openedTabId"] = result["tabId"]
                    if evidence_available and not failed and (desc.evidence_eligible if desc else (tool_cls == "readonly" and tool_name not in {"task_state_read", "tool_result_read", "skill_read", "parallel_tasks", "explore"})):
                        trace["verifiedRead"] = True

                    record_uncertain_outcome(
                        run,
                        trace,
                        status=outcome_obj.diagnostic_status or outcome_obj.status,
                        effect_certainty=outcome_obj.effect_certainty,
                        detail=last_error,
                    )

                    media_result = media.ingest_tool_result_details(tool_name, call["id"], result, total_tool_rounds)
                    result = media_result.cleaned_result
                    updated_ids = getattr(media_result, "updated_resource_ids", ()) or ()
                    if updated_ids:
                        from .visual_verification import invalidate_visual_states_for_reference, mark_visual_evidence_stale, reopen_stale_visual_todos
                        for updated_ref_id in updated_ids:
                            invalidate_visual_states_for_reference(run, updated_ref_id)
                            mark_visual_evidence_stale(run, reference_id=updated_ref_id)
                            reopen_stale_visual_todos(run, reference_id=updated_ref_id)
                    call_mutated_page = False
                    if desc and desc.domain_update:
                        bs_info = desc.domain_update(
                            browser_state=browser_state,
                            run=run,
                            trace=trace,
                            tool_name=tool_name,
                            args=args,
                            result=result,
                            status=outcome_obj.status,
                            media=media,
                            round_idx=total_tool_rounds,
                            capabilities=getattr(desc, "capabilities", None),
                        )
                        if bs_info.get("mutated_page"):
                            mutated_page = True
                            call_mutated_page = True
                        if bs_info.get("last_url"):
                            last_known_url = bs_info["last_url"]
                        if bs_info.get("last_url") or last_known_url:
                            trace["observedUrl"] = bs_info.get("last_url") or last_known_url
                        if bs_info.get("reset_streak"):
                            last_action_sig, same_action_streak = None, 0
                    tool_effects = derive_tool_effects(
                        canonical_name,
                        args,
                        tool_cls or "unknown",
                        call_mutated_page,
                        result=result,
                        failed=failed,
                        effect_unknown=effect_unknown,
                        protocol=tool_protocol,
                        source=desc.source if desc else tool_source,
                        original_name=desc.original_name if desc else None,
                        effect_type=desc.effect_type if desc else None,
                        call_id=call["id"],
                        tab_id=run.get("tabId"),
                    )
                    trace["toolEffect"] = tool_effects[0]
                    if len(tool_effects) > 1:
                        trace["toolEffects"] = tool_effects
                    if not failed:
                        from .state_machine import fulfill_task_requirement
                        for eff in tool_effects:
                            if eff["status"] == "applied" and (
                                eff["type"] == "mutation"
                                or (eff["type"] == "artifact" and canonical_name != "workspace_exec")
                            ):
                                wrote_state = True
                                fulfill_task_requirement(
                                    run,
                                    eff["type"],
                                    evidence_ref=call["id"],
                                    resource_id=eff.get("resourceId"),
                                )
                            if eff["status"] == "unknown" and eff["type"] in ("mutation", "artifact", "navigation"):
                                batch_uncertain_side_effect = True
                        # Confirmed target write: trusted applied write effect (never browser_evaluate unknown,
                        # never navigation/files/todo/task_state/self-reported page ok) or passed verification.
                        if any(
                            eff["status"] == "applied"
                            and (
                                (eff["type"] == "artifact" and canonical_name != "workspace_exec")
                                or (eff["type"] == "mutation" and canonical_name != "browser_evaluate")
                            )
                            for eff in tool_effects
                        ):
                            batch_confirmed_write = True
                        elif canonical_name == "verification_submit" and isinstance(result, dict) and result.get("passed") is True:
                            batch_confirmed_write = True
                        elif canonical_name == "ask_user" and isinstance(result, dict) and result.get("answered") is True:
                            batch_user_clarified = True
                    if canonical_name == "browser_evaluate" and isinstance(result, dict):
                        probe_diag: dict[str, Any] = {}
                        for pk in (
                            "trustedReadOnly",
                            "readOnlyProbeReason",
                            "readOnlyProbeDetail",
                            "readOnlyProbeMs",
                            "readOnlyProbeObservationMs",
                            "readOnlyProbeMutationCount",
                        ):
                            if pk in result:
                                probe_diag[pk] = result[pk]
                        if probe_diag:
                            trace["readOnlyProbe"] = probe_diag
                    trace.update(status="调用失败" if reported_error else "调用结束", detail=json.dumps(result, ensure_ascii=False)[:4000])
                    ledger.finish(trace, outcome_obj.diagnostic_status or ("failed" if reported_error else "succeeded"))
                except asyncio.CancelledError:
                    if desc and desc.domain_update:
                        try:
                            desc.domain_update(
                                browser_state=browser_state,
                                run=run,
                                trace=trace,
                                tool_name=tool_name,
                                args=args,
                                result=None,
                                status="cancelled" if dispatched else "failed",
                                media=media,
                                round_idx=total_tool_rounds,
                                capabilities=getattr(desc, "capabilities", None),
                            )
                        except StateIntegrityError:
                            pass
                    stage = trace.get("executionPhase")
                    if stage == "committed":
                        detail, certainty = "已停止；产物已写入", "certain"
                    elif not dispatched:
                        detail, certainty = "已停止，未执行", "not_applied"
                    elif tool_cls == "readonly" or stage in {"preparing", "computing"}:
                        detail, certainty = "已停止", "not_applied"
                    elif tracks_uncertain or stage == "submitting":
                        detail, certainty = "已停止；已发出的操作可能已经生效", "unknown"
                    else:
                        detail, certainty = "已停止", "unknown"
                    trace.update(status="已停止", detail=detail)
                    record_uncertain_outcome(run, trace, status="cancelled", effect_certainty=certainty, detail=detail)
                    if needs_write_lock and isinstance(parent_run, dict):
                        _safe_sync_worker_write_fact_to_parent(
                            worker_run=run,
                            parent_run=parent_run,
                            call_id=call["id"],
                            tool_name=canonical_name,
                            result={"error": detail, "cancelled": True},
                            trace=trace,
                            tool_effects=None,
                            failed=True,
                            effect_unknown=(certainty == "unknown"),
                            error_code="CANCELLED",
                            error_message=detail,
                            tool_cls=tool_cls or "unknown",
                            tool_source=tool_source,
                            scope_key=None,
                            trusted_output=False,
                        )
                    ledger.finish(trace, "cancelled")
                    chat["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"error": trace["detail"]}, ensure_ascii=False)})
                    raise
                except StateIntegrityError as error:
                    if dispatched and tracks_uncertain:
                        record_uncertain_outcome(run, trace, status="unknown", effect_certainty="unknown", detail=str(error))
                        if needs_write_lock and isinstance(parent_run, dict):
                            _safe_sync_worker_write_fact_to_parent(
                                worker_run=run,
                                parent_run=parent_run,
                                call_id=call["id"],
                                tool_name=canonical_name,
                                result={"error": str(error)},
                                trace=trace,
                                tool_effects=None,
                                failed=True,
                                effect_unknown=True,
                                error_code="STATE_INTEGRITY_ERROR",
                                error_message=str(error),
                                tool_cls=tool_cls or "unknown",
                                tool_source=tool_source,
                                scope_key=None,
                                trusted_output=False,
                            )
                    ledger.finish(trace, "failed", error)
                    raise
                except Exception as error:
                    failed = True
                    result, not_started, effect_unknown, hit_policy_block = self._handle_tool_exception(
                        error=error,
                        tool_name=tool_name,
                        args=args,
                        dispatched=dispatched,
                        tracks_uncertain=tracks_uncertain,
                        desc=desc,
                        browser_state=browser_state,
                        run=run,
                        trace=trace,
                        media=media,
                        ledger=ledger,
                        round_idx=total_tool_rounds,
                    )
                    if hit_policy_block:
                        policy_blocked = True
                    last_error = str(result.get("error") or "")

                if failed and isinstance(result, dict):
                    err_ev = run.setdefault("toolErrorEvidence", [])
                    if isinstance(err_ev, list) and call["id"] not in err_ev:
                        err_ev.append(call["id"])
                        if len(err_ev) > 40:
                            del err_ev[:-40]
                    err_code_upper = str(result.get("code") or "").upper()
                    advice = recovery(err_code_upper, dispatched and not not_started, effect_unknown)
                    trace["recovery"] = advice
                    result["recovery"] = advice
                    if (
                        tool_name in ("readImage", "readimage", "image_crop", "image_compare", "browser_visual_compare")
                        and err_code_upper in {"IMAGE_REF_NOT_FOUND", "ATTACHMENT_NOT_FOUND", "INVALID_ARGUMENT"}
                        and media is not None
                        and hasattr(media, "list_available_image_ids")
                        and "availableImageIds" not in result
                    ):
                        avail_ids = media.list_available_image_ids()
                        if avail_ids:
                            result["availableImageIds"] = avail_ids
                last_failed = failed
                if not failed:
                    last_error = ""
                    policy_blocked = False
                if not failed and stop_on_tools and tool_name in stop_on_tools:
                    if tool_name != "plan_submit" or (isinstance(result, dict) and result.get("approved") is True):
                        stop_tool_hit = True
                identity = context.tools.entries.get(tool_name, (None, None, tool_name))[2]
                explicit_tab_id = (
                    args.get("tabId").strip()
                    if isinstance(args, dict) and isinstance(args.get("tabId"), str) and args["tabId"].strip()
                    else None
                )
                is_browser_scoped = canonical_name.startswith("browser_") or tool_source == "official_playwright_mcp"
                err_code_for_ledger = str(result.get("code") or "").upper() if (failed and isinstance(result, dict)) else None
                browser_scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id) if is_browser_scoped else None
                try:
                    outcome_flags = ledger.record_call_outcome(
                        identity,
                        args,
                        failed,
                        error_code=err_code_for_ledger,
                        run=run,
                        scoped_browser=is_browser_scoped,
                        tab_id=explicit_tab_id,
                    )
                except TypeError:
                    outcome_flags = ledger.record_call_outcome(
                        identity,
                        args,
                        failed,
                        error_code=err_code_for_ledger,
                        run=run,
                        scoped_browser=is_browser_scoped,
                    )
                fact_error_code = err_code_for_ledger
                fact_error_message = last_error if failed else None
                if outcome_flags["tool_disabled"]:
                    circuit_broken = True
                    trace["circuitBroken"] = True
                    run["toolDisabledWarning"] = f"工具 {tool_name} 已连续失败 6 次，本轮已熔断停用。请改用其他方式或向用户汇总当前进度。"
                    if not fact_error_code or fact_error_code not in {"TAB_QUARANTINED", "TAB_RECOVERING", "BROWSER_RECHECK_REQUIRED"}:
                        fact_error_code = "TOOL_DISABLED"
                        fact_error_message = run["toolDisabledWarning"]
                if fact_error_code in {"TAB_QUARANTINED", "TAB_RECOVERING", "BROWSER_RECHECK_REQUIRED"}:
                    scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id)
                elif is_browser_scoped:
                    scope_key = browser_scope_key
                elif fact_error_code in {"TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"} or not failed:
                    scope_key = f"tool:{identity}"
                else:
                    scope_key = None
                record_execution_fact(
                    run,
                    call_id=call["id"],
                    tool_name=canonical_name,
                    result=result,
                    trace=trace,
                    tool_effects=trace.get("toolEffects") or ([trace["toolEffect"]] if isinstance(trace.get("toolEffect"), dict) else None),
                    failed=failed,
                    effect_unknown=effect_unknown,
                    error_code=fact_error_code,
                    error_message=fact_error_message,
                    tool_cls=tool_cls or "unknown",
                    tool_source=tool_source,
                    scope_key=scope_key,
                    trusted_output=bool(
                        desc and not desc.untrusted_output
                        and (desc.builtin_trusted or (desc.source == "builtin" and tool_source == "builtin"))
                    ),
                    is_internal=(tool_cls == "control" or canonical_name in {"verification_submit", "completion_submit"}),
                )
                if needs_write_lock and isinstance(parent_run, dict):
                    _safe_sync_worker_write_fact_to_parent(
                        worker_run=run,
                        parent_run=parent_run,
                        call_id=call["id"],
                        tool_name=canonical_name,
                        result=result,
                        trace=trace,
                        tool_effects=trace.get("toolEffects") or ([trace["toolEffect"]] if isinstance(trace.get("toolEffect"), dict) else None),
                        failed=failed,
                        effect_unknown=effect_unknown,
                        error_code=fact_error_code,
                        error_message=fact_error_message,
                        tool_cls=tool_cls or "unknown",
                        tool_source=tool_source,
                        scope_key=scope_key,
                        trusted_output=bool(
                            desc and not desc.untrusted_output
                            and (desc.builtin_trusted or (desc.source == "builtin" and tool_source == "builtin"))
                        ),
                    )
            finally:
                if write_lock_acquired and write_lock is not None:
                    write_lock.release()
                    write_lock_acquired = False
            if not failed and canonical_name == "browser_task_resolve":
                clear_execution_fact_blockers(run, codes={"BROWSER_RECHECK_REQUIRED"})
            if not failed and hasattr(ledger, "bump_tab_generation"):
                should_bump_tab = (
                    (canonical_name == "browser_handoff" and isinstance(result, dict) and result.get("resumed") is True)
                    or canonical_name in ("browser_navigate", "browser_navigate_back", "browser_close")
                    or (canonical_name == "browser_tabs" and isinstance(args, dict) and args.get("action") == "close")
                )
                if should_bump_tab:
                    affected_tab = (
                        str(
                            (result.get("closedTabId") if isinstance(result, dict) else None)
                            or (result.get("tabId") if isinstance(result, dict) and canonical_name == "browser_handoff" else None)
                            or explicit_tab_id
                            or run.get("tabId")
                            or ""
                        ).strip()
                        or None
                    )
                    old_scope = ledger.bump_tab_generation(run, tab_id=affected_tab)
                    clear_execution_fact_blockers(
                        run,
                        scope_key=old_scope,
                        codes={"TAB_QUARANTINED", "TAB_RECOVERING", "TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"},
                    )
            if (
                not failed
                and canonical_name == "uncertain_action_resolve"
                and not run.get("unresolvedUncertainActions")
                and hasattr(ledger, "clear_browser_scope")
            ):
                ledger.clear_browser_scope()
                clear_execution_fact_blockers(run, scope_key=ledger.browser_scope(run))
            if outcome_flags["repeat_warning"]:
                run["repeatWarning"] = True
                trace["repeatWarning"] = True

            unchanged_screenshot = False
            if not failed and canonical_name == "browser_take_screenshot" and isinstance(result, dict):
                shot_state = browser_state if hasattr(browser_state, "record_ordinary_screenshot") else ensure_browser_state(rt)
                unchanged_screenshot = shot_state.record_ordinary_screenshot(
                    run,
                    args,
                    result,
                    media=media,
                    explicit_tab_id=explicit_tab_id,
                )

            if effect_unknown:
                batch_uncertain_side_effect = True

            # Record executed item for the 24-batch ordered-window loop detector BEFORE truncation/offload.
            # Cache-hit calls still participate; interactive ask_user/browser_handoff are not background waiting;
            # external tools returning polling.waiting cannot pause loop detection.
            is_interactive_wait = canonical_name in {"ask_user", "browser_handoff"}
            is_trusted_bg_wait = (
                canonical_name in {"browser_wait", "browser_wait_for"}
                or (tool_source == "builtin" and isinstance(result, dict) and result.get("trustedWaiting") is True)
            )
            is_passive_call = canonical_name in {"todo_update", "task_state_update", "task_state_read", "plan_submit", "tool_search"} or is_interactive_wait
            if not is_interactive_wait:
                stable_id = str(identity or canonical_name)
                call_fp, param_fp = ExecutionLedger.compute_call_fingerprint(stable_id, args if isinstance(args, dict) else {})
                if failed:
                    payload_for_fp: Any = {"error": last_error, "errorCode": err_code_for_ledger}
                elif canonical_name.startswith("browser_") or canonical_name == "image_compare":
                    payload_for_fp = project_browser_result_for_loop(
                        canonical_name,
                        args,
                        result,
                        explicit_tab_id=explicit_tab_id,
                    )
                elif isinstance(result, dict):
                    payload_for_fp = {
                        k: v
                        for k, v in result.items()
                        if k not in ("runId", "callId", "durationMs", "wallMs", "authorizationMs")
                    }
                else:
                    payload_for_fp = result
                res_fp = ExecutionLedger.compute_result_fingerprint(payload_for_fp)
                batch_executed_items.append({
                    "toolIdentity": stable_id,
                    "callFp": call_fp,
                    "paramFp": param_fp,
                    "resultFp": res_fp,
                    "waiting": is_trusted_bg_wait,
                    "passive": is_passive_call,
                })
                if not is_passive_call and not is_trusted_bg_wait:
                    batch_tool_identities.append(stable_id)
                    pv = (
                        result.get("pageRevision")
                        if isinstance(result, dict) and result.get("pageRevision") is not None
                        else (
                            (result.get("page") or {}).get("pageRevision")
                            if isinstance(result, dict) and isinstance(result.get("page"), dict)
                            else getattr(browser_state, "page_revision", 0)
                        )
                    )
                    if pv is not None:
                        batch_page_version = pv
                    batch_facts.extend(
                        normalize_tool_facts(
                            canonical_name,
                            args,
                            result,
                            call_id=str(call.get("id") or ""),
                            page_version=pv if pv is not None else 0,
                            failed=failed,
                            error_code=err_code_for_ledger,
                            page_url=last_known_url or None,
                        )
                    )
                    trusted_progress = bool(
                        desc is not None
                        and isinstance(getattr(desc, "capabilities", None), dict)
                        and desc.capabilities.get("supportsExecutionProgress") is True
                    )
                    ep_sig = extract_execution_progress(result, trusted=trusted_progress)
                    if ep_sig:
                        batch_progress_signals.append(ep_sig)

            message_content = await self._serialize_and_offload_result(
                tool_name=tool_name,
                args=args,
                result=result,
                failed=failed,
                desc=desc,
                rt=rt,
                run=run,
                trace=trace,
                ledger=ledger,
                model_messages=model_messages,
                budget=budget,
                context=context,
                tool_cls=tool_cls,
            )
            chat["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": message_content})
            if canonical_name == "ask_user":
                ask_user_barrier_hit = True
            await rt.checkpoint()

        # Settle repetition detection once per completed tool batch (24-batch ordered window).
        loop_signal: str | None = None
        blocked_signature: str | None = None
        loop_status = "ok"
        if replay_blocked:
            batch_tool_identities = [item["toolIdentity"] for item in planned]
            loop_signal = "loop_blocked"
            loop_status = "blocked"
        elif hasattr(ledger, "record_tool_batch"):
            loop_eval = ledger.record_tool_batch(batch_executed_items)
            loop_signal = loop_eval.get("signal")
            loop_status = str(loop_eval.get("status") or "ok")
            blocked_signature = loop_eval.get("blockedSignature")
            if hasattr(ledger, "export_loop_checkpoint"):
                run["loopCheckpoint"] = ledger.export_loop_checkpoint()
            if loop_signal == "replan":
                run["streakWarning"] = (
                    "检测到连续重复的调用与结果序列（已满 3 个完整周期）。"
                    "请立即重新规划：更换参数、数据源或执行路径，或向用户确认阻塞点。"
                )
            elif loop_signal == "same_result_nudge":
                run["streakWarning"] = (
                    "同一工具连续 3 次以不同参数返回了完全相同的结果。"
                    "请检查分页参数、游标或读取范围是否已经到达边界。"
                )
            elif loop_signal == "loop_blocked":
                run["streakWarning"] = (
                    "检测到连续重复调用序列已达阻塞阈值（6 个完整周期），当前重复路径已阻塞。"
                    "请切换到其他已授权的可执行路径，若无替代路径请汇总当前已完成范围与阻塞原因。"
                )

        settings_obj = getattr(getattr(rt, "config", None), "settings", None)
        info_gain_report: dict[str, Any] | None = None
        info_gain_action: str | None = None
        if is_v3_feature_enabled(settings_obj, "informationGain", True):
            is_passive_only = bool(batch_executed_items) and all(it.get("passive") for it in batch_executed_items)
            all_batch_failed = bool(batch_executed_items) and all(
                bool(it.get("failed")) for it in batch_executed_items if not it.get("passive")
            ) and any(not it.get("passive") for it in batch_executed_items)
            fail_sig = (
                "|".join(
                    sorted(
                        f"{it.get('toolIdentity')}:{it.get('errorCode') or 'ERR'}:{it.get('callFp') or ''}"
                        for it in batch_executed_items
                        if it.get("failed")
                    )
                )
                if all_batch_failed
                else None
            )
            info_gain_report = evaluate_batch_info_gain(
                run,
                batch_facts,
                mutated_page=mutated_page or batch_confirmed_write,
                wrote_state=wrote_state,
                confirmed_write=batch_confirmed_write,
                user_clarified=batch_user_clarified,
                is_waiting=(loop_status == "waiting"),
                is_passive_only=is_passive_only,
                page_version=batch_page_version,
                page_url=last_known_url or None,
                progress_signals=batch_progress_signals or None,
                loop_signal=loop_signal,
                batch_failed=all_batch_failed,
                failure_signature=fail_sig,
            )
            info_gain_action = info_gain_report.get("action")

        if batch_confirmed_write:
            progress_kind = "confirmed_write"
        elif loop_status == "waiting":
            progress_kind = "waiting"
        elif loop_signal in ("replan", "loop_blocked"):
            progress_kind = "stalled"
        elif isinstance(info_gain_report, dict):
            progress_kind = str(info_gain_report.get("progress") or info_gain_report.get("progressKind") or "unknown")
        else:
            progress_kind = "unknown"

        # Update V3 latency milestones (Section 5.4 / 9) without imposing forced write rounds.
        v3_m = ensure_v3_metrics(run)
        elapsed_ms_now = ledger.active_ms() if hasattr(ledger, "active_ms") else None
        if elapsed_ms_now is not None:
            has_useful_obs = progress_kind in {"advanced", "unknown"} and bool(
                isinstance(info_gain_report, dict) and info_gain_report.get("observationChanged")
            )
            if (progress_kind == "advanced" or has_useful_obs) and v3_m.get("timeToFirstUsefulEvidenceMs") is None:
                v3_m["timeToFirstUsefulEvidenceMs"] = elapsed_ms_now
            if (batch_confirmed_write or wrote_state) and v3_m.get("timeToFirstMutationMs") is None:
                v3_m["timeToFirstMutationMs"] = elapsed_ms_now
            if (batch_confirmed_write or (progress_kind == "advanced" and not last_failed)) and v3_m.get("timeToFirstVerifiedProgressMs") is None:
                v3_m["timeToFirstVerifiedProgressMs"] = elapsed_ms_now

        run.pop("undispatchedCallIds", None)
        return ToolBatchResult(
            mutated_page=mutated_page,
            last_failed=last_failed,
            last_error=last_error,
            policy_blocked=policy_blocked,
            circuit_broken=circuit_broken,
            stop_tool_hit=stop_tool_hit,
            last_known_url=last_known_url,
            last_action_sig=last_action_sig,
            same_action_streak=same_action_streak,
            wrote_state=wrote_state,
            progress_kind=progress_kind,
            uncertain_side_effect=batch_uncertain_side_effect,
            loop_signal=loop_signal,
            blocked_signature=blocked_signature,
            batch_tool_identities=tuple(dict.fromkeys(batch_tool_identities)),
            info_gain_report=info_gain_report,
            info_gain_action=info_gain_action,
        )
