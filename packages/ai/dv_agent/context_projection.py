"""Context projection: LRU working-set eviction, traceable summary segments, and candidate validation."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .compact import (
    MIN_CLEARABLE_TOOL_CHARS,
    _extract_result_ref,
    _mask_tool_observation,
    _unwrap_json_payload,
    estimate_request_tokens,
    estimate_text_tokens,
)
from .errors import AppError
from .interaction_units import InteractionUnit, parse_interaction_units

TRUST_RANK = {
    "unverified_external": 0,
    "host_generated": 1,
    "user_provided": 2,
}


def lowest_trust_level(levels: list[str] | tuple[str, ...]) -> str:
    """Never elevate trust when mixing sources; unknown/mixed defaults to unverified_external."""
    if not levels:
        return "unverified_external"
    return min(levels, key=lambda lvl: TRUST_RANK.get(lvl, 0))


def compute_history_digest(messages: list[dict[str, Any]], upto: int | None = None) -> str:
    """Compute a deterministic content digest over messages[:upto] for CAS checkpointing."""
    target = messages if upto is None else messages[:upto]
    raw = json.dumps(target, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def extract_tool_resource_info(raw: str) -> dict[str, Any]:
    """Extract persisted resource metadata (resourceId, version, resultRef, persistFailed, trustLevel)."""
    data = _unwrap_json_payload(raw)
    info: dict[str, Any] = {
        "resourceId": "",
        "version": 0,
        "resultRef": "",
        "persistFailed": False,
        "trustLevel": "unverified_external",
    }
    if not isinstance(data, dict):
        return info
    if data.get("persistFailed") is True:
        info["persistFailed"] = True
    ref = data.get("resultRef") or data.get("ref")
    if isinstance(ref, str) and ref:
        info["resultRef"] = ref
    res = data.get("resource")
    if isinstance(res, dict):
        if isinstance(res.get("resourceId"), str):
            info["resourceId"] = res["resourceId"]
        if isinstance(res.get("version"), int):
            info["version"] = res["version"]
        if isinstance(res.get("trustLevel"), str):
            info["trustLevel"] = res["trustLevel"]
    return info


def is_reliably_rereadable(raw: str) -> bool:
    """Return True only if the tool body has a persisted, locatable reference and did not fail saving."""
    if not isinstance(raw, str) or len(raw) <= MIN_CLEARABLE_TOOL_CHARS:
        return False
    if raw.startswith("[工具结果已清除]"):
        return False
    info = extract_tool_resource_info(raw)
    if info["persistFailed"]:
        return False
    return bool(info["resourceId"] or info["resultRef"])


def replay_evicted_tool_bodies(
    messages: list[dict[str, Any]],
    evicted_items: list[dict[str, Any]] | None = None,
    *,
    raw_upto: int = 0,
) -> tuple[list[dict[str, Any]], set[int]]:
    """Idempotently replay previously committed tool-body evictions onto history."""
    evicted_call_ids = {
        str(item.get("callId") or "")
        for item in (evicted_items or [])
        if isinstance(item, dict) and item.get("callId")
    }
    if not evicted_call_ids and raw_upto <= 0:
        return messages, set()

    call_names: dict[str, str] = {}
    call_args: dict[str, dict[str, Any]] = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                fn = tc.get("function") or {}
                call_names[tc["id"]] = fn.get("name") or "tool"
                try:
                    parsed = json.loads(fn.get("arguments") or "{}")
                    if isinstance(parsed, dict):
                        call_args[tc["id"]] = parsed
                except (ValueError, TypeError):
                    pass

    result = copy.deepcopy(messages)
    replayed_indices: set[int] = set()
    for idx, msg in enumerate(result):
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        cid = str(msg.get("tool_call_id") or "")
        should_replay = (cid and cid in evicted_call_ids) or (raw_upto > 0 and idx < raw_upto)
        if not should_replay:
            continue
        if msg["content"].startswith("[工具结果已清除]"):
            replayed_indices.add(idx)
            continue
        if not is_reliably_rereadable(msg["content"]):
            continue
        tname = call_names.get(cid, "tool")
        targs = call_args.get(cid)
        msg["content"] = _mask_tool_observation(msg["content"], tname, targs)
        replayed_indices.add(idx)
    return result, replayed_indices


def evict_tool_bodies_lru(
    messages: list[dict[str, Any]],
    *,
    budget: dict[str, Any],
    current_tokens: int,
    usage_records: dict[str, dict[str, Any]] | None = None,
    protected_refs: set[str] | None = None,
    excluded_tools: set[str] | None = None,
    already_evicted_indices: set[int] | None = None,
    stop_at_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, bool]:
    """Evict reliably rereadable tool bodies by (lastUsedAt ASC, sizeBytes DESC) until target_tokens."""
    units = parse_interaction_units(messages)
    frontier_indices: set[int] = set()
    for u in units:
        if u.is_frontier:
            frontier_indices.update(range(u.start, u.end))

    call_names: dict[str, str] = {}
    call_args: dict[str, dict[str, Any]] = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                fn = tc.get("function") or {}
                call_names[tc["id"]] = fn.get("name") or "tool"
                try:
                    parsed = json.loads(fn.get("arguments") or "{}")
                    if isinstance(parsed, dict):
                        call_args[tc["id"]] = parsed
                except (ValueError, TypeError):
                    pass

    usage = usage_records or {}
    protected = protected_refs or set()
    excluded = excluded_tools or set()
    already = already_evicted_indices or set()

    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    for idx, msg in enumerate(messages):
        if idx in frontier_indices or idx in already:
            continue
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        cid = msg.get("tool_call_id", "")
        tname = call_names.get(cid, "tool")
        if tname in excluded:
            continue
        raw = msg["content"]
        if not is_reliably_rereadable(raw):
            continue
        info = extract_tool_resource_info(raw)
        ref_key = (
            f"{info['resourceId']}:{info['version']}"
            if info["resourceId"]
            else info["resultRef"]
        )
        if ref_key in protected or info["resultRef"] in protected or info["resourceId"] in protected:
            continue
        rec = usage.get(ref_key) or usage.get(info["resultRef"]) or usage.get(info["resourceId"]) or {}
        last_used = int(rec.get("lastUsedAt") or 0)
        size_bytes = int(rec.get("sizeBytes") or len(raw.encode("utf-8", errors="replace")))
        candidates.append((last_used, -size_bytes, idx, info))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    target_tokens = (
        int(stop_at_tokens)
        if stop_at_tokens is not None
        else int(budget.get("target_tokens") or int(budget.get("input_budget", 0) * 0.60))
    )

    result = copy.deepcopy(messages)
    evicted: list[dict[str, Any]] = []
    freed_tokens = 0
    tokens_now = current_tokens

    for last_used, neg_size, idx, info in candidates:
        if tokens_now <= target_tokens:
            break
        raw = result[idx]["content"]
        cid = result[idx].get("tool_call_id", "")
        tname = call_names.get(cid, "tool")
        targs = call_args.get(cid)
        masked = _mask_tool_observation(raw, tname, targs)
        saved = max(0, estimate_text_tokens(raw) - estimate_text_tokens(masked))
        if saved <= 0:
            continue
        result[idx]["content"] = masked
        freed_tokens += saved
        tokens_now = max(0, tokens_now - saved)
        evicted.append({
            "messageIndex": idx,
            "callId": cid,
            "tool": tname,
            "resourceId": info["resourceId"],
            "version": info["version"],
            "resultRef": info["resultRef"],
            "trustLevel": info["trustLevel"],
            "lastUsedAt": last_used,
            "sizeBytes": -neg_size,
            "savedTokens": saved,
        })

    return result, evicted, freed_tokens, bool(evicted)


@dataclass
class ValidationResult:
    valid: bool
    reason: str = ""
    tokens: int = 0


def validate_candidate_projection(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    budget: dict[str, Any] | None = None,
    original_tokens: int | None = None,
    require_reduction: bool = False,
    evicted_items: list[dict[str, Any]] | None = None,
    resource_states: dict[str, str] | None = None,
    required_resource_ids: set[str] | None = None,
) -> ValidationResult:
    """Validate candidate projection before committing a compaction checkpoint."""
    try:
        parse_interaction_units(messages)
    except AppError as exc:
        return ValidationResult(valid=False, reason=str(exc))

    states = resource_states or {}
    for item in evicted_items or []:
        rid = str(item.get("resourceId") or "")
        ver = int(item.get("version") or 0)
        rref = str(item.get("resultRef") or "")
        if not ((rid and ver > 0) or rref):
            return ValidationResult(valid=False, reason="被淘汰正文缺少确定版本的持久化引用")
        if rid and rid in states and states[rid] != "ready":
            return ValidationResult(valid=False, reason=f"被淘汰资源 {rid} 状态不可读 ({states[rid]})")

    for req_id in required_resource_ids or set():
        st = states.get(req_id)
        if st in ("deleted", "access_revoked", "source_unavailable"):
            return ValidationResult(valid=False, reason=f"当前执行必需资源 {req_id} 不可用 ({st})")

    tokens = estimate_request_tokens(messages, tools)
    if require_reduction and original_tokens is not None and tokens >= original_tokens:
        return ValidationResult(valid=False, reason="压缩未实际减少上下文占用", tokens=tokens)
    if budget is not None:
        input_budget = int(budget.get("input_budget") or budget.get("usable_limit") or 0)
        if input_budget > 0 and tokens > input_budget:
            return ValidationResult(
                valid=False,
                reason=f"完整请求 ({tokens} tokens) 超出输入预算 ({input_budget} tokens)",
                tokens=tokens,
            )
    return ValidationResult(valid=True, tokens=tokens)
