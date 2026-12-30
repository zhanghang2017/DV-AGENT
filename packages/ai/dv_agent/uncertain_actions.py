"""Per-action verification and duplicate-submission guard for uncertain write actions."""
from __future__ import annotations

import copy
import json
import os
import re
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .browser_state import browser_url_key

GENERIC_LOCATOR_FIELDS: tuple[str, ...] = ("id", "url", "path", "file")
_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|auth|cookie|session|credential|private[_-]?key|sig|signature)",
    re.IGNORECASE,
)
_WINDOWS_ABS_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_POSIX_ABS_PATH_RE = re.compile(r"^/(?:Users|home|var|tmp|etc|opt|mnt|Volumes|root|srv)/")


def _sanitize_url_for_locator(raw: str) -> str:
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw[:48]
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return raw
    host = parts.hostname
    if parts.port:
        host = f"{host}:{parts.port}"
    safe_query = [
        (k, "[REDACTED]" if _SENSITIVE_KEY_RE.search(k) else v[:32])
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
    ]
    return urlunsplit((parts.scheme, host, parts.path, urlencode(safe_query), ""))


def _sanitize_path_for_locator(raw: str) -> str:
    normalized = raw.replace("\\", "/")
    if _WINDOWS_ABS_PATH_RE.match(raw) or _POSIX_ABS_PATH_RE.match(normalized):
        parts = [p for p in normalized.split("/") if p]
        if len(parts) >= 2:
            return f".../{parts[-2]}/{parts[-1]}"
        return f".../{parts[-1]}" if parts else "..."
    return raw


def _sanitize_locator_scalar(key: str, value: Any, *, max_len: int = 48) -> str | None:
    if _SENSITIVE_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)[:max_len]
    if isinstance(value, str):
        clean = value.strip().replace("\n", " ").replace("\r", " ")
        if not clean:
            return None
        if clean.startswith(("http://", "https://")):
            clean = _sanitize_url_for_locator(clean)
        elif key.lower() in {"path", "file", "filepath", "outputpath", "destination", "source"} or _WINDOWS_ABS_PATH_RE.match(clean) or _POSIX_ABS_PATH_RE.match(clean):
            clean = _sanitize_path_for_locator(clean)
        return (clean[: max_len - 3] + "...") if len(clean) > max_len else clean
    return None


def build_locator_summary(
    args: Any,
    locator_fields: tuple[str, ...] | list[str] | None = None,
    *,
    max_fields: int = 4,
    max_array_items: int = 3,
    max_total_chars: int = 180,
) -> dict[str, Any]:
    """Build a sanitized, bounded locator summary snapshot for compaction and recovery."""
    if not isinstance(args, dict):
        return {}
    fields = tuple(f for f in (locator_fields or ()) if isinstance(f, str) and f.strip()) or GENERIC_LOCATOR_FIELDS
    summary: dict[str, Any] = {}
    used_chars = 0
    for key in fields:
        if len(summary) >= max_fields:
            break
        if key not in args:
            continue
        raw = args.get(key)
        entry: Any = None
        if isinstance(raw, list):
            items: list[str] = []
            for item in raw[:max_array_items]:
                s = _sanitize_locator_scalar(key, item, max_len=32)
                if s is not None:
                    items.append(s)
            if items:
                if len(raw) > len(items):
                    items.append(f"+{len(raw) - len(items)}")
                entry = items
        elif isinstance(raw, dict):
            # Never serialize arbitrary nested blobs; extract up to 2 generic scalar identifiers if present.
            nested: dict[str, str] = {}
            for nk in GENERIC_LOCATOR_FIELDS:
                if nk in raw:
                    s = _sanitize_locator_scalar(nk, raw[nk], max_len=32)
                    if s is not None:
                        nested[nk] = s
                if len(nested) >= 2:
                    break
            if nested:
                entry = nested
        else:
            entry = _sanitize_locator_scalar(key, raw, max_len=48)
        if entry is None:
            continue
        encoded_len = len(key) + len(json.dumps(entry, ensure_ascii=False)) + 2
        if used_chars + encoded_len > max_total_chars:
            if not summary:
                text = str(entry)[: max(16, max_total_chars - len(key) - 4)]
                summary[key] = text
            break
        summary[key] = entry
        used_chars += encoded_len
    return summary


def is_valid_locator_summary(value: Any) -> bool:
    if not isinstance(value, dict) or not value or len(value) > 8:
        return False
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip() or len(k) > 64:
            return False
        if isinstance(v, str):
            if len(v) > 200:
                return False
        elif isinstance(v, list):
            if len(v) > 8 or not all(isinstance(x, str) and len(x) <= 80 for x in v):
                return False
        elif isinstance(v, dict):
            if len(v) > 4 or not all(isinstance(sk, str) and isinstance(sv, str) and len(sv) <= 80 for sk, sv in v.items()):
                return False
        else:
            return False
    return True


def format_locator_summary(summary: dict[str, Any] | None, *, max_parts: int = 3) -> str:
    if not isinstance(summary, dict) or not summary:
        return ""
    parts: list[str] = []
    for k, v in summary.items():
        if isinstance(v, list):
            parts.append(f"{k}=[{','.join(str(x) for x in v)}]")
        elif isinstance(v, dict):
            inner = ",".join(f"{sk}={sv}" for sk, sv in v.items())
            parts.append(f"{k}={{{inner}}}")
        else:
            parts.append(f"{k}={v}")
        if len(parts) >= max_parts:
            break
    return ", ".join(parts)

MAX_CONTEXT_UNCERTAIN_SUMMARY = 5
NON_EVIDENCE_READONLY_TOOLS = {
    "task_state_read",
    "tool_result_read",
    "skill_read",
    "parallel_tasks", "explore",
    "uncertain_action_resolve",
}
BROWSER_EVIDENCE_TOOLS = {
    # Official @playwright/mcp read/evidence tools
    "browser_snapshot",
    "browser_find",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_visual_compare",
    "browser_tabs",
    "web_fetch",
}
FILE_EVIDENCE_TOOLS = {
    "read_file",
    "read_text_file",
    "read_media_file",
    "read_multiple_files",
    "list_directory",
    "list_directory_with_sizes",
    "directory_tree",
    "search_files",
    "get_file_info",
    "artifact_read",
    "artifact_list",
    "doc_read",
}
_FILE_WRITE_TOOLS = {
    "artifact_write",
    "artifact_edit",
    "artifact_submit",
    "doc_write",
    "write_file",
    "edit_file",
    "create_directory",
    "move_file",
}


def summarize_args(args) -> str:
    """Return a bounded JSON summary of tool arguments."""
    if not isinstance(args, dict):
        return str(args or "")[:240]
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False)[:240]
    except (TypeError, ValueError):
        return str(args)[:240]


def extract_action_target(tool_name: str, args, run: dict | None, *, last_known_url: str = "") -> dict | None:
    """Extract a structured target descriptor from execution-layer inputs."""
    arg_dict = args if isinstance(args, dict) else {}
    run_dict = run if isinstance(run, dict) else {}
    if tool_name.startswith("browser_"):
        url = str(arg_dict.get("url") or last_known_url or run_dict.get("tabUrl") or "")
        page_key = browser_url_key(url) if url else ""
        tab_id = str(arg_dict.get("tabId") or run_dict.get("tabId") or "")
        selector = str(arg_dict.get("selector") or "")
        if page_key or tab_id:
            return {
                "kind": "browser",
                "pageKey": page_key,
                "tabId": tab_id,
                "selector": selector[:120],
                "url": url[:300],
            }
        return None
    if tool_name in _FILE_WRITE_TOOLS or arg_dict.get("outputPath"):
        path = str(
            arg_dict.get("outputPath")
            or arg_dict.get("path")
            or arg_dict.get("name")
            or arg_dict.get("destination")
            or arg_dict.get("source")
            or ""
        )
        if path:
            return {"kind": "file", "path": path[:300]}
        return None
    return None


def action_fingerprint(profile_id: str, tool_name: str, args, *, source: str = "builtin") -> str:
    """Compute a deterministic fingerprint for duplicate-submission protection."""
    payload = {
        "profileId": str(profile_id or ""),
        "source": str(source or "builtin"),
        "tool": str(tool_name or ""),
        "args": args if isinstance(args, dict) else {},
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def build_uncertain_record(
    call_id: str,
    run: dict,
    tool_name: str,
    args,
    *,
    source: str = "builtin",
    classification: str = "side_effect",
    last_known_url: str = "",
    locator_fields: tuple[str, ...] | list[str] | None = None,
    locator_summary: dict[str, Any] | None = None,
) -> dict:
    """Build execution-layer metadata for an uncertain write/unknown operation."""
    profile_id = str(run.get("profileId") or "")
    snapshot = (
        copy.deepcopy(locator_summary)
        if is_valid_locator_summary(locator_summary)
        else build_locator_summary(args, locator_fields)
    )
    return {
        "id": call_id,
        "runId": str(run.get("runId") or ""),
        "profileId": profile_id,
        "name": tool_name,
        "source": source,
        "classification": classification,
        "argSummary": summarize_args(args),
        **({"locatorSummary": snapshot} if snapshot else {}),
        "target": extract_action_target(tool_name, args, run, last_known_url=last_known_url),
        "fingerprint": action_fingerprint(profile_id, tool_name, args, source=source),
        "status": "unknown",
        "effectCertainty": "unknown",
        "detail": "",
    }


def normalize_loaded_record(raw: dict) -> dict:
    """Normalize persisted or legacy uncertain action records without guessing missing targets."""
    item = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    target = item.get("target")
    has_target = isinstance(target, dict) and bool(target.get("kind"))
    has_fingerprint = isinstance(item.get("fingerprint"), str) and bool(item.get("fingerprint"))
    item.setdefault("id", "")
    item.setdefault("runId", "")
    item.setdefault("profileId", "")
    item.setdefault("name", "")
    item.setdefault("source", "")
    item.setdefault("argSummary", "")
    item.setdefault("detail", "")
    item.setdefault("status", "unknown")
    if "locatorSummary" in item and not is_valid_locator_summary(item.get("locatorSummary")):
        item.pop("locatorSummary", None)
    item["effectCertainty"] = "unknown"
    if not has_target or not has_fingerprint:
        item["legacy"] = True
    return item


def merge_resume_uncertain_actions(run: dict) -> None:
    """Initialize and merge unresolved/resolved uncertain actions on run start/resume."""
    prev = run.get("previousTaskState") or {}
    if not isinstance(prev, dict):
        prev = {}

    resolved = run.setdefault("resolvedUncertainActions", {})
    prev_resolved = prev.get("resolvedUncertainActions")
    if isinstance(prev_resolved, dict):
        for action_id, info in prev_resolved.items():
            if isinstance(action_id, str) and action_id and action_id not in resolved:
                resolved[action_id] = copy.deepcopy(info)

    applied_fps = run.setdefault("appliedActionFingerprints", [])
    seen_fps = {fp for fp in applied_fps if isinstance(fp, str) and fp}
    for fp in prev.get("appliedActionFingerprints") or []:
        if isinstance(fp, str) and fp and fp not in seen_fps:
            applied_fps.append(fp)
            seen_fps.add(fp)

    run.setdefault("reauthorizedFingerprints", [])

    if "unresolvedUncertainActions" not in run:
        raw_list = prev.get("uncertainActions") or []
        merged: list[dict] = []
        seen_ids: set[str] = set()
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            item = normalize_loaded_record(raw)
            action_id = str(item.get("id") or "")
            if not action_id or action_id in resolved or action_id in seen_ids:
                continue
            seen_ids.add(action_id)
            merged.append(item)
        run["unresolvedUncertainActions"] = merged
    else:
        existing = run.get("unresolvedUncertainActions") or []
        run["unresolvedUncertainActions"] = [
            normalize_loaded_record(item)
            for item in existing
            if isinstance(item, dict) and str(item.get("id") or "") not in resolved
        ]


def record_uncertain_outcome(
    run: dict,
    trace: dict,
    *,
    status: str,
    effect_certainty: str,
    detail: str = "",
) -> None:
    """Update trace and run state with the outcome's effect certainty."""
    trace["effectCertainty"] = effect_certainty
    if effect_certainty == "unknown":
        trace["resultState"] = "unknown"
        rec = trace.get("uncertainRecord")
        if isinstance(rec, dict) and rec.get("id"):
            entry = copy.deepcopy(rec)
            entry["status"] = status
            entry["effectCertainty"] = "unknown"
            if detail:
                entry["detail"] = detail[:400]
            trace["uncertainRecord"] = entry
            resolved = run.get("resolvedUncertainActions") or {}
            action_id = str(entry["id"])
            if action_id not in resolved:
                unresolved = run.setdefault("unresolvedUncertainActions", [])
                for idx, existing in enumerate(unresolved):
                    if isinstance(existing, dict) and existing.get("id") == action_id:
                        unresolved[idx] = entry
                        break
                else:
                    unresolved.append(entry)
    else:
        trace.pop("uncertainRecord", None)


def find_candidate_evidence_calls(
    action: dict,
    traces: list | None,
    run: dict,
    registry,
    *,
    last_known_url: str = "",
) -> list[str]:
    """Return matching readonly evidence call IDs from the current run."""
    if not isinstance(traces, list) or registry is None:
        return []
    candidates: list[str] = []
    for trace in traces:
        if not isinstance(trace, dict):
            continue
        call_id = str(trace.get("id") or "").strip()
        if not call_id:
            continue
        ok, _ = verify_evidence_for_action(action, trace, run, registry, last_known_url=last_known_url)
        if ok:
            candidates.append(call_id)
    return candidates[-5:]


def context_summary_for_model(
    run: dict,
    *,
    traces: list | None = None,
    registry=None,
    last_known_url: str = "",
) -> dict | None:
    """Return a bounded summary of unresolved uncertain actions for prompt injection."""
    items = run.get("unresolvedUncertainActions") or []
    if not items:
        return None
    declined = set(run.get("_declinedUncertainConfirmations") or [])
    shown = []
    for item in items[:MAX_CONTEXT_UNCERTAIN_SUMMARY]:
        action_id = str(item.get("id") or "")
        entry = {
            "id": item.get("id"),
            "runId": item.get("runId") or "",
            "name": item.get("name"),
            "source": item.get("source") or "",
            "target": item.get("target"),
            "status": item.get("status"),
            "detail": str(item.get("detail") or "")[:200],
            "legacy": bool(item.get("legacy")),
        }
        candidates = find_candidate_evidence_calls(item, traces, run, registry, last_known_url=last_known_url)
        if candidates:
            entry["candidateEvidenceIds"] = candidates
        if action_id and action_id in declined:
            entry["confirmationDeclined"] = True
        shown.append(entry)
    return {
        "totalCount": len(items),
        "truncatedCount": max(0, len(items) - len(shown)),
        "items": shown,
    }


def _extract_evidence_page_key(evidence_trace: dict, last_known_url: str = "") -> str:
    for candidate in (
        evidence_trace.get("observedUrl"),
        evidence_trace.get("targetUrl"),
        (evidence_trace.get("arguments") or {}).get("url") if isinstance(evidence_trace.get("arguments"), dict) else None,
        last_known_url,
    ):
        if isinstance(candidate, str) and candidate.strip():
            key = browser_url_key(candidate)
            if key:
                return key
    return ""


def _extract_evidence_path(evidence_trace: dict) -> str:
    args = evidence_trace.get("arguments")
    if not isinstance(args, dict):
        return ""
    return str(args.get("path") or args.get("name") or "")


def verify_evidence_for_action(
    action: dict,
    evidence_trace: dict | None,
    run: dict,
    registry,
    *,
    last_known_url: str = "",
) -> tuple[bool, str]:
    """Verify whether a readonly evidence trace can deterministically resolve an uncertain action."""
    if action.get("legacy") or not isinstance(action.get("target"), dict) or not action.get("fingerprint"):
        return False, "历史记录缺少目标或指纹信息，无法自动核实，请发起人工确认"

    action_profile = str(action.get("profileId") or "")
    current_profile = str(run.get("profileId") or "")
    if action_profile and current_profile != action_profile:
        return False, "当前身份（profileId）与原操作不一致，禁止自动解除"

    if not isinstance(evidence_trace, dict):
        return False, "未找到对应的证据工具调用记录"
    if evidence_trace.get("runId") != run.get("runId"):
        return False, "证据必须来自本次恢复后的当前运行，不能使用旧运行记录"
    if evidence_trace.get("invocationStatus") != "succeeded":
        return False, "证据调用未成功完成，不能用于解除未知操作"

    ev_name = str(evidence_trace.get("name") or "")
    if registry.classifications.get(ev_name) != "readonly" or ev_name in NON_EVIDENCE_READONLY_TOOLS:
        return False, f"工具 {ev_name} 不是有效的领域核查只读证据"

    target = action["target"]
    kind = target.get("kind")
    if kind == "browser":
        if ev_name not in BROWSER_EVIDENCE_TOOLS:
            return False, f"工具 {ev_name} 无法核实网页操作"
        expected_page = str(target.get("pageKey") or "")
        observed_page = _extract_evidence_page_key(evidence_trace, last_known_url=last_known_url)
        if expected_page and observed_page != expected_page:
            return False, "证据页面与待核实网页操作的目标页面不一致"
        return True, ""

    if kind == "file":
        if ev_name not in FILE_EVIDENCE_TOOLS:
            return False, f"工具 {ev_name} 无法核实文件操作"
        expected_path = str(target.get("path") or "").replace("\\", "/").strip()
        observed_path = _extract_evidence_path(evidence_trace).replace("\\", "/").strip()
        if not expected_path:
            return False, "待核实文件操作缺少路径信息，请发起人工确认"
        if observed_path == expected_path:
            return True, ""
        if ev_name in {"list_directory", "list_directory_with_sizes", "directory_tree"} and observed_path:
            prefix = expected_path.rsplit("/", 1)[0] if "/" in expected_path else ""
            if observed_path == prefix or expected_path.startswith(observed_path.rstrip("/") + "/"):
                return True, ""
        return False, "证据文件路径与待核实操作目标不一致"

    return False, f"操作类型 {kind or 'unknown'} 缺少可靠的自动核实适配器，请发起人工确认"
