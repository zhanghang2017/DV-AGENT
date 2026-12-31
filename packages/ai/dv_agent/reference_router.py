"""Generic predictive reference budget and runtime auto-Explore router."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import posixpath
import uuid
from typing import Any

from .capability_contracts import ensure_v3_metrics, is_v3_feature_enabled
from .context_resources import is_valid_resource_summary, mark_resource_summarized, register_context_resource
from .explore import build_explore_suggestion

PER_CALL_INLINE_LIMIT = 16_000
SOFT_BUDGET_CHARS = 32_000
HARD_BUDGET_CHARS = 48_000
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
    tracker.setdefault("autoExploreCount", 0)
    tracker.setdefault("explicitExploreCount", 0)
    tracker.setdefault("reservations", {})
    tracker.setdefault("files", {})
    tracker.setdefault("filesRead", {})
    tracker.setdefault("autoExploreCache", {})
    tracker.setdefault("autoExploreFileCache", {})
    return tracker


def reset_reference_budget_for_new_goal(run: dict, goal_id: str | None = None) -> dict[str, Any]:
    """Explicitly reset reference budget only when a genuinely new user goal starts."""
    tracker: dict[str, Any] = {
        "goalId": goal_id or uuid.uuid4().hex[:12],
        "totalChars": 0,
        "reservedChars": 0,
        "autoExploreCount": 0,
        "explicitExploreCount": 0,
        "reservations": {},
        "files": {},
        "autoExploreCache": {},
        "autoExploreFileCache": {},
    }
    run["_refReadTracker"] = tracker
    return tracker


def estimate_remaining_context_chars(context: Any) -> int | None:
    """Estimate remaining context-window characters available for whole-file Skill loading."""
    if context is None:
        return None
    model_cfg = getattr(context, "model", None)
    if not isinstance(model_cfg, dict):
        return None
    from .compact import estimate_messages_tokens
    from .model import DEFAULT_CONTEXT_WINDOW

    window = int(model_cfg.get("contextWindow") or DEFAULT_CONTEXT_WINDOW)
    reserve_tokens = max(4000, int(window * 0.25))
    chat = getattr(context, "chat", None)
    messages = chat.get("messages") if isinstance(chat, dict) else None
    used_tokens = estimate_messages_tokens(messages) if isinstance(messages, list) and messages else 0
    avail_tokens = max(0, window - reserve_tokens - used_tokens)
    return avail_tokens * 3


def can_load_skill_file_inline(
    run: dict,
    requested_chars: int,
    *,
    context: Any = None,
    per_call_limit: int | None = None,
    is_worker: bool = False,
) -> tuple[bool, int, str]:
    """Unified whole-file Skill loading decision based on remaining context & reference budget.

    Returns ``(can_load, effective_capacity_chars, reason)``.
    """
    req = max(0, int(requested_chars or 0))
    ctx_avail = estimate_remaining_context_chars(context)
    if is_worker or (isinstance(run, dict) and (run.get("parentRunId") or run.get("exploration"))):
        if ctx_avail is not None and req > ctx_avail:
            return False, ctx_avail, "worker_context_capacity_exceeded"
        return True, (ctx_avail if ctx_avail is not None else HARD_BUDGET_CHARS), "ok"

    limit_cap = per_call_limit if per_call_limit is not None else HARD_BUDGET_CHARS
    inline_limit, _rem_hard = remaining_inline_budget(run, per_call_limit=limit_cap)
    effective_cap = inline_limit if ctx_avail is None else min(inline_limit, ctx_avail)
    if req > effective_cap:
        reason = (
            "context_capacity_exceeded"
            if (ctx_avail is not None and ctx_avail < inline_limit)
            else "reference_budget_exceeded"
        )
        return False, effective_cap, reason
    return True, effective_cap, "ok"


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


def _normalize_rel_path(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    if norm.startswith("./"):
        norm = norm[2:]
    return "" if norm == "." else norm


def _extract_verified_reads_from_raw(raw_result: Any, *, skill_id: str) -> dict[str, str | None]:
    """Extract runtime-verified read records (normalized full path -> version) for skill_id.

    Uses ONLY runtime-recorded ``verifiedReads`` and ``sources`` from guard_reads;
    never infers coverage from model-authored ``findings`` or ``sourceRefs``.
    """
    verified: dict[str, str | None] = {}
    items: list[dict[str, Any]] = []
    if isinstance(raw_result, dict):
        if isinstance(raw_result.get("results"), list):
            items = [x for x in raw_result["results"] if isinstance(x, dict)]
        elif isinstance(raw_result.get("tasks"), list):
            items = [x for x in raw_result["tasks"] if isinstance(x, dict)]
        else:
            items = [raw_result]

    def _record(rec_skill: str, raw_path: str, version: str | None) -> None:
        if rec_skill and rec_skill != skill_id:
            return
        norm = _normalize_rel_path(raw_path)
        if not norm:
            return
        if norm not in verified or (verified[norm] is None and version is not None):
            verified[norm] = version

    for item in items:
        for vr in item.get("verifiedReads") or ():
            if not isinstance(vr, dict):
                continue
            rec_skill = str(vr.get("skillId") or "").strip()
            raw_path = str(vr.get("path") or "").strip()
            ver = str(vr["version"]).strip() if vr.get("version") is not None and str(vr.get("version")).strip() else None
            if raw_path:
                _record(rec_skill, raw_path, ver)
        for src in item.get("sources") or ():
            if not isinstance(src, dict):
                continue
            for vr in src.get("verifiedReads") or ():
                if not isinstance(vr, dict):
                    continue
                rec_skill = str(vr.get("skillId") or "").strip()
                raw_path = str(vr.get("path") or "").strip()
                ver = str(vr["version"]).strip() if vr.get("version") is not None and str(vr.get("version")).strip() else None
                if raw_path:
                    _record(rec_skill, raw_path, ver)
            if src.get("tool") == "skill_read" and isinstance(src.get("location"), dict):
                loc = src["location"]
                loc_skill = str(loc.get("id") or "").strip()
                loc_file = str(loc.get("file") or "").strip()
                if loc_file and (not loc_skill or loc_skill == skill_id):
                    _record(loc_skill, loc_file, None)
    return verified


async def maybe_auto_explore_references(
    *,
    run: dict,
    registry: Any,
    skill_id: str,
    deferred_files: list[str],
    deferred_versions: dict[str, str] | None = None,
    objective: str = "",
    round_idx: int = 0,
    timeout_sec: float = AUTO_EXPLORE_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Execute runtime-routed isolated Explore for deferred reference files.

    Returns (exploration_result_or_none, explore_suggestion_or_none).
    Never runs recursively inside explore/subagent runs, enforces per-goal caps and timeouts,
    validates coverage strictly against runtime-verified read records with known versions,
    caches only verified covered files, and only fetches missing files on partial cache hits.
    """
    if not deferred_files:
        return None, None

    task_id = "auto-explore-refs"
    profile_id = str(run.get("profileId") or "")
    versions_map = deferred_versions or {}
    clean_obj = str(objective or "").strip()

    def _make_suggestion(target_files: list[str]) -> dict[str, Any] | None:
        if "explore" not in getattr(registry, "entries", {}):
            return None
        goal_prefix = f"当前任务目标：{clean_obj[:300]}\n" if clean_obj else ""
        prompt = (
            f"{goal_prefix}完整阅读并分析技能 {skill_id} 中的文档 {target_files[:8]} 的关键能力、配置字段、约束与适用边界；"
            "保留原文出处与未决项。"
        )
        try:
            return build_explore_suggestion(task_id, prompt, refs=[f"skill:{skill_id}"])
        except Exception:
            return None

    suggestion = _make_suggestion(deferred_files)

    # Never recurse inside explore or child subagent runs.
    if run.get("exploration") or run.get("parentRunId"):
        return None, suggestion
    if not is_v3_feature_enabled(run, "autoExplore", default=True):
        return None, suggestion
    if suggestion is None or "explore" not in getattr(registry, "entries", {}):
        return None, suggestion

    tracker = get_reference_budget_state(run)
    file_cache = tracker.setdefault("autoExploreFileCache", {})
    cached_hits: dict[str, dict[str, Any]] = {}
    missing_files: list[str] = []
    for rel in deferred_files:
        norm_rel = _normalize_rel_path(rel)
        f_key = f"{profile_id}|{skill_id}|{norm_rel}"
        cached_entry = file_cache.get(f_key) if isinstance(file_cache, dict) else None
        req_ver = versions_map.get(rel)
        if isinstance(cached_entry, dict):
            cached_ver = cached_entry.get("version")
            cached_sum = str(cached_entry.get("summary") or "").strip()
            version_matches = (
                req_ver is not None
                and cached_ver is not None
                and str(cached_ver) == str(req_ver)
            )
            if version_matches and is_valid_resource_summary(cached_sum):
                cached_hits[rel] = cached_entry
                continue
        missing_files.append(rel)

    if not missing_files:
        merged_findings: list[str] = []
        merged_constraints: list[str] = []
        merged_source_refs: list[str] = []
        summary_parts: list[str] = []
        for rel in deferred_files:
            entry = cached_hits[rel]
            for f in entry.get("findings") or ():
                if f not in merged_findings:
                    merged_findings.append(f)
            for c in entry.get("constraints") or ():
                if c not in merged_constraints:
                    merged_constraints.append(c)
            for sr in entry.get("sourceRefs") or ():
                if sr not in merged_source_refs:
                    merged_source_refs.append(sr)
            s_text = str(entry.get("summary") or "").strip()
            if s_text and s_text not in summary_parts:
                summary_parts.append(s_text)
        summary = "\n".join(summary_parts)
        if len(summary) > ISOLATED_SUMMARY_CAP_CHARS:
            summary = summary[: ISOLATED_SUMMARY_CAP_CHARS - 12].rstrip() + "…"
        return (
            {
                "status": "completed",
                "taskId": task_id,
                "summary": summary,
                "findings": merged_findings[:16],
                **({"constraints": merged_constraints[:12]} if merged_constraints else {}),
                "sourceRefs": merged_source_refs[:16],
                "unresolved": [],
                "coveredFiles": list(deferred_files),
                "reused": True,
            },
            suggestion,
        )

    files_to_explore = missing_files
    exec_suggestion = _make_suggestion(files_to_explore) or suggestion

    if int(tracker.get("autoExploreCount") or 0) >= AUTO_EXPLORE_MAX_PER_GOAL:
        return (
            {
                "status": "degraded",
                "reason": "auto_explore_goal_limit_reached",
                "summary": "",
                "findings": [],
                "sourceRefs": [],
                "unresolved": list(files_to_explore),
                "coveredFiles": list(cached_hits.keys()),
            },
            exec_suggestion,
        )

    explore_handler = registry.entries["explore"][1]
    tracker["autoExploreCount"] = int(tracker.get("autoExploreCount") or 0) + 1
    metrics = ensure_v3_metrics(run)
    metrics["routedToExploreCount"] = int(metrics.get("routedToExploreCount") or 0) + 1

    prev_auto_flag = run.get("_inAutoExplore")
    run["_inAutoExplore"] = True
    raw_res: Any = None
    try:
        maybe_coro = explore_handler(exec_suggestion)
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
            "unresolved": list(files_to_explore),
        }
    except Exception as err:
        exploration = {
            "status": "degraded",
            "reason": f"auto_explore_error:{type(err).__name__}",
            "summary": "",
            "findings": [],
            "sourceRefs": [],
            "unresolved": list(files_to_explore),
        }
    finally:
        if prev_auto_flag is None:
            run.pop("_inAutoExplore", None)
        else:
            run["_inAutoExplore"] = prev_auto_flag

    if exploration.get("status") in ("completed", "partial"):
        summary_text = str(exploration.get("summary") or "").strip()
        summary_valid = is_valid_resource_summary(summary_text)
        unresolved_list = [str(u) for u in (exploration.get("unresolved") or []) if isinstance(u, str)]
        verified_reads = _extract_verified_reads_from_raw(raw_res, skill_id=skill_id)
        newly_covered: list[str] = []
        for rel in files_to_explore:
            norm_rel = _normalize_rel_path(rel)
            if norm_rel not in verified_reads:
                continue
            req_ver = versions_map.get(rel)
            read_ver = verified_reads[norm_rel]
            # Unknown version (either requested or read version missing) cannot be verified as covered.
            if not req_ver or not read_ver or str(read_ver) != str(req_ver):
                continue
            is_unresolved = any(
                norm_rel == _normalize_rel_path(u)
                or f"skill:{skill_id}:{norm_rel}" in u
                or norm_rel in u
                for u in unresolved_list
            )
            if not is_unresolved and summary_valid:
                newly_covered.append(rel)

        # Merge preserved cached hits with newly verified covered files (preserving original request order).
        all_covered_set = set(cached_hits.keys()) | set(newly_covered)
        covered_files = [rel for rel in deferred_files if rel in all_covered_set]
        exploration["coveredFiles"] = covered_files

        if cached_hits:
            for rel in deferred_files:
                if rel not in cached_hits:
                    continue
                ce = cached_hits[rel]
                for f in ce.get("findings") or ():
                    if f not in exploration["findings"]:
                        exploration["findings"].append(f)
                for sr in ce.get("sourceRefs") or ():
                    if sr not in exploration["sourceRefs"]:
                        exploration["sourceRefs"].append(sr)
            exploration["findings"] = exploration["findings"][:16]
            exploration["sourceRefs"] = exploration["sourceRefs"][:16]

        # Cache ONLY verified covered files with valid version and valid summary.
        if isinstance(file_cache, dict) and summary_valid:
            for rel in newly_covered:
                norm_rel = _normalize_rel_path(rel)
                ver = versions_map.get(rel) or verified_reads.get(norm_rel)
                if ver is not None:
                    file_cache[f"{profile_id}|{skill_id}|{norm_rel}"] = {
                        "version": str(ver),
                        "summary": summary_text,
                        "findings": list(exploration.get("findings") or []),
                        "constraints": list(exploration.get("constraints") or []),
                        "sourceRefs": list(exploration.get("sourceRefs") or []),
                    }

        cache_payload = {
            "profileId": profile_id,
            "skillId": skill_id,
            "files": sorted(covered_files),
            "versions": {rel: versions_map.get(rel) for rel in covered_files},
        }
        cache_key = hashlib.sha256(
            json.dumps(cache_payload, sort_keys=True, ensure_ascii=False).encode("utf-8", errors="replace")
        ).hexdigest()[:16]

        for rel in files_to_explore:
            ref = f"skill:{skill_id}:{rel}"
            ver = versions_map.get(rel)
            file_covered = rel in newly_covered and summary_valid
            register_context_resource(
                run,
                ref=ref,
                role="reference",
                importance="normal",
                version=ver,
                last_accessed_round=round_idx,
                summary=summary_text if file_covered else "",
                has_summary=file_covered,
            )
            if file_covered:
                mark_resource_summarized(run, ref, summary_text)
        # Register the isolated exploration summary itself only when it has a real conclusion and verified coverage.
        if summary_valid and covered_files:
            register_context_resource(
                run,
                ref=f"explore:{skill_id}:{cache_key}",
                role="reference",
                importance="active",
                last_accessed_round=round_idx,
                summary=summary_text,
                has_summary=True,
            )

    return exploration, exec_suggestion
