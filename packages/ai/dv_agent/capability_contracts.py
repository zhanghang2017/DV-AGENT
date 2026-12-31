"""Generic structured capability contracts, fallback decision records, and pre-dispatch checks.

Runtime understands only contract field semantics (provides, limitations, preference,
fallbackFor, requiredEvidence); all domain capability identifiers are defined by providers.
"""

from __future__ import annotations

import copy
from typing import Any

from .errors import AppError
from .skills import parse_skill_document

_VALID_PREFERENCES = frozenset({"preferred", "normal", "fallback"})


def is_v3_feature_enabled(settings: dict | None, flag: str, default: bool = True) -> bool:
    """Check optional V3 feature toggle without ever disabling security/permission boundaries."""
    if not isinstance(settings, dict):
        return default
    flags = settings.get("v3Flags")
    if isinstance(flags, dict) and isinstance(flags.get(flag), bool):
        return flags[flag]
    return default


def ensure_v3_metrics(run: dict) -> dict[str, Any]:
    """Ensure run['v3Metrics'] exists with all standard V3 observability counters."""
    metrics = run.get("v3Metrics")
    if not isinstance(metrics, dict):
        metrics = {}
        run["v3Metrics"] = metrics
    defaults: dict[str, Any] = {
        "capabilityFallbackCount": 0,
        "unsupportedFallbackCount": 0,
        "contractCheckCoverage": 0,
        "contractCheckEligible": 0,
        "criticalResourceRetentionRate": 1.0,
        "referenceInlineChars": 0,
        "exploreOffloadedChars": 0,
        "exploreTotalTokens": 0,
        "postCompactRereads": 0,
        "duplicateReadChars": 0,
        "timeToFirstUsefulEvidenceMs": None,
        "timeToSufficientEvidenceMs": None,
        "timeToFirstDecisionMs": None,
        "timeToFirstMutationMs": None,
        "timeToFirstVerifiedProgressMs": None,
        "convergenceReason": None,
        "consecutiveNoGainCount": 0,
        "maxConsecutiveNoGainCount": 0,
        "repeatedExplorationCount": 0,
        "postSufficientExtraCalls": 0,
        "totalReasoningTokens": 0,
        "modelLatenciesMs": [],
        "avgModelLatencyMs": None,
        "actualReasoningParams": [],
        "contextPruneBeforeTokens": None,
        "contextPruneAfterTokens": None,
        "peakInputTokens": 0,
        "verificationCoverage": 0.0,
        "unverifiedCompletionCount": 0,
    }
    for k, v in defaults.items():
        metrics.setdefault(k, v)
    return metrics


def _clean_str_list(raw: Any, *, max_items: int = 24, max_len: int = 160) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            text = item.strip()[:max_len]
            if text and text not in out:
                out.append(text)
                if len(out) >= max_items:
                    break
    return out


def normalize_capability_contract(raw: Any, *, default_id: str = "") -> dict[str, Any] | None:
    """Validate and normalize an optional provider-declared CapabilityContract."""
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("id") or default_id or "").strip()[:120]
    if not cid:
        return None
    pref = str(raw.get("preference") or "normal").strip().lower()
    if pref not in _VALID_PREFERENCES:
        pref = "normal"
    provides = _clean_str_list(raw.get("provides"))
    limitations = _clean_str_list(raw.get("limitations"))
    fallback_for = _clean_str_list(raw.get("fallbackFor") or raw.get("fallback_for"))
    required_evidence = _clean_str_list(raw.get("requiredEvidence") or raw.get("required_evidence"))
    version = str(raw.get("version") or "").strip()[:64]
    contract: dict[str, Any] = {
        "id": cid,
        "preference": pref,
    }
    if provides:
        contract["provides"] = provides
    if limitations:
        contract["limitations"] = limitations
    if fallback_for:
        contract["fallbackFor"] = fallback_for
    if required_evidence:
        contract["requiredEvidence"] = required_evidence
    if version:
        contract["version"] = version
    return contract


def extract_skill_capability_contracts(skill_text: str, *, skill_id: str = "") -> list[dict[str, Any]]:
    """Extract optional CapabilityContract declarations from a skill document's YAML frontmatter."""
    if not isinstance(skill_text, str) or not skill_text.strip():
        return []
    try:
        meta, _ = parse_skill_document(skill_text)
    except AppError:
        return []
    if not isinstance(meta, dict):
        return []
    raw_contracts = meta.get("capabilityContracts") or meta.get("capabilities")
    if isinstance(raw_contracts, dict):
        raw_contracts = [raw_contracts]
    if not isinstance(raw_contracts, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_contracts[:24]):
        norm = normalize_capability_contract(item, default_id=f"{skill_id}:cap:{idx + 1}" if skill_id else "")
        if norm is not None:
            out.append(norm)
    return out


def register_active_capability_contracts(
    run: dict,
    contracts: list[dict[str, Any]],
    *,
    source: str,
    untrusted: bool = False,
) -> list[dict[str, Any]]:
    """Register active capability contracts on run state. Untrusted content cannot grant permissions."""
    if not contracts:
        return []
    active = run.setdefault("activeCapabilityContracts", [])
    if not isinstance(active, list):
        active = []
        run["activeCapabilityContracts"] = active
    by_id = {c["id"]: c for c in active if isinstance(c, dict) and isinstance(c.get("id"), str)}
    added: list[dict[str, Any]] = []
    for raw in contracts:
        norm = normalize_capability_contract(raw)
        if norm is None:
            continue
        entry = {
            **norm,
            "source": str(source or "provider")[:120],
            "trust": "advisory" if untrusted else "provider",
        }
        if entry["id"] in by_id:
            by_id[entry["id"]].update(entry)
        else:
            active.append(entry)
            by_id[entry["id"]] = entry
        added.append(entry)
    if len(active) > 40:
        del active[:-40]
    return added


def normalize_capability_decision(raw: Any) -> dict[str, Any]:
    """Validate and normalize a CapabilityDecision record."""
    if not isinstance(raw, dict):
        raise AppError("capabilityDecision 必须为对象", "INVALID_ARGUMENT")
    selected = str(raw.get("selected") or "").strip()[:120]
    if not selected:
        raise AppError("capabilityDecision.selected 不能为空", "INVALID_ARGUMENT")
    decision: dict[str, Any] = {"selected": selected}
    alternatives = _clean_str_list(raw.get("alternatives"))
    if alternatives:
        decision["alternatives"] = alternatives
    reason = str(raw.get("reason") or "").strip()[:400]
    if reason:
        decision["reason"] = reason
    limitation_refs = _clean_str_list(raw.get("limitationRefs"))
    if limitation_refs:
        decision["limitationRefs"] = limitation_refs
    tradeoffs = _clean_str_list(raw.get("tradeoffs"))
    if tradeoffs:
        decision["tradeoffs"] = tradeoffs
    evidence_refs = _clean_str_list(raw.get("evidenceRefs"))
    if evidence_refs:
        decision["evidenceRefs"] = evidence_refs
    target_key = str(raw.get("targetKey") or "").strip()[:120]
    if target_key:
        decision["targetKey"] = target_key
    contract_version = str(raw.get("contractVersion") or "").strip()[:64]
    if contract_version:
        decision["contractVersion"] = contract_version
    if raw.get("userApproved") is True:
        decision["userApproved"] = True
    return decision


def record_capability_decision(run: dict, raw_decision: dict[str, Any], *, elapsed_ms: int | None = None) -> dict[str, Any]:
    """Record or reuse a CapabilityDecision when target, capability version, and constraints match."""
    decision = normalize_capability_decision(raw_decision)
    decisions = run.setdefault("capabilityDecisions", [])
    if not isinstance(decisions, list):
        decisions = []
        run["capabilityDecisions"] = decisions
    for existing in decisions:
        if (
            isinstance(existing, dict)
            and existing.get("selected") == decision["selected"]
            and existing.get("targetKey") == decision.get("targetKey")
            and existing.get("contractVersion") == decision.get("contractVersion")
            and existing.get("alternatives") == decision.get("alternatives")
        ):
            existing.update(decision)
            return existing
    decisions.append(decision)
    if len(decisions) > 40:
        del decisions[:-40]
    metrics = ensure_v3_metrics(run)
    if metrics.get("timeToFirstDecisionMs") is None and elapsed_ms is not None:
        metrics["timeToFirstDecisionMs"] = max(0, int(elapsed_ms))
    return decision


def _find_matching_decision(
    run: dict,
    *,
    contract_id: str,
    tool_name: str,
    target_key: str = "",
    contract_version: str = "",
) -> dict[str, Any] | None:
    decisions = run.get("capabilityDecisions")
    if not isinstance(decisions, list):
        return None
    for item in reversed(decisions):
        if not isinstance(item, dict):
            continue
        if item.get("selected") not in (contract_id, tool_name):
            continue
        if target_key and item.get("targetKey") and item.get("targetKey") != target_key:
            continue
        if contract_version and item.get("contractVersion") and item.get("contractVersion") != contract_version:
            continue
        return item
    return None


def _collect_verifiable_evidence_ids(run: dict) -> set[str]:
    """Collect verifiable evidence identifiers from execution facts, context resources, and tool traces."""
    valid: set[str] = set()
    facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
    for ref in facts.get("verifiedRefs") or []:
        if isinstance(ref, str) and ref.strip():
            valid.add(ref.strip())
    for res in facts.get("resources") or []:
        if isinstance(res, dict):
            for key in ("resourceId", "ref", "callId"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    valid.add(val.strip())
    for blk in facts.get("blockers") or []:
        if isinstance(blk, dict):
            for key in ("id", "code"):
                val = blk.get(key)
                if isinstance(val, str) and val.strip():
                    valid.add(val.strip())
    for rec in run.get("evidenceRecords") or []:
        if isinstance(rec, dict):
            for key in ("id", "resourceId", "sourceCallId"):
                val = rec.get(key)
                if isinstance(val, str) and val.strip():
                    valid.add(val.strip())
    for res in run.get("contextResources") or []:
        if isinstance(res, dict):
            for key in ("ref", "sourceCallId"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    valid.add(val.strip())
    for key in run.get("toolErrorEvidence") or []:
        if isinstance(key, str) and key.strip():
            valid.add(key.strip())
    return valid


def _find_available_preferred_tools(
    registry: Any,
    fallback_for: list[str],
    *,
    exclude_tool: str,
    disabled_tools: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Find registered preferred/normal tools that provide any capability listed in fallback_for."""
    if not fallback_for or registry is None:
        return []
    wanted = set(fallback_for)
    preferred: list[dict[str, Any]] = []
    descriptors = getattr(registry, "descriptors", None) or {}
    entries = getattr(registry, "entries", None) or {}
    for name, desc in descriptors.items():
        if name == exclude_tool or name not in entries:
            continue
        identity = entries[name][2] if len(entries[name]) > 2 else name
        if name in disabled_tools or identity in disabled_tools:
            continue
        caps = getattr(desc, "capabilities", None)
        if not isinstance(caps, dict):
            continue
        contract = normalize_capability_contract(caps.get("contract"), default_id=name)
        if contract is None or contract.get("preference") == "fallback":
            continue
        provides = set(contract.get("provides") or ())
        if provides & wanted:
            preferred.append({
                "tool": name,
                "contractId": contract["id"],
                "preference": contract.get("preference", "normal"),
                "provides": sorted(provides & wanted),
            })
    return preferred


def get_active_scope_targets(run: dict | None) -> set[str] | None:
    """Return active runtime-owned resource scope targets from run['confirmedConstraints'].

    Never reads model-editable taskState.decisions. Invalidates constraints whose
    profileId or workspaceKey no longer matches the current run context.
    Returns None when no explicit resource scope constraint is active.
    """
    if not isinstance(run, dict):
        return None
    constraints = run.get("confirmedConstraints")
    if not isinstance(constraints, list) or not constraints:
        return None
    run_profile = str(run.get("profileId") or "")
    run_workspace = str(run.get("workspaceId") or run.get("workspacePath") or "")
    for item in reversed(constraints):
        if not isinstance(item, dict) or item.get("source") != "ask_user":
            continue
        raw_ids = item.get("allowedTargetIds")
        if not isinstance(raw_ids, list) or not raw_ids:
            continue
        if item.get("profileId") and item["profileId"] != run_profile:
            return None
        if item.get("workspaceKey") and item["workspaceKey"] != run_workspace:
            return None
        return {tid.strip() for tid in raw_ids if isinstance(tid, str) and tid.strip()}
    return None


def check_write_scope(
    allowed_targets: set[str] | None,
    actual_targets: set[str] | None,
    *,
    tool_name: str = "",
) -> None:
    """Kernel-level set validation for explicit user-confirmed write scopes."""
    if allowed_targets is None:
        return
    if actual_targets is None:
        raise AppError(
            "无法可靠确认操作影响范围",
            "SCOPE_UNVERIFIABLE",
            data={
                **({"tool": tool_name} if tool_name else {}),
                "allowedTargetIds": sorted(allowed_targets),
            },
        )
    if not actual_targets.issubset(allowed_targets):
        raise AppError(
            "操作超出用户确认范围",
            "SCOPE_VIOLATION",
            data={
                **({"tool": tool_name} if tool_name else {}),
                "actualTargets": sorted(actual_targets),
                "allowedTargetIds": sorted(allowed_targets),
            },
        )


def _norm_ws_path(path: Any) -> str:
    import os

    if not isinstance(path, str) or not path.strip():
        return ""
    return os.path.normcase(os.path.normpath(path.strip()))


def enforce_write_scope_pre_dispatch(
    *,
    run: dict,
    tool_name: str,
    desc: Any,
    args: Any,
    tool_cls: str | None = None,
    parent_run: dict | None = None,
) -> dict[str, Any]:
    """Unconditionally enforce runtime-confirmed resource write scopes before tool dispatch.

    Cannot be bypassed by disabling capabilityContracts, omitting capabilities metadata,
    or invoking unknown/proxy/subtask tools.
    For ScopedWorkers (runs with `parentRunId`), any non-readonly dispatch is fail-closed
    and requires an active, unrevoked, identity-bound runtime `_workerWriteGrant`.
    """
    caps = getattr(desc, "capabilities", None) if desc is not None else None
    caps_dict = caps if isinstance(caps, dict) else {}
    effective_cls = tool_cls or (getattr(desc, "category", None) if desc is not None else None) or "unknown"
    effect_type = getattr(desc, "effect_type", None) if desc is not None else None

    is_trusted_non_mutating = (
        effective_cls in ("readonly", "control", "navigation")
        and effect_type != "mutation"
        and effect_type != "artifact"
        and caps_dict.get("mutatesPage") is not True
        and caps_dict.get("access") not in ("write", "eval")
    )
    if is_trusted_non_mutating:
        return {"checked": True, "reason": "trusted_non_mutating"}

    # Worker fail-closed write authorization enforcement (V2).
    if isinstance(run, dict) and run.get("parentRunId"):
        grant = run.get("_workerWriteGrant")
        if not isinstance(grant, dict):
            raise AppError(
                f"子任务缺少明确写入授权，拒绝执行 {tool_name}",
                "WORKER_PERMISSION",
                data={"tool": tool_name},
            )
        scope_id = str(grant.get("scopeId") or "").strip()
        if not scope_id or grant.get("revoked") is True:
            raise AppError(
                f"子任务写入授权无效或已撤销，拒绝执行 {tool_name}",
                "WORKER_PERMISSION",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        if isinstance(parent_run, dict):
            if str(parent_run.get("mode") or "").strip().lower() in {"ask", "plan"}:
                raise AppError(
                    f"父任务当前处于只读模式，拒绝执行 {tool_name}",
                    "WORKER_PERMISSION",
                    data={"tool": tool_name, "scopeId": scope_id},
                )
            revoked = parent_run.get("_revokedWriteScopes")
            if isinstance(revoked, (list, set, frozenset, tuple)) and scope_id in revoked:
                raise AppError(
                    f"子任务写入授权已撤销（scope={scope_id}），拒绝执行 {tool_name}",
                    "WORKER_PERMISSION",
                    data={"tool": tool_name, "scopeId": scope_id},
                )
            if str(parent_run.get("runId") or "") != str(grant.get("parentRunId") or ""):
                raise AppError("子任务写入授权与父 Run 不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
            if str(parent_run.get("profileId") or "") != str(grant.get("profileId") or ""):
                raise AppError("子任务写入授权与当前身份不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
            p_ws_id = str(parent_run.get("workspaceId") or "")
            g_ws_id = str(grant.get("workspaceId") or "")
            if p_ws_id or g_ws_id:
                if p_ws_id != g_ws_id:
                    raise AppError("子任务写入授权与当前工作区不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
            elif _norm_ws_path(parent_run.get("workspacePath")) != _norm_ws_path(grant.get("workspacePath")):
                raise AppError("子任务写入授权与当前工作区路径不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
        if str(run.get("parentRunId") or "") != str(grant.get("parentRunId") or ""):
            raise AppError("子任务写入授权与当前 Run 不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
        if str(run.get("profileId") or "") != str(grant.get("profileId") or ""):
            raise AppError("子任务写入授权与当前身份不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
        grant_chat_id = str(grant.get("chatId") or "")
        run_chat_id = str(run.get("chatId") or "")
        if grant_chat_id and run_chat_id and grant_chat_id != run_chat_id:
            raise AppError("子任务写入授权与当前会话不匹配", "WORKER_PERMISSION", data={"tool": tool_name})
        allowed_tools = {str(t).strip() for t in (grant.get("allowedTools") or ()) if isinstance(t, str) and t.strip()}
        if tool_name not in allowed_tools:
            raise AppError(
                f"工具 {tool_name} 未在子任务写入授权列表中",
                "WORKER_PERMISSION",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        if (
            caps_dict.get("workerWriteDelegatable") is not True
            or caps_dict.get("conditionalWrite") is not True
            or caps_dict.get("access") == "eval"
        ):
            raise AppError(
                f"工具 {tool_name} 不具备受控条件写入能力，拒绝委派执行",
                "SCOPE_UNVERIFIABLE",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        grant_targets = {str(t).strip() for t in (grant.get("allowedTargets") or ()) if isinstance(t, str) and t.strip()}
        if not grant_targets:
            raise AppError(
                f"子任务写入目标范围为空，拒绝执行 {tool_name}",
                "SCOPE_VIOLATION",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        parent_scope_targets = get_active_scope_targets(parent_run) if isinstance(parent_run, dict) else get_active_scope_targets(run)
        if not parent_scope_targets:
            raise AppError(
                f"父任务缺少有效写入授权或授权已失效，拒绝执行 {tool_name}",
                "WORKER_PERMISSION",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        effective_targets = grant_targets & parent_scope_targets
        if not effective_targets:
            raise AppError(
                "子任务写入范围超出父任务当前有效授权",
                "SCOPE_VIOLATION",
                data={"tool": tool_name, "scopeId": scope_id},
            )
        resolver = getattr(desc, "resolve_write_targets", None) if desc is not None else None
        if not callable(resolver):
            check_write_scope(effective_targets, None, tool_name=tool_name)
        raw_targets = resolver(args if isinstance(args, dict) else {})
        if raw_targets is None:
            actual_targets: set[str] | None = None
        else:
            ns = str(caps_dict.get("resourceNamespace") or "").strip()
            actual_targets = set()
            for item in raw_targets:
                if not isinstance(item, str) or not item.strip():
                    continue
                clean = item.strip()
                if ns and not clean.startswith(f"{ns}:"):
                    clean = f"{ns}:{clean}"
                actual_targets.add(clean)
            if not actual_targets:
                actual_targets = None
        check_write_scope(effective_targets, actual_targets, tool_name=tool_name)
        return {
            "checked": True,
            "reason": "worker_scope_verified",
            "scopeId": scope_id,
            "actualTargets": sorted(actual_targets or set()),
            "allowedTargetIds": sorted(effective_targets),
        }

    allowed_targets = get_active_scope_targets(run)
    if allowed_targets is None:
        return {"checked": False, "reason": "no_scope_constraint"}

    if caps_dict.get("access") == "eval":
        check_write_scope(allowed_targets, None, tool_name=tool_name)

    resolver = getattr(desc, "resolve_write_targets", None) if desc is not None else None
    if callable(resolver):
        raw_targets = resolver(args if isinstance(args, dict) else {})
        if raw_targets is None:
            actual_targets = None
        else:
            ns = str(caps_dict.get("resourceNamespace") or "").strip()
            actual_targets = set()
            for item in raw_targets:
                if not isinstance(item, str) or not item.strip():
                    continue
                clean = item.strip()
                if ns and not clean.startswith(f"{ns}:"):
                    clean = f"{ns}:{clean}"
                actual_targets.add(clean)
        check_write_scope(allowed_targets, actual_targets, tool_name=tool_name)
        return {
            "checked": True,
            "reason": "scope_verified",
            "actualTargets": sorted(actual_targets or set()),
            "allowedTargetIds": sorted(allowed_targets),
        }

    # Tool is mutating or unknown and does not provide resolve_write_targets -> fail closed.
    check_write_scope(allowed_targets, None, tool_name=tool_name)
    return {"checked": True, "reason": "scope_verified"}


def check_capability_contract_pre_dispatch(
    *,
    run: dict,
    tool_name: str,
    desc: Any,
    args: Any,
    registry: Any,
    disabled_tools: set[str] | frozenset[str] = frozenset(),
    settings: dict | None = None,
    elapsed_ms: int | None = None,
) -> dict[str, Any]:
    """Run generic pre-dispatch capability contract check for structured tools.

    Arbitrary script execution tools (access == 'eval') are never marked as contract-verified.
    Returns check metadata dict to record on trace.
    """
    if not is_v3_feature_enabled(settings, "capabilityContracts", True):
        return {"checked": False, "reason": "feature_disabled"}
    if desc is None:
        return {"checked": False, "reason": "no_descriptor"}
    caps = getattr(desc, "capabilities", None)
    if not isinstance(caps, dict):
        return {"checked": False, "reason": "no_capabilities"}

    # Section 2.4 boundary: arbitrary script execution cannot be verified for internal capability semantics.
    if caps.get("access") == "eval":
        return {"checked": False, "reason": "arbitrary_script_boundary"}

    raw_contract = caps.get("contract")
    contract = normalize_capability_contract(raw_contract, default_id=tool_name) if raw_contract else None
    if contract is None:
        return {"checked": False, "reason": "no_contract"}

    metrics = ensure_v3_metrics(run)
    metrics["contractCheckEligible"] = int(metrics.get("contractCheckEligible") or 0) + 1
    metrics["contractCheckCoverage"] = int(metrics.get("contractCheckCoverage") or 0) + 1

    if contract.get("unavailable") is True or caps.get("unavailable") is True:
        raise AppError(
            f"能力 {contract['id']} 当前不可用",
            "CAPABILITY_UNAVAILABLE",
            data={
                "capabilityId": contract["id"],
                "tool": tool_name,
                "nextActions": ["选择其他可用能力或向用户说明不可用原因"],
            },
        )

    # Normal or preferred capabilities require no fallback decision overhead.
    if contract.get("preference") != "fallback":
        return {"checked": True, "contractId": contract["id"], "preference": contract.get("preference")}

    fallback_for = contract.get("fallbackFor") or []
    preferred_alternatives = _find_available_preferred_tools(
        registry,
        fallback_for,
        exclude_tool=tool_name,
        disabled_tools=disabled_tools,
    )
    if not preferred_alternatives:
        return {"checked": True, "contractId": contract["id"], "preference": "fallback", "preferredAvailable": False}

    # Check inline decision on args or previously recorded CapabilityDecision on run.
    target_key = ""
    if isinstance(args, dict):
        for k in ("targetId", "targetKey", "id", "path", "url"):
            if isinstance(args.get(k), str) and args[k].strip():
                target_key = args[k].strip()[:120]
                break
    inline_decision = args.get("fallbackDecision") if isinstance(args, dict) and isinstance(args.get("fallbackDecision"), dict) else None
    decision = (
        record_capability_decision(
            run,
            {
                "selected": contract["id"],
                "alternatives": [alt["tool"] for alt in preferred_alternatives],
                "limitationRefs": contract.get("limitations") or [],
                **({"targetKey": target_key} if target_key else {}),
                **({"contractVersion": contract["version"]} if contract.get("version") else {}),
                **inline_decision,
            },
            elapsed_ms=elapsed_ms,
        )
        if inline_decision is not None
        else _find_matching_decision(
            run,
            contract_id=contract["id"],
            tool_name=tool_name,
            target_key=target_key,
            contract_version=str(contract.get("version") or ""),
        )
    )

    required_evidence = contract.get("requiredEvidence") or []
    verifiable_ids = _collect_verifiable_evidence_ids(run)
    provided_evidence_refs = list((decision or {}).get("evidenceRefs") or [])
    matched_evidence = [ref for ref in provided_evidence_refs if ref in verifiable_ids]

    missing_evidence: list[str] = []
    if required_evidence:
        if not matched_evidence:
            missing_evidence = list(required_evidence)
    elif decision is None or not (decision.get("reason") or matched_evidence):
        missing_evidence = ["decision_reason_or_evidence"]

    if missing_evidence:
        metrics["unsupportedFallbackCount"] = int(metrics.get("unsupportedFallbackCount") or 0) + 1
        alt_names = [a["tool"] for a in preferred_alternatives]
        raise AppError(
            f"能力 {contract['id']} 声明为降级方案（fallback），且存在可用的优先能力（{', '.join(alt_names)}）；"
            f"降级前需提供可核验证据或说明降级依据（缺少：{', '.join(missing_evidence)}）",
            "FALLBACK_EVIDENCE_REQUIRED",
            data={
                "capabilityId": contract["id"],
                "tool": tool_name,
                "missingEvidence": missing_evidence,
                "preferredAlternatives": preferred_alternatives,
                "limitations": contract.get("limitations") or [],
                "nextActions": [
                    f"优先尝试可用能力：{', '.join(alt_names)}",
                    "或先获取能力探测/错误证据，再通过 task_state_update(capabilityDecision=...) 记录降级依据与能力损失后重试",
                ],
            },
        )

    metrics["capabilityFallbackCount"] = int(metrics.get("capabilityFallbackCount") or 0) + 1
    if decision is not None and (contract.get("limitations") or decision.get("tradeoffs")):
        degraded = run.setdefault("degradedDeliveries", [])
        if isinstance(degraded, list):
            entry = {
                "capabilityId": contract["id"],
                "tool": tool_name,
                "limitations": list(contract.get("limitations") or []),
                "tradeoffs": list(decision.get("tradeoffs") or []),
                "reason": str(decision.get("reason") or ""),
                "affectsRequired": bool(caps.get("affectsRequiredConstraint")),
            }
            if entry not in degraded:
                degraded.append(entry)
    return {
        "checked": True,
        "contractId": contract["id"],
        "preference": "fallback",
        "decisionUsed": copy.deepcopy(decision) if decision else None,
        "limitations": list(contract.get("limitations") or []),
    }


def render_active_contracts_summary(run: dict, *, max_chars: int = 2000) -> str:
    """Render a compact, bounded summary of active capability contracts for context injection."""
    contracts = run.get("activeCapabilityContracts")
    if not isinstance(contracts, list) or not contracts:
        return ""
    lines: list[str] = []
    used = 0
    for c in contracts:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        parts = [f"id={c['id']}", f"pref={c.get('preference', 'normal')}"]
        if c.get("provides"):
            parts.append("provides=" + ",".join(c["provides"][:6]))
        if c.get("fallbackFor"):
            parts.append("fallbackFor=" + ",".join(c["fallbackFor"][:4]))
        if c.get("limitations"):
            parts.append("limitations=" + ",".join(c["limitations"][:6]))
        if c.get("requiredEvidence"):
            parts.append("requiredEvidence=" + ",".join(c["requiredEvidence"][:4]))
        line = "- " + " | ".join(parts)
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)
