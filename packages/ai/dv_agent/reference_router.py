"""Generic predictive reference budget and runtime auto-Explore router."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import uuid
from typing import Any

from .capability_contracts import ensure_v3_metrics, is_v3_feature_enabled
from .context_resources import mark_resource_summarized, register_context_resource
from .explore import build_explore_suggestion

PER_CALL_INLINE_LIMIT = 16_000
SOFT_BUDGET_CHARS = 32_000
HARD_BUDGET_CHARS = 48_000
TARGETED_SINGLE_LIMIT = 4_000
TARGETED_GOAL_EXTRA_LIMIT = 12_000
ISOLATED_SUMMARY_CAP_CHARS = 4_000
AUTO_EXPLORE_TIMEOUT_SEC = 45.0
AUTO_EXPLORE_MAX_PER_GOAL = 2


def get_reference_budget_state(run: dict) -> dict[str, Any]:
    """Return or initialize the per-goal reference read budget tracker on run."""
    profile_id = str(run.get("profileId") or "")
    tracker = run.get("_refReadTracker")
    if not isinstance(tracker, dict) or (tracker.get("profileId") is not None and tracker.get("profileId") != profile_id):
        tracker = {"profileId": profile_id}
        run["_refReadTracker"] = tracker
    tracker.setdefault("profileId", profile_id)
    tracker.setdefault("totalChars", 0)
    tracker.setdefault("reservedChars", 0)
    tracker.setdefault("targetedExtraChars", 0)
    tracker.setdefault("autoExploreCount", 0)
    tracker.setdefault("explicitExploreCount", 0)
    tracker.setdefault("reservations", {})
    tracker.setdefault("files", {})
    tracker.setdefault("filesRead", {})
    tracker.setdefault("autoExploreCache", {})
    return tracker


def reset_reference_budget_for_new_goal(run: dict, goal_id: str | None = None) -> dict[str, Any]:
    """Explicitly reset reference budget only when a genuinely new user goal starts."""
    tracker: dict[str, Any] = {
        "goalId": goal_id or uuid.uuid4().hex[:12],
        "totalChars": 0,
        "reservedChars": 0,
        "targetedExtraChars": 0,
        "autoExploreCount": 0,
        "explicitExploreCount": 0,
        "reservations": {},
        "files": {},
        "autoExploreCache": {},
    }
    run["_refReadTracker"] = tracker
    return tracker


def is_genuine_targeted_read(args: dict[str, Any]) -> bool:
    """Distinguish real targeted reads from offset=0 / empty-query bypass attempts."""
    if not isinstance(args, dict):
        return False
    query = args.get("query")
    if isinstance(query, str) and query.strip():
        return True
    offset = args.get("offset")
    limit = args.get("limit")
    if isinstance(offset, int) and not isinstance(offset, bool) and offset > 0:
        return True
    if isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= PER_CALL_INLINE_LIMIT:
        return True
    return False


def remaining_inline_budget(run: dict, *, per_call_limit: int = PER_CALL_INLINE_LIMIT) -> tuple[int, int]:
    """Return (effective_inline_limit, total_remaining_hard_budget) accounting for in-flight reservations."""
    tracker = get_reference_budget_state(run)
    consumed = int(tracker.get("totalChars") or 0) + int(tracker.get("reservedChars") or 0)
    remaining = max(0, HARD_BUDGET_CHARS - consumed)
    return min(per_call_limit, remaining), remaining


def reserve_inline_budget(
    run: dict,
    requested_chars: int,
    *,
    per_call_limit: int = PER_CALL_INLINE_LIMIT,
) -> tuple[bool, str | None, int]:
    """Predictively reserve reference inline characters before delivering content."""
    req = max(0, int(requested_chars or 0))
    tracker = get_reference_budget_state(run)
    inline_limit, remaining = remaining_inline_budget(run, per_call_limit=per_call_limit)
    if req > inline_limit:
        return False, None, remaining
    token = uuid.uuid4().hex[:12]
    reservations = tracker.setdefault("reservations", {})
    reservations[token] = req
    tracker["reservedChars"] = int(tracker.get("reservedChars") or 0) + req
    return True, token, max(0, remaining - req)


def settle_inline_budget(run: dict, token: str | None, actual_chars: int | None = None) -> int:
    """Commit a reservation into settled totalChars (or release if actual_chars == 0)."""
    tracker = get_reference_budget_state(run)
    reservations = tracker.get("reservations")
    reserved = 0
    if token and isinstance(reservations, dict) and token in reservations:
        reserved = int(reservations.pop(token) or 0)
        tracker["reservedChars"] = max(0, int(tracker.get("reservedChars") or 0) - reserved)
    settled = reserved if actual_chars is None else max(0, int(actual_chars))
    if settled > 0:
        tracker["totalChars"] = int(tracker.get("totalChars") or 0) + settled
    return int(tracker["totalChars"])


def release_inline_budget(run: dict, token: str | None) -> None:
    """Release an uncommitted reservation when a read fails or is deferred."""
    if not token:
        return
    tracker = get_reference_budget_state(run)
    reservations = tracker.get("reservations")
    if isinstance(reservations, dict) and token in reservations:
        reserved = int(reservations.pop(token) or 0)
        tracker["reservedChars"] = max(0, int(tracker.get("reservedChars") or 0) - reserved)


def reserve_targeted_extra_budget(run: dict, requested_chars: int) -> tuple[bool, int]:
    """Enforce per-goal extra targeted read cap (12,000 chars) after hitting the 48K hard budget."""
    tracker = get_reference_budget_state(run)
    used = int(tracker.get("targetedExtraChars") or 0)
    remaining = max(0, TARGETED_GOAL_EXTRA_LIMIT - used)
    if remaining <= 0:
        return False, 0
    granted = min(max(0, int(requested_chars or 0)), TARGETED_SINGLE_LIMIT, remaining)
    if granted <= 0:
        return False, remaining
    tracker["targetedExtraChars"] = used + granted
    return True, granted


def _compact_exploration_payload(raw_result: Any, *, task_id: str) -> dict[str, Any]:
    """Extract a bounded, structured exploration summary strictly separated from raw files."""
    findings: list[str] = []
    constraints: list[str] = []
    alternatives: list[str] = []
    source_refs: list[str] = []
    unresolved: list[str] = []
    status = "completed"

    items: list[dict[str, Any]] = []
    if isinstance(raw_result, dict):
        if isinstance(raw_result.get("results"), list):
            items = [x for x in raw_result["results"] if isinstance(x, dict)]
        elif isinstance(raw_result.get("tasks"), list):
            items = [x for x in raw_result["tasks"] if isinstance(x, dict)]
        else:
            items = [raw_result]

    if not items:
        return {
            "status": "failed",
            "taskId": task_id,
            "summary": "",
            "findings": [],
            "constraints": [],
            "sourceRefs": [],
            "unresolved": ["empty_explore_result"],
        }

    statuses: list[str] = []
    for item in items:
        st = str(item.get("status") or "").strip().lower()
        if st:
            statuses.append(st)
        for f in item.get("findings") or []:
            if isinstance(f, str) and f.strip() and f not in findings:
                findings.append(f.strip())
        for c in item.get("constraints") or []:
            if isinstance(c, str) and c.strip() and c not in constraints:
                constraints.append(c.strip())
        for a in item.get("alternatives") or []:
            if isinstance(a, str) and a.strip() and a not in alternatives:
                alternatives.append(a.strip())
        for sr in item.get("sourceRefs") or []:
            if isinstance(sr, str) and sr.strip() and sr not in source_refs:
                source_refs.append(sr.strip())
        for u in (item.get("unresolved") or item.get("gaps") or []):
            if isinstance(u, str) and u.strip() and u not in unresolved:
                unresolved.append(u.strip())

    if any(s == "failed" for s in statuses) and not findings:
        status = "failed"
    elif unresolved or any(s == "partial" for s in statuses):
        status = "partial"
    else:
        status = "completed"

    summary_parts = [*findings[:8]]
    if constraints:
        summary_parts.append("约束: " + "; ".join(constraints[:6]))
    summary = "\n".join(summary_parts)
    if len(summary) > ISOLATED_SUMMARY_CAP_CHARS:
        summary = summary[: ISOLATED_SUMMARY_CAP_CHARS - 12].rstrip() + "…"

    out: dict[str, Any] = {
        "status": status,
        "taskId": task_id,
        "summary": summary,
        "findings": findings[:16],
        "sourceRefs": source_refs[:16],
        "unresolved": unresolved[:12],
    }
    if constraints:
        out["constraints"] = constraints[:12]
    if alternatives:
        out["alternatives"] = alternatives[:8]
    return out


async def maybe_auto_explore_references(
    *,
    run: dict,
    registry: Any,
    skill_id: str,
    deferred_files: list[str],
    deferred_versions: dict[str, str] | None = None,
    round_idx: int = 0,
    timeout_sec: float = AUTO_EXPLORE_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Execute runtime-routed isolated Explore for deferred reference files.

    Returns (exploration_result_or_none, explore_suggestion_or_none).
    Never runs recursively inside explore/subagent runs, enforces per-goal caps and timeouts,
    caches identical (profileId, skillId, files, versions), and degrades cleanly on error.
    """
    if not deferred_files:
        return None, None

    task_id = "auto-explore-refs"
    prompt = (
        f"阅读并汇总技能 {skill_id} 中的参考文档 {deferred_files[:8]} 的关键能力、配置字段、限制与适用边界；"
        "保留原文出处与未决项。"
    )
    suggestion: dict[str, Any] | None = None
    if "explore" in getattr(registry, "entries", {}):
        try:
            suggestion = build_explore_suggestion(task_id, prompt, refs=[f"skill:{skill_id}"])
        except Exception:
            suggestion = None

    # Never recurse inside explore or child subagent runs.
    if run.get("exploration") or run.get("parentRunId"):
        return None, suggestion
    if not is_v3_feature_enabled(run, "autoExplore", default=True):
        return None, suggestion
    if suggestion is None or "explore" not in getattr(registry, "entries", {}):
        return None, suggestion

    tracker = get_reference_budget_state(run)
    cache_payload = {
        "profileId": str(run.get("profileId") or ""),
        "skillId": skill_id,
        "files": sorted(deferred_files),
        "versions": deferred_versions or {},
    }
    cache_key = hashlib.sha256(
        json.dumps(cache_payload, sort_keys=True, ensure_ascii=False).encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    cache = tracker.setdefault("autoExploreCache", {})
    if isinstance(cache, dict) and cache_key in cache:
        cached = dict(cache[cache_key])
        cached["reused"] = True
        return cached, suggestion

    if int(tracker.get("autoExploreCount") or 0) >= AUTO_EXPLORE_MAX_PER_GOAL:
        return (
            {
                "status": "degraded",
                "reason": "auto_explore_goal_limit_reached",
                "summary": "",
                "findings": [],
                "sourceRefs": [],
                "unresolved": list(deferred_files),
            },
            suggestion,
        )

    explore_handler = registry.entries["explore"][1]
    tracker["autoExploreCount"] = int(tracker.get("autoExploreCount") or 0) + 1
    metrics = ensure_v3_metrics(run)
    metrics["routedToExploreCount"] = int(metrics.get("routedToExploreCount") or 0) + 1

    prev_auto_flag = run.get("_inAutoExplore")
    run["_inAutoExplore"] = True
    try:
        maybe_coro = explore_handler(suggestion)
        if inspect.isawaitable(maybe_coro):
            raw_res = await asyncio.wait_for(maybe_coro, timeout=timeout_sec)
        else:
            raw_res = maybe_coro
        exploration = _compact_exploration_payload(raw_res, task_id=task_id)
    except asyncio.TimeoutError:
        exploration = {
            "status": "degraded",
            "reason": "auto_explore_timeout",
            "summary": "",
            "findings": [],
            "sourceRefs": [],
            "unresolved": list(deferred_files),
        }
    except Exception as err:
        exploration = {
            "status": "degraded",
            "reason": f"auto_explore_error:{type(err).__name__}",
            "summary": "",
            "findings": [],
            "sourceRefs": [],
            "unresolved": list(deferred_files),
        }
    finally:
        if prev_auto_flag is None:
            run.pop("_inAutoExplore", None)
        else:
            run["_inAutoExplore"] = prev_auto_flag

    if exploration.get("status") in ("completed", "partial"):
        if isinstance(cache, dict):
            cache[cache_key] = dict(exploration)
        for rel in deferred_files:
            ref = f"skill:{skill_id}:{rel}"
            ver = (deferred_versions or {}).get(rel)
            register_context_resource(
                run,
                ref=ref,
                role="reference",
                importance="normal",
                version=ver,
                last_accessed_round=round_idx,
                summary=exploration.get("summary") or f"已隔离探索 {rel}",
                has_summary=True,
            )
            mark_resource_summarized(run, ref, exploration.get("summary") or "")
        # Also register the isolated exploration summary itself as a ContextResource.
        register_context_resource(
            run,
            ref=f"explore:{skill_id}:{cache_key}",
            role="reference",
            importance="active",
            last_accessed_round=round_idx,
            summary=exploration.get("summary") or "",
            has_summary=True,
        )

    return exploration, suggestion
