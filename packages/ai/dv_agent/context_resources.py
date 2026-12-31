"""Task-critical ContextResource lifecycle, ResourceAccess caching, and compaction feedback."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from .capability_contracts import ensure_v3_metrics, render_active_contracts_summary

VALID_RESOURCE_ROLES = frozenset({"source", "constraint", "reference", "observation", "evidence"})
VALID_IMPORTANCE = frozenset({"critical", "active", "normal"})

DEFAULT_ACTIVE_RESOURCE_BUDGET_RATIO = 0.20
DEFAULT_RECENT_PROTECT_BUDGET_RATIO = 0.15
DEFAULT_RESIDENT_INDEX_MAX_TOKENS = 4000
DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS = 512

_PLACEHOLDER_SUMMARY_RE = re.compile(
    r"^(?:"
    r"read_full_result|"
    r"已(?:隔离)?探索(?:\s*\S+){0,2}|"
    r"[\w./:\\-]+\.(?:md|txt|json|yaml|yml|py|ts|js|tsx|jsx|html|css|csv|xml)|"
    r"\{\s*\}|\[\s*\]|null|none|n/a|\.\.\.|…"
    r")$",
    re.IGNORECASE,
)


def is_valid_resource_summary(summary: Any) -> bool:
    """Return True only when summary contains a substantive non-placeholder conclusion."""
    if not isinstance(summary, str):
        return False
    text = summary.strip()
    if not text:
        return False
    if _PLACEHOLDER_SUMMARY_RE.match(text):
        return False
    if text.lower() in {"read_full_result", "empty", "no_findings", "none", "null", "{}", "[]"}:
        return False
    return True


def _approx_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 3)


def _trim_to_token_cap(text: str, max_tokens: int = DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS) -> str:
    if not text:
        return ""
    if _approx_tokens(text) <= max_tokens:
        return text
    char_cap = max(64, max_tokens * 3 - 12)
    return text[:char_cap].rstrip() + "…"


def register_context_resource(
    run: dict,
    *,
    ref: str,
    role: str = "observation",
    importance: str = "normal",
    version: str | None = None,
    related_requirement_ids: list[str] | None = None,
    last_accessed_round: int = 0,
    summary: str = "",
    source_call_id: str = "",
    has_summary: bool = False,
    source: str = "runtime",
) -> dict[str, Any]:
    """Register or update a ContextResource entry on run['contextResources']."""
    clean_ref = str(ref or "").strip()
    if not clean_ref:
        return {}
    norm_role = role if role in VALID_RESOURCE_ROLES else "observation"
    norm_imp = importance if importance in VALID_IMPORTANCE else "normal"
    if norm_role in ("source", "constraint") and norm_imp == "normal":
        norm_imp = "critical"

    resources = run.setdefault("contextResources", [])
    if not isinstance(resources, list):
        resources = []
        run["contextResources"] = resources

    existing = next((r for r in resources if isinstance(r, dict) and r.get("ref") == clean_ref), None)
    clean_summary = _trim_to_token_cap(str(summary or "").strip(), DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS)
    valid_summary = is_valid_resource_summary(clean_summary)
    clean_reqs = [str(x).strip() for x in (related_requirement_ids or []) if isinstance(x, str) and x.strip()]

    if existing is not None:
        # Never downgrade critical importance to normal automatically.
        imp_rank = {"normal": 0, "active": 1, "critical": 2}
        if imp_rank[norm_imp] >= imp_rank.get(str(existing.get("importance") or "normal"), 0):
            existing["importance"] = norm_imp
        if norm_role in ("source", "constraint") or existing.get("role") not in ("source", "constraint"):
            existing["role"] = norm_role
        if version is not None and str(version).strip():
            prev_ver = existing.get("version")
            if prev_ver and prev_ver != str(version).strip():
                existing["prevVersion"] = prev_ver
            existing["version"] = str(version).strip()
        if clean_reqs:
            merged_reqs = list(dict.fromkeys([*(existing.get("relatedRequirementIds") or []), *clean_reqs]))
            existing["relatedRequirementIds"] = merged_reqs
        if last_accessed_round > int(existing.get("lastAccessedRound") or 0):
            existing["lastAccessedRound"] = int(last_accessed_round)
        if valid_summary:
            existing["summary"] = clean_summary
        elif clean_summary and not existing.get("summary"):
            existing["summary"] = clean_summary
        if source_call_id:
            existing["sourceCallId"] = str(source_call_id)
        if source == "runtime" or not existing.get("source"):
            existing["source"] = source
        if has_summary:
            existing["hasSummary"] = valid_summary or is_valid_resource_summary(existing.get("summary"))
        existing["superseded"] = False
        return existing

    entry: dict[str, Any] = {
        "ref": clean_ref,
        "role": norm_role,
        "importance": norm_imp,
        "lastAccessedRound": int(last_accessed_round or 0),
        "rereadWeight": 0,
        "superseded": False,
        "hasSummary": bool(has_summary and valid_summary),
        "source": source,
    }
    if version is not None and str(version).strip():
        entry["version"] = str(version).strip()
    if clean_reqs:
        entry["relatedRequirementIds"] = clean_reqs
    if clean_summary:
        entry["summary"] = clean_summary
    if source_call_id:
        entry["sourceCallId"] = str(source_call_id)
    resources.append(entry)
    if len(resources) > 120:
        # Evict lowest-priority non-critical oldest entries first.
        non_critical = [r for r in resources if r.get("importance") != "critical"]
        critical = [r for r in resources if r.get("importance") == "critical"]
        non_critical.sort(key=lambda r: int(r.get("lastAccessedRound") or 0))
        keep_nc = non_critical[-(max(20, 120 - len(critical))):]
        run["contextResources"] = [*critical, *keep_nc]
    return entry


def mark_resource_superseded(run: dict, ref: str, *, new_version: str | None = None) -> bool:
    """Mark an older ContextResource as superseded so compaction can fold it first."""
    resources = run.get("contextResources")
    if not isinstance(resources, list):
        return False
    for r in resources:
        if isinstance(r, dict) and r.get("ref") == ref:
            if new_version is None or r.get("version") != new_version:
                r["superseded"] = True
                return True
    return False


def mark_resource_summarized(run: dict, ref: str, summary: str = "") -> bool:
    """Mark a reference resource as covered by a reliable summary."""
    resources = run.get("contextResources")
    if not isinstance(resources, list):
        return False
    clean = _trim_to_token_cap(str(summary or "").strip(), DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS)
    for r in resources:
        if isinstance(r, dict) and r.get("ref") == ref:
            candidate = clean if clean else str(r.get("summary") or "").strip()
            if not is_valid_resource_summary(candidate):
                r["hasSummary"] = False
                return False
            r["hasSummary"] = True
            if clean:
                r["summary"] = clean
            return True
    return False


def compute_resource_fold_tier(
    resource: dict[str, Any] | None,
    *,
    is_dup: bool = False,
    is_ack: bool = False,
    is_recent: bool = False,
    is_ref: bool = False,
    completed_phase: bool = False,
) -> int:
    """Map a tool result / ContextResource to the unified 7-tier fold priority (1 folds first, 7 folds last).

    1. Duplicate results and superseded/stale versions
    2. References already covered by reliable summaries (or stale snapshots/acks)
    3. Observations from completed phases
    4. Large tool outputs with no active dependencies
    5. Normal historical observations / references
    6. Active working set (active importance, recently re-accessed, or high reread weight)
    7. Core inputs & constraints (source / constraint / critical)
    """
    if is_dup or (isinstance(resource, dict) and resource.get("superseded") is True):
        return 1
    if is_ack:
        return 2
    if isinstance(resource, dict):
        role = str(resource.get("role") or "observation")
        importance = str(resource.get("importance") or "normal")
        reread_weight = int(resource.get("rereadWeight") or 0)
        if role in ("source", "constraint") or importance == "critical":
            return 7
        if is_ref and resource.get("hasSummary") is True and reread_weight == 0:
            return 2
        if importance == "active" or reread_weight > 0 or is_recent:
            return 6
        if completed_phase:
            return 3
        if is_ref:
            return 5
        return 4
    if completed_phase:
        return 3
    if is_recent:
        return 6
    if is_ref:
        return 5
    return 4


def touch_resource_access(
    run: dict,
    *,
    ref: str,
    version: str = "",
    range_pair: tuple[int, int] | None = None,
    query: str | None = None,
    round_idx: int = 0,
    total_chars: int | None = None,
    summary: str = "",
) -> dict[str, Any]:
    """Update ResourceAccess tracking with automatic invalidation on version change.

    Returns dict with keys: record, versionChanged, rangeAlreadyRead, queryAlreadyRun, uncoveredRanges.
    """
    clean_ref = str(ref or "").strip()
    if not clean_ref:
        return {"record": None, "versionChanged": False, "rangeAlreadyRead": False, "queryAlreadyRun": False, "uncoveredRanges": []}
    access_map = run.setdefault("resourceAccess", {})
    if not isinstance(access_map, dict):
        access_map = {}
        run["resourceAccess"] = access_map

    rec = access_map.get(clean_ref)
    version_changed = False
    if not isinstance(rec, dict):
        rec = {
            "ref": clean_ref,
            "version": str(version or ""),
            "ranges": [],
            "queries": [],
            "lastAccessedRound": int(round_idx or 0),
            "readCount": 0,
        }
        access_map[clean_ref] = rec
    elif version and rec.get("version") and rec["version"] != version:
        # Automatic invalidation when resource version changes.
        version_changed = True
        rec["version"] = str(version)
        rec["ranges"] = []
        rec["queries"] = []
    elif version and not rec.get("version"):
        rec["version"] = str(version)

    range_already_read = False
    if range_pair is not None:
        start, end = int(range_pair[0]), int(range_pair[1])
        if end > start:
            for prev_s, prev_e in rec.get("ranges") or []:
                if prev_s <= start and end <= prev_e:
                    range_already_read = True
                    break
            if not range_already_read:
                rec["ranges"] = _merge_ranges([*(rec.get("ranges") or []), [start, end]])

    query_already_run = False
    if isinstance(query, str) and query.strip():
        q_norm = query.strip()
        if q_norm in (rec.get("queries") or []):
            query_already_run = True
        else:
            rec.setdefault("queries", []).append(q_norm)
            if len(rec["queries"]) > 24:
                rec["queries"] = rec["queries"][-24:]

    rec["lastAccessedRound"] = max(int(rec.get("lastAccessedRound") or 0), int(round_idx or 0))
    rec["readCount"] = int(rec.get("readCount") or 0) + 1
    if total_chars is not None and total_chars > 0:
        rec["totalChars"] = int(total_chars)
    if summary:
        rec["summary"] = _trim_to_token_cap(summary, DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS)

    # Also bump lastAccessedRound on matching ContextResource if present.
    for cres in run.get("contextResources") or []:
        if isinstance(cres, dict) and cres.get("ref") == clean_ref:
            cres["lastAccessedRound"] = max(int(cres.get("lastAccessedRound") or 0), int(round_idx or 0))
            if version:
                cres["version"] = str(version)

    uncovered = _compute_uncovered_ranges(rec.get("ranges") or [], int(rec.get("totalChars") or 0))
    return {
        "record": rec,
        "versionChanged": version_changed,
        "rangeAlreadyRead": range_already_read,
        "queryAlreadyRun": query_already_run,
        "uncoveredRanges": uncovered,
    }


def _merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    if not ranges:
        return []
    ordered = sorted((int(a), int(b)) for a, b in ranges if int(b) > int(a))
    if not ordered:
        return []
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for s, e in ordered[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged[-24:]


def _compute_uncovered_ranges(ranges: list[list[int]], total_chars: int) -> list[list[int]]:
    if total_chars <= 0:
        return []
    if not ranges:
        return [[0, total_chars]]
    merged = _merge_ranges(ranges)
    uncovered: list[list[int]] = []
    cursor = 0
    for s, e in merged:
        if s > cursor:
            uncovered.append([cursor, min(s, total_chars)])
        cursor = max(cursor, e)
    if cursor < total_chars:
        uncovered.append([cursor, total_chars])
    return uncovered


def record_post_compact_reread(
    run: dict,
    *,
    ref_or_call_id: str,
    round_idx: int = 0,
) -> bool:
    """Record a genuine post-compaction reread (only when the resource was actually folded by the last compaction).

    Boosts retention weight on ContextResource so subsequent compactions protect it.
    Returns True if this read was a genuine post-compact reread of a folded resource.
    """
    target = str(ref_or_call_id or "").strip()
    if not target:
        return False
    evts = run.get("compactEvents") or []
    if not evts:
        return False
    last_evt = evts[-1]
    if not isinstance(last_evt, dict):
        return False
    after_req = int(last_evt.get("afterModelRequests") or 0)
    curr_req = int((run.get("metrics") or {}).get("modelRequests") or 0)
    if not (0 <= (curr_req - after_req) <= 5):
        return False

    folded_refs = set(last_evt.get("foldedRefs") or [])
    folded_call_ids = set(last_evt.get("foldedCallIds") or [])
    # Only count as a compaction-caused reread if the resource was actually folded by this compaction
    # (or if legacy event lacked foldedRefs metadata, fall back conservatively).
    if folded_refs or folded_call_ids:
        if target not in folded_refs and target not in folded_call_ids:
            return False

    cm = run.setdefault("compactMetrics", {})
    cm["rereadsWithin5Rounds"] = int(cm.get("rereadsWithin5Rounds") or 0) + 1
    metrics = ensure_v3_metrics(run)
    metrics["postCompactRereads"] = int(metrics.get("postCompactRereads") or 0) + 1

    # Compression feedback: increase protection weight on the reread resource.
    resources = run.get("contextResources")
    matched = False
    if isinstance(resources, list):
        for cres in resources:
            if isinstance(cres, dict) and (cres.get("ref") == target or cres.get("sourceCallId") == target):
                cres["rereadWeight"] = int(cres.get("rereadWeight") or 0) + 1
                cres["lastAccessedRound"] = max(int(cres.get("lastAccessedRound") or 0), int(round_idx or 0))
                if cres["rereadWeight"] >= 2:
                    cres["importance"] = "critical"
                elif cres.get("importance") == "normal":
                    cres["importance"] = "active"
                matched = True
                break
    if not matched:
        register_context_resource(
            run,
            ref=target,
            role="observation",
            importance="active",
            last_accessed_round=round_idx,
        )
        for cres in run.get("contextResources") or []:
            if isinstance(cres, dict) and cres.get("ref") == target:
                cres["rereadWeight"] = 1
                break
    return True


def build_compact_recovery_index(
    run: dict,
    *,
    max_tokens: int = DEFAULT_RESIDENT_INDEX_MAX_TOKENS,
    max_item_tokens: int = DEFAULT_SINGLE_RESOURCE_SUMMARY_MAX_TOKENS,
) -> dict[str, Any]:
    """Build bounded (<= 4K tokens) resident recovery index for post-compaction continuity (Section 3.4)."""
    resources = [r for r in (run.get("contextResources") or []) if isinstance(r, dict) and r.get("ref")]
    # Sort critical first, then active, then highest rereadWeight, then most recent.
    imp_order = {"critical": 0, "active": 1, "normal": 2}
    resources.sort(
        key=lambda r: (
            imp_order.get(str(r.get("importance") or "normal"), 2),
            -int(r.get("rereadWeight") or 0),
            -int(r.get("lastAccessedRound") or 0),
        )
    )

    contracts_text = render_active_contracts_summary(run, max_chars=min(2400, max_tokens))
    used_tokens = _approx_tokens(contracts_text)

    decisions = [
        {
            "selected": d.get("selected"),
            **({"reason": str(d.get("reason") or "")[:160]} if d.get("reason") else {}),
            **({"limitations": d.get("limitationRefs")} if d.get("limitationRefs") else {}),
        }
        for d in (run.get("capabilityDecisions") or [])[-8:]
        if isinstance(d, dict) and d.get("selected")
    ]
    used_tokens += _approx_tokens(json.dumps(decisions, ensure_ascii=False))

    kept_resources: list[dict[str, Any]] = []
    critical_total = sum(1 for r in resources if r.get("importance") == "critical")
    critical_kept = 0
    for r in resources:
        if r.get("superseded") is True and r.get("importance") != "critical":
            continue
        item: dict[str, Any] = {
            "ref": r["ref"],
            "role": r.get("role", "observation"),
            "importance": r.get("importance", "normal"),
        }
        if r.get("version"):
            item["version"] = r["version"]
        if r.get("relatedRequirementIds"):
            item["requirements"] = r["relatedRequirementIds"][:4]
        if r.get("summary"):
            item["summary"] = _trim_to_token_cap(str(r["summary"]), max_item_tokens)
        item_tokens = _approx_tokens(json.dumps(item, ensure_ascii=False))
        if used_tokens + item_tokens > max_tokens:
            if r.get("importance") == "critical" and item.get("summary"):
                # Keep minimal recoverable pointer even under tight budget.
                minimal = {"ref": r["ref"], "role": r.get("role"), "importance": "critical"}
                if r.get("version"):
                    minimal["version"] = r["version"]
                min_tokens = _approx_tokens(json.dumps(minimal, ensure_ascii=False))
                if used_tokens + min_tokens <= max_tokens:
                    kept_resources.append(minimal)
                    used_tokens += min_tokens
                    critical_kept += 1
            continue
        kept_resources.append(item)
        used_tokens += item_tokens
        if r.get("importance") == "critical":
            critical_kept += 1

    metrics = ensure_v3_metrics(run)
    metrics["criticalResourceRetentionRate"] = (
        round(critical_kept / critical_total, 4) if critical_total > 0 else 1.0
    )

    return {
        "contracts": contracts_text,
        "decisions": decisions,
        "resources": kept_resources,
        "estimatedTokens": used_tokens,
    }


def export_context_resources_checkpoint(run: dict) -> dict[str, Any]:
    """Export bounded ContextResource, active contracts, and decisions for checkpoint persistence."""
    return {
        "contextResources": copy.deepcopy((run.get("contextResources") or [])[-80:]),
        "activeCapabilityContracts": copy.deepcopy((run.get("activeCapabilityContracts") or [])[-40:]),
        "capabilityDecisions": copy.deepcopy((run.get("capabilityDecisions") or [])[-40:]),
        "resourceAccess": copy.deepcopy(run.get("resourceAccess") or {}),
    }
